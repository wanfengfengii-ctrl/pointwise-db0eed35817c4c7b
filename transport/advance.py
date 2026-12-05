from dataclasses import replace
from fractions import Fraction

from rehearsal_http import BusinessError, transaction
from screen.display import DisplayStore
from screen.journal import JournalStore
from screen.session_view import get_session_view
from transport.boundaries import build_plan, due_boundaries
from transport.clock import ClockState, RateCut, encode_tick, media_at, reanchor, validate_rate
from transport.paired import PairedConstraintStore
from transport.run_store import RunStore


def _commit_boundaries(db, store, run, through):
    display, journal = DisplayStore(db), JournalStore(db)
    due = due_boundaries(store.pending(run), through)
    events = []
    for edge in due:
        event = journal.append(run.session_id, edge)
        display.apply_boundary(run.session_id, event)
        events.append(event)
    clock = replace(run.clock, walk=through)
    store.save_progress(run.session_id, clock, run.next_boundary + len(due))
    return clock, events


def _result(session_id, clock, events):
    return {
        'session_id': session_id, 'walk': encode_tick(clock.walk),
        'media': encode_tick(media_at(clock, clock.walk)), 'rate': clock.rate,
        'events': [event.as_dict() for event in events],
    }


def mount_run(db, session_id, revision_id, cues, initial_rate):
    rate = validate_rate(initial_rate)
    zero = Fraction(0)
    with transaction(db, write=True):
        store = RunStore(db)
        run = store.load(session_id)
        if run is None:
            clock = ClockState(zero, zero, zero, rate)
            run = store.mount(session_id, revision_id, cues, clock, build_plan(cues, clock))
            _commit_boundaries(db, store, run, zero)
        elif (run.revision_id, run.initial_rate, run.cues) != (revision_id, rate, cues):
            raise BusinessError(409, 'session_conflict')
        return get_session_view(db, session_id)


def _apply_paired_cut(db, store, session_id, constraint, through):
    """Cross the linked cut point: keep actual boundaries, reanchor at rate 2, go on."""
    run = store.load(session_id)
    clock, events = _commit_boundaries(db, store, run, constraint.cut)
    clock = reanchor(clock, 2)
    run = store.load(session_id)
    remaining = tuple(edge.at_clock(clock) for edge in store.pending(run))
    store.replace_plan(session_id, remaining)
    store.save_progress(session_id, clock, 0)
    store.append_cut(session_id, RateCut(constraint.request_id, clock.walk, clock.anchor_media, clock.rate))
    PairedConstraintStore(db).release(session_id)
    run = store.load(session_id)
    clock, later = _commit_boundaries(db, store, run, through)
    return clock, events + later


def advance_run(db, session_id, through):
    with transaction(db, write=True):
        store = RunStore(db)
        run = store.load(session_id)
        if run is None:
            raise BusinessError(404, 'unknown_session')
        if through < run.clock.walk:
            raise BusinessError(409, 'walk_reversal')
        constraint = PairedConstraintStore(db).get(session_id)
        if constraint is not None and constraint.state == 'pending' and through >= constraint.cut:
            return 202, _result(session_id, run.clock, [])
        if through == run.clock.walk:
            return 200, _result(session_id, run.clock, [])
        if constraint is not None and constraint.state == 'determined' and through >= constraint.cut:
            clock, events = _apply_paired_cut(db, store, session_id, constraint, through)
        else:
            clock, events = _commit_boundaries(db, store, run, through)
        return 200, _result(session_id, clock, events)
