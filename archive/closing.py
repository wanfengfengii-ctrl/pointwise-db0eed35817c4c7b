from archive.edition import EditionStore
from archive.origins import BookOrigin, OriginStore
from desk.paired_store import PairStore
from desk.screen_link import ScreenLink
from desk.sessions import SessionStore
from rehearsal_http import BusinessError, transaction


def close_session(db, link, session_id, screen_urls=None):
    origins = OriginStore(db)
    with transaction(db):
        session = SessionStore(db).get(session_id)
        if session is None:
            raise BusinessError(404, 'unknown_session')
        previous = origins.for_session(session_id)
        if previous is not None:
            return previous.as_dict()
        pair = PairStore(db).pair_for_session(session_id)
        settled = None
        if pair is not None:
            requests = PairStore(db).requests_for_pair(pair.pair_id)
            if any(request.status == 'pending' for request in requests):
                raise BusinessError(409, 'request_pending')
            settled = next((request for request in requests if request.status == 'settled'), None)
            screen_url = (screen_urls or {}).get(pair.screen_for(session_id).screen)
            if screen_url is None:
                raise BusinessError(503, 'screen_unconfirmed')
            link = ScreenLink(screen_url)

    snapshot = link.completion_snapshot(session_id)
    if (snapshot.get('session_id') != session_id or snapshot.get('revision_id') != session.revision_id
            or type(snapshot.get('complete')) is not bool
            or not isinstance(snapshot.get('events'), list) or not isinstance(snapshot.get('cuts'), list)):
        raise BusinessError(503, 'screen_unconfirmed')
    if settled is not None and not any(isinstance(cut, dict) and cut.get('request_id') == settled.request_id
                                       for cut in snapshot['cuts']):
        raise BusinessError(409, 'cut_unrealized')
    if not snapshot['complete']:
        raise BusinessError(409, 'not_finished')

    with transaction(db, write=True):
        previous = origins.for_session(session_id)
        if previous is not None:
            return previous.as_dict()
        edition = EditionStore(db).insert(snapshot['events'], snapshot['cuts'])
        origin = BookOrigin(edition.book_id, session_id, session.revision_id)
        origins.bind(origin)
        return origin.as_dict()
