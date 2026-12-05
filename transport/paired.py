from dataclasses import dataclass
from fractions import Fraction

from rehearsal_http import BusinessError, transaction
from transport.clock import decode_tick, encode_tick
from transport.run_store import RunStore


@dataclass(frozen=True)
class PairedConstraint:
    session_id: str
    request_id: str
    cut: Fraction
    state: str  # 'pending' (held, layout undecided) or 'determined' (cut at the point)

    def as_dict(self):
        return {
            'session_id': self.session_id, 'request_id': self.request_id,
            'cut': encode_tick(self.cut), 'state': self.state,
        }


class PairedConstraintStore:
    def __init__(self, db):
        self.db = db

    def initialize(self):
        self.db.execute('''
            CREATE TABLE IF NOT EXISTS paired_constraints (
                session_id TEXT PRIMARY KEY REFERENCES runs(session_id),
                request_id TEXT NOT NULL,
                cut TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('pending', 'determined'))
            )
        ''')

    def get(self, session_id):
        row = self.db.execute('''
            SELECT request_id, cut, state FROM paired_constraints WHERE session_id = ?
        ''', (session_id,)).fetchone()
        if row is None:
            return None
        request_id, cut, state = row
        return PairedConstraint(session_id, request_id, decode_tick(cut), state)

    def hold(self, constraint):
        self.db.execute('''
            INSERT INTO paired_constraints (session_id, request_id, cut, state) VALUES (?, ?, ?, ?)
        ''', (constraint.session_id, constraint.request_id, str(constraint.cut), constraint.state))

    def determine(self, session_id):
        self.db.execute('''
            UPDATE paired_constraints SET state = 'determined' WHERE session_id = ?
        ''', (session_id,))

    def release(self, session_id):
        self.db.execute('DELETE FROM paired_constraints WHERE session_id = ?', (session_id,))


def _valid_cut(value):
    cut = decode_tick(value)
    if cut < 0:
        raise ValueError('cut must be a non-negative walk reading')
    return cut


def _load_run(db, session_id):
    run = RunStore(db).load(session_id)
    if run is None:
        raise BusinessError(404, 'unknown_session')
    return run


def hold_constraint(db, session_id, request_id, cut_value):
    """Constrain a session at the cut point while the linked request is processed."""
    cut = _valid_cut(cut_value)
    with transaction(db, write=True):
        run = _load_run(db, session_id)
        store = PairedConstraintStore(db)
        existing = store.get(session_id)
        if existing is not None:
            if existing.request_id != request_id or existing.cut != cut:
                raise BusinessError(409, 'request_conflict')
            return existing.as_dict()
        if run.clock.walk >= cut:
            raise BusinessError(409, 'too_late')
        constraint = PairedConstraint(session_id, request_id, cut, 'pending')
        store.hold(constraint)
        return constraint.as_dict()


def commit_constraint(db, session_id, request_id, cut_value):
    """Fix the linked layout: the session cuts to rate 2 when it actually reaches the point."""
    cut = _valid_cut(cut_value)
    with transaction(db, write=True):
        _load_run(db, session_id)
        store = PairedConstraintStore(db)
        existing = store.get(session_id)
        if existing is None:
            raise BusinessError(409, 'not_constrained')
        if existing.request_id != request_id or existing.cut != cut:
            raise BusinessError(409, 'request_conflict')
        if existing.state == 'pending':
            store.determine(session_id)
            existing = PairedConstraint(session_id, request_id, cut, 'determined')
        return existing.as_dict()


def release_constraint(db, session_id, request_id):
    """Drop a held constraint so the session keeps its original layout after a rejection."""
    with transaction(db, write=True):
        _load_run(db, session_id)
        store = PairedConstraintStore(db)
        existing = store.get(session_id)
        if existing is not None:
            if existing.request_id != request_id:
                raise BusinessError(409, 'request_conflict')
            if existing.state != 'pending':
                raise BusinessError(409, 'already_determined')
            store.release(session_id)
    return {'session_id': session_id, 'request_id': request_id, 'state': 'released'}
