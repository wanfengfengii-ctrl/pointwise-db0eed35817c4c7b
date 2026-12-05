import json
from dataclasses import dataclass
from fractions import Fraction

from transport.clock import decode_tick, encode_tick


@dataclass(frozen=True)
class PairScreen:
    screen: str
    session_id: str
    revision_id: int
    cue_ids: tuple
    text: str

    def as_dict(self):
        return {
            'screen': self.screen, 'session_id': self.session_id,
            'revision_id': self.revision_id, 'cue_ids': list(self.cue_ids),
        }


@dataclass(frozen=True)
class Pair:
    pair_id: str
    window_from: Fraction
    window_until: Fraction
    screens: tuple  # PairScreen entries sorted by screen name

    def as_dict(self):
        return {
            'pair_id': self.pair_id,
            'screens': [screen.as_dict() for screen in self.screens],
            'window': {'from': encode_tick(self.window_from), 'until': encode_tick(self.window_until)},
        }

    def screen_for(self, session_id):
        return next(screen for screen in self.screens if screen.session_id == session_id)


@dataclass(frozen=True)
class PairRequest:
    pair_id: str
    request_id: str
    cut: Fraction
    status: str  # 'pending', 'settled' or 'rejected'

    def as_dict(self):
        return {
            'pair_id': self.pair_id, 'request_id': self.request_id,
            'cut': encode_tick(self.cut), 'status': self.status,
        }


class PairStore:
    def __init__(self, db):
        self.db = db

    def initialize(self):
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS pairs (
                pair_id TEXT PRIMARY KEY,
                window_from TEXT NOT NULL,
                window_until TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pair_screens (
                pair_id TEXT NOT NULL REFERENCES pairs(pair_id),
                screen TEXT NOT NULL,
                session_id TEXT NOT NULL UNIQUE REFERENCES sessions(session_id),
                revision_id INTEGER NOT NULL REFERENCES revisions(revision_id),
                cue_ids TEXT NOT NULL,
                text TEXT NOT NULL,
                PRIMARY KEY (pair_id, screen)
            );
            CREATE TABLE IF NOT EXISTS pair_requests (
                pair_id TEXT NOT NULL REFERENCES pairs(pair_id),
                request_id TEXT NOT NULL,
                cut TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'settled', 'rejected')),
                PRIMARY KEY (pair_id, request_id)
            );
        ''')

    def record_pair(self, pair):
        self.db.execute('INSERT INTO pairs (pair_id, window_from, window_until) VALUES (?, ?, ?)',
                        (pair.pair_id, str(pair.window_from), str(pair.window_until)))
        for screen in pair.screens:
            self.db.execute('''
                INSERT INTO pair_screens (pair_id, screen, session_id, revision_id, cue_ids, text)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (pair.pair_id, screen.screen, screen.session_id, screen.revision_id,
                  json.dumps(list(screen.cue_ids)), screen.text))

    def get_pair(self, pair_id):
        row = self.db.execute('SELECT window_from, window_until FROM pairs WHERE pair_id = ?',
                              (pair_id,)).fetchone()
        if row is None:
            return None
        window_from, window_until = row
        rows = self.db.execute('''
            SELECT screen, session_id, revision_id, cue_ids, text FROM pair_screens
            WHERE pair_id = ? ORDER BY screen
        ''', (pair_id,))
        screens = tuple(PairScreen(screen, session_id, revision_id, tuple(json.loads(cue_ids)), text)
                        for screen, session_id, revision_id, cue_ids, text in rows)
        return Pair(pair_id, decode_tick(window_from), decode_tick(window_until), screens)

    def pair_for_session(self, session_id):
        row = self.db.execute('SELECT pair_id FROM pair_screens WHERE session_id = ?',
                              (session_id,)).fetchone()
        return None if row is None else self.get_pair(row[0])

    def register_request(self, pair_id, request_id, cut):
        self.db.execute('''
            INSERT INTO pair_requests (pair_id, request_id, cut, status) VALUES (?, ?, ?, 'pending')
        ''', (pair_id, request_id, str(cut)))
        return PairRequest(pair_id, request_id, cut, 'pending')

    def get_request(self, pair_id, request_id):
        row = self.db.execute('''
            SELECT cut, status FROM pair_requests WHERE pair_id = ? AND request_id = ?
        ''', (pair_id, request_id)).fetchone()
        if row is None:
            return None
        cut, status = row
        return PairRequest(pair_id, request_id, decode_tick(cut), status)

    def requests_for_pair(self, pair_id):
        rows = self.db.execute('''
            SELECT request_id, cut, status FROM pair_requests WHERE pair_id = ? ORDER BY request_id
        ''', (pair_id,))
        return tuple(PairRequest(pair_id, request_id, decode_tick(cut), status)
                     for request_id, cut, status in rows)

    def settle_request(self, pair_id, request_id, status):
        self.db.execute('''
            UPDATE pair_requests SET status = ? WHERE pair_id = ? AND request_id = ? AND status = 'pending'
        ''', (status, pair_id, request_id))
        return self.get_request(pair_id, request_id)
