from archive.origins import OriginStore
from desk.paired_store import Pair, PairScreen, PairStore
from desk.screen_link import ScreenLink
from desk.sessions import Session, SessionStore
from rehearsal_http import BusinessError, identifier, positive_number, transaction
from score.revision_store import RevisionStore
from score.revisions import load_revision
from transport.clock import decode_tick, encode_tick


def _decode_window(value):
    if not isinstance(value, dict):
        raise ValueError('window must be an object with from/until')
    start, until = decode_tick(value.get('from')), decode_tick(value.get('until'))
    if start < 0 or until <= start:
        raise ValueError('window must satisfy 0 <= from < until')
    return start, until


def _decode_screens(value, screen_urls):
    if not screen_urls or not isinstance(value, list) or len(value) != len(screen_urls):
        raise ValueError('screens must list each configured screen exactly once')
    specs, screens_seen, sessions_seen = [], set(), set()
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError('each screen entry must be an object')
        screen = entry.get('screen')
        if not isinstance(screen, str) or screen not in screen_urls or screen in screens_seen:
            raise ValueError('screens must list each configured screen exactly once')
        session_id = identifier(entry.get('session_id'))
        if session_id in sessions_seen:
            raise ValueError('session ids inside a pair must differ')
        revision_id = positive_number(entry.get('revision_id'))
        cue_ids = entry.get('cue_ids')
        if not isinstance(cue_ids, list) or not cue_ids:
            raise ValueError('cue_ids must be a non-empty list')
        cue_ids = tuple(identifier(cue_id) for cue_id in cue_ids)
        if len(set(cue_ids)) != len(cue_ids):
            raise ValueError('cue_ids must not repeat within a screen')
        specs.append((screen, session_id, revision_id, cue_ids))
        screens_seen.add(screen)
        sessions_seen.add(session_id)
    if screens_seen != set(screen_urls):
        raise ValueError('screens must list each configured screen exactly once')
    return specs


def _covers(window_from, window_until, intervals):
    """Half-open intervals must keep at least one selected cue up over [from, until)."""
    current = window_from
    for start, end in sorted(intervals):
        if start > current:
            return False
        if end > current:
            current = end
    return current >= window_until


def _cut_intervals(cues, cut):
    """Walk-time display intervals when both screens go from rate 1 to rate 2 at the cut."""
    intervals = []
    for cue in cues:
        start = cue.start if cue.start <= cut else cut + (cue.start - cut) / 2
        end = cue.end if cue.end <= cut else cut + (cue.end - cut) / 2
        intervals.append((start, end))
    return intervals


def _selected_cues(db, pair):
    selected = {}
    revisions = RevisionStore(db)
    for screen in pair.screens:
        cues = revisions.get(screen.revision_id)
        if cues is None:
            raise RuntimeError('pair references an unknown revision')
        wanted = set(screen.cue_ids)
        selected[screen.screen] = tuple(cue for cue in cues if cue.cue_id in wanted)
    return selected


def open_pair(db, screen_urls, body):
    pair_id = identifier(body.get('pair_id'))
    specs = _decode_screens(body.get('screens'), screen_urls)
    window_from, window_until = _decode_window(body.get('window'))
    with transaction(db):
        scores, selected = {}, {}
        for screen, session_id, revision_id, cue_ids in specs:
            score = load_revision(RevisionStore(db), revision_id)
            if score is None:
                raise BusinessError(404, 'unknown_revision')
            scores[revision_id] = score
            cues = {cue.cue_id: cue for cue in score.cues}
            if any(cue_id not in cues for cue_id in cue_ids):
                raise BusinessError(404, 'unknown_cue')
            selected[screen] = tuple(cues[cue_id] for cue_id in cue_ids)
        texts = {cue.text for cues in selected.values() for cue in cues}
        if len(texts) != 1:
            raise BusinessError(400, 'invalid_value', 'selected cues must share the same text')
        intervals = [(cue.start, cue.end) for cues in selected.values() for cue in cues]
        if not _covers(window_from, window_until, intervals):
            raise BusinessError(409, 'coverage_gap')
        pair = Pair(pair_id, window_from, window_until,
                    tuple(sorted((PairScreen(screen, session_id, revision_id, cue_ids,
                                              next(iter(texts)))
                                  for screen, session_id, revision_id, cue_ids in specs),
                                 key=lambda screen: screen.screen)))
        store = PairStore(db)
        existing = store.get_pair(pair_id)
        if existing is not None:
            if existing == pair:
                return pair.as_dict()
            raise BusinessError(409, 'pair_conflict')
        sessions = SessionStore(db)
        if any(sessions.get(screen.session_id) is not None for screen in pair.screens):
            raise BusinessError(409, 'session_conflict')

    links = {name: ScreenLink(url) for name, url in screen_urls.items()}
    for screen in pair.screens:
        links[screen.screen].mount_score(screen.session_id, scores[screen.revision_id], 1)

    with transaction(db, write=True):
        store = PairStore(db)
        existing = store.get_pair(pair_id)
        if existing is not None:
            if existing == pair:
                return pair.as_dict()
            raise BusinessError(409, 'pair_conflict')
        sessions = SessionStore(db)
        for screen in pair.screens:
            if sessions.get(screen.session_id) is not None:
                raise BusinessError(409, 'session_conflict')
        for screen in pair.screens:
            sessions.record(Session(screen.session_id, screen.revision_id, 1))
        store.record_pair(pair)
    return pair.as_dict()


