import argparse
import signal
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from urllib.parse import quote

from desk.http_service import DeskRequestHandler, serve_desk
from rehearsal_http import JsonHandler, local_server, request_json, running_server
from transport.http_service import serve_playback


SIDES = ("left", "right")
SAMPLE = {
    "left": [("A1", 1, 5), ("A2", 7, 13)],
    "right": [("B1", 4, 8)],
}
EXPECTED = {
    "left": {
        False: [("A1", "start", 1), ("A1", "end", 5), ("A2", "start", 7), ("A2", "end", 13)],
        True: [("A1", "start", 1), ("A1", "end", 3), ("A2", "start", 4), ("A2", "end", 7)],
    },
    "right": {
        False: [("B1", "start", 4), ("B1", "end", 8)],
        True: [("B1", "start", "5/2"), ("B1", "end", "9/2")],
    },
}


class Delivery:
    def __init__(self, path, hold, drop_reply):
        self.path = path
        self.drop_reply = drop_reply
        self.arrived = Event()
        self.release = Event()
        self.finished = Event()
        self.response = None
        if not hold:
            self.release.set()


class Relay(JsonHandler):
    def do_GET(self):
        self._serve("GET")

    def do_POST(self):
        self._serve("POST")

    def dispatch(self, method, path, body):
        with self.server.control:
            if self.server.offline:
                return None
            target = self.server.destination
            ticket = self.server.delivery
            if method == "POST" and ticket and (ticket.path is None or ticket.path == path):
                self.server.delivery = None
            else:
                ticket = None
        if ticket is not None:
            ticket.arrived.set()
            if not ticket.release.wait(8):
                raise RuntimeError("relay delivery was not released")
        endpoint = "/" + "/".join(quote(part, safe="") for part in path)
        response = request_json(target, method, endpoint, body)
        if ticket is not None:
            ticket.response = response
            ticket.finished.set()
            if ticket.drop_reply:
                return None
        return response


class ReadyDesk(DeskRequestHandler):
    def do_GET(self):
        if self.path == "/__ready":
            self._respond(200, {"ready": True})
        else:
            super().do_GET()


class PairRig:
    def __init__(self, root, scope, port):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.port = port
        self.screens = scope.enter_context(ExitStack())
        self.desk = scope.enter_context(ExitStack())
        self.relays = {}
        self.relay_urls = {}
        self.urls = {}
        for side in SIDES:
            relay = local_server(Relay, 0)
            relay.control = Lock()
            relay.destination = None
            relay.delivery = None
            relay.offline = False
            self.relays[side] = relay
            self.relay_urls[side] = scope.enter_context(running_server(relay))
        self.restart()

    def arm(self, side, *, path=None, hold=False, drop_reply=False):
        relay = self.relays[side]
        ticket = Delivery(path, hold, drop_reply)
        with relay.control:
            if relay.delivery is not None:
                raise RuntimeError("relay already has an armed delivery")
            relay.delivery = ticket
        return ticket

    def set_offline(self, side, value=True):
        relay = self.relays[side]
        with relay.control:
            relay.offline = value

    def stop_desk(self):
        self.desk.close()
        self.urls.pop("desk", None)

    def start_desk(self):
        server = serve_desk(self.root / "desk.sqlite3", self.relay_urls["left"], self.port)
        server.screen_urls = dict(self.relay_urls)
        server.RequestHandlerClass = ReadyDesk
        self.urls["desk"] = self.desk.enter_context(running_server(server))

    def restart(self):
        self.stop_desk()
        self.screens.close()
        for side in SIDES:
            server = serve_playback(self.root / (side + ".sqlite3"))
            url = self.screens.enter_context(running_server(server))
            self.urls[side] = url
            relay = self.relays[side]
            with relay.control:
                relay.destination = url
        self.start_desk()

    def call(self, side, method, path, body=None, *, status=200):
        return expect(self.urls[side], method, path, body, status=status)


@contextmanager
def paired_rig(root, port=0):
    with ExitStack() as scope:
        yield PairRig(root, scope, port)