def _check_state(result, screen, request, state=None):
    try:
        ok = (result['session_id'] == screen.session_id
              and result['request_id'] == request.request_id
              and decode_tick(result['cut']) == request.cut
              and (state is None or result['state'] == state))
    except (KeyError, TypeError, ValueError):
        ok = False
    if not ok:
        raise BusinessError(503, 'screen_unconfirmed')


def _release_all(links, pair, request):
    for screen in pair.screens:
        link = links.get(screen.screen)
        if link is None:
            return None
        try:
            link.paired_release(screen.session_id, request.request_id)
        except BusinessError as error:
            if error.status == 503:
                return None
            raise
    return 'rejected'


def _process_request(screen_urls, pair, selected, request):
    links = {name: ScreenLink(url) for name, url in screen_urls.items()}
    intervals = []
    for screen in pair.screens:
        intervals.extend(_cut_intervals(selected[screen.screen], request.cut))
    if not _covers(pair.window_from, pair.window_until, intervals):
        return _release_all(links, pair, request)
    for screen in pair.screens:
        link = links.get(screen.screen)
        if link is None:
            return None
        try:
            result = link.paired_hold(screen.session_id, request.request_id, encode_tick(request.cut))
            _check_state(result, screen, request)
        except BusinessError as error:
            if error.status == 503:
                return None
            if error.status == 409 and error.code == 'too_late':
                return _release_all(links, pair, request)
            raise
    for screen in pair.screens:
        try:
            result = links[screen.screen].paired_commit(screen.session_id, request.request_id,
                                                        encode_tick(request.cut))
            _check_state(result, screen, request, state='determined')
        except BusinessError as error:
            if error.status == 503:
                return None
            raise
    return 'settled'


def submit_paired_rate(db, screen_urls, pair_id, request_id, cut_value):
    cut = decode_tick(cut_value)
    if cut < 0:
        raise ValueError('cut must be a non-negative walk reading')
    with transaction(db, write=True):
        store = PairStore(db)
        pair = store.get_pair(pair_id)
        if pair is None:
            raise BusinessError(404, 'unknown_pair')
        request = store.get_request(pair_id, request_id)
        if request is not None:
            if request.cut != cut:
                raise BusinessError(409, 'request_conflict')
        else:
            origins = OriginStore(db)
            if any(origins.for_session(screen.session_id) is not None for screen in pair.screens):
                raise BusinessError(409, 'session_closed')
            for other in store.requests_for_pair(pair_id):
                if other.status == 'pending':
                    raise BusinessError(409, 'pair_busy')
                if other.status == 'settled':
                    raise BusinessError(409, 'pair_settled')
            request = store.register_request(pair_id, request_id, cut)
        selected = _selected_cues(db, pair)
    if request.status != 'pending':
        return request

    decision = _process_request(screen_urls, pair, selected, request)
    if decision is None:
        return request
    with transaction(db, write=True):
        return PairStore(db).settle_request(pair_id, request_id, decision)


def get_paired_rate(db, pair_id, request_id):
    with transaction(db):
        store = PairStore(db)
        if store.get_pair(pair_id) is None:
            raise BusinessError(404, 'unknown_pair')
        request = store.get_request(pair_id, request_id)
        if request is None:
            raise BusinessError(404, 'unknown_request')
        return request