def expect(url, method, path, body=None, *, status=200):
    response = request_json(url, method, path, body)
    if response[0] != status:
        raise AssertionError((method, path, status, response))
    return response[1]


def proof(url, side):
    cues = [dict(cue_id=cue_id, text="桥", start=start, end=end)
            for cue_id, start, end in SAMPLE[side]]
    return expect(url, "POST", "/proof", {"cues": cues}, status=201)["revision_id"]


def events(view):
    return [(item["cue_id"], item["kind"], item["walk"]) for item in view["events"]]


def baseline(rig):
    with running_server(serve_desk(rig.root / "reference-right.sqlite3", rig.relay_urls["right"])) as right:
        desks = {"left": rig.urls["desk"], "right": right}
        revisions = {side: proof(desks[side], side) for side in SIDES}
        for a in (False, True):
            for b in (False, True):
                session = f"plain-{int(a)}{int(b)}"
                for side, fast in zip(SIDES, (a, b)):
                    desk = desks[side]
                    expect(desk, "POST", "/open", dict(session_id=session, revision_id=revisions[side], rate=1))
                    rig.call(side, "POST", "/advance", dict(session_id=session, walk=1))
                    if fast:
                        expect(desk, "POST", "/rate", dict(session_id=session, request_id="reference", rate=2))
                    rig.call(side, "POST", "/advance", dict(session_id=session, walk=13))
                    view = rig.call(side, "GET", "/view/" + session)
                    assert events(view) == EXPECTED[side][fast], view
                    assert [cut["walk"] for cut in view["cuts"]] == ([1] if fast else []), view
    print("V1_FOUR_LAYOUTS_OK")


def paired(rig):
    screens = [dict(screen=side, session_id=side, revision_id=proof(rig.urls["desk"], side),
                    cue_ids=[item[0] for item in SAMPLE[side]]) for side in SIDES]
    rig.call("desk", "POST", "/paired-open", dict(pair_id="bridge", screens=screens,
                                                window={"from": 1, "until": 7}))
    command = dict(pair_id="bridge", request_id="speed", cut=1)
    accepted = rig.call("desk", "POST", "/paired-rate", command)
    assert accepted["status"] == "settled" and accepted["cut"] == 1, accepted
    assert rig.call("desk", "GET", "/paired-rate/bridge/speed") == accepted
    rig.restart()
    rig.stop_desk()
    views = {}
    for side in SIDES:
        rig.call(side, "POST", "/advance", dict(session_id=side, walk=13))
        view = rig.call(side, "GET", "/view/" + side)
        assert events(view) == EXPECTED[side][True], view
        assert view["cuts"] == [dict(request_id="speed", walk=1, media=1, rate=2)], view
        views[side] = view
    rig.start_desk()
    assert rig.call("desk", "POST", "/paired-rate", command) == accepted
    for spec in screens:
        side = spec["screen"]
        receipt = rig.call("desk", "POST", "/close", dict(session_id=side))
        book = rig.call("desk", "GET", f"/book/{receipt['book_id']}")
        assert (book["session_id"], book["revision_id"]) == (side, spec["revision_id"]), book
        assert (book["events"], book["cuts"]) == (views[side]["events"], views[side]["cuts"]), book
    print("PAIRED_OFFLINE_CUT_OK")


def main():
    parser = argparse.ArgumentParser(description="Start or exercise two rehearsal screens")
    parser.add_argument("mode", choices=("serve", "baseline", "paired"))
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    state = nullcontext(args.state) if args.state else TemporaryDirectory(prefix="paired-rehearsal-")
    with state as root, paired_rig(root, args.port) as rig:
        if args.mode == "serve":
            stopped = Event()
            signal.signal(signal.SIGTERM, lambda *_: stopped.set())
            signal.signal(signal.SIGINT, lambda *_: stopped.set())
            print(rig.urls, flush=True)
            stopped.wait()
        elif args.mode == "baseline":
            baseline(rig)
        else:
            paired(rig)


if __name__ == "__main__":
    main()
