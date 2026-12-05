import unittest
from contextlib import ExitStack
from tempfile import TemporaryDirectory

from paired_rig import paired_rig


LEFT_CUES = [('A1', 1, 5), ('A2', 7, 13)]
RIGHT_CUES = [('B1', 4, 8)]


def event_rows(view):
    return [(event['cue_id'], event['kind'], event['walk']) for event in view['events']]


class PairedTest(unittest.TestCase):
    def setUp(self):
        self.services = ExitStack()
        self.addCleanup(self.services.close)
        folder = self.services.enter_context(TemporaryDirectory(prefix='paired-test-'))
        self.rig = self.services.enter_context(paired_rig(folder))

    def proof(self, cues, text='桥'):
        body = {'cues': [dict(cue_id=cue_id, text=text, start=start, end=end)
                         for cue_id, start, end in cues]}
        return self.rig.call('desk', 'POST', '/proof', body, status=201)['revision_id']

    def open_pair(self, *, pair_id='bridge', left_cues=LEFT_CUES, right_cues=RIGHT_CUES,
                  left_selected=None, right_selected=None, window=None, status=200,
                  left_session='left', right_session='right'):
        screens = [
            dict(screen='left', session_id=left_session, revision_id=self.proof(left_cues),
                 cue_ids=left_selected or [cue[0] for cue in left_cues]),
            dict(screen='right', session_id=right_session, revision_id=self.proof(right_cues),
                 cue_ids=right_selected or [cue[0] for cue in right_cues]),
        ]
        return self.rig.call('desk', 'POST', '/paired-open',
                             dict(pair_id=pair_id, screens=screens,
                                  window=window or {'from': 1, 'until': 7}), status=status)

    def paired_rate(self, command, *, status=200):
        return self.rig.call('desk', 'POST', '/paired-rate', command, status=status)

    def paired_rate_status(self, pair_id, request_id, *, status=200):
        return self.rig.call('desk', 'GET', f'/paired-rate/{pair_id}/{request_id}', status=status)

    def advance(self, side, walk, *, status=200, session=None):
        return self.rig.call(side, 'POST', '/advance',
                             dict(session_id=session or side, walk=walk), status=status)

    def view(self, side, *, session=None):
        return self.rig.call(side, 'GET', '/view/' + (session or side))

    def close(self, session, *, status=200):
        return self.rig.call('desk', 'POST', '/close', dict(session_id=session), status=status)

    def test_settled_cut_and_fractional_events(self):
        self.open_pair()
        command = dict(pair_id='bridge', request_id='speed', cut='2/2')
        accepted = self.paired_rate(command)
        self.assertEqual({'pair_id': 'bridge', 'request_id': 'speed', 'cut': 1, 'status': 'settled'},
                         accepted)
        self.assertEqual(accepted, self.paired_rate_status('bridge', 'speed'))
        self.assertEqual(accepted, self.paired_rate(command), '同号同参须复领原结果')
        self.assertEqual([('A1', 'start', 1)], event_rows(self.advance('left', 1)))
        self.assertEqual([('A1', 'end', 3), ('A2', 'start', 4)], event_rows(self.advance('left', 5)))
        self.assertEqual([('B1', 'start', '5/2'), ('B1', 'end', '9/2')],
                         event_rows(self.advance('right', 13)))
        self.assertEqual([('A2', 'end', 7)], event_rows(self.advance('left', 13)))
        for side, expected in (('left', [('A1', 'start', 1), ('A1', 'end', 3),
                                         ('A2', 'start', 4), ('A2', 'end', 7)]),
                               ('right', [('B1', 'start', '5/2'), ('B1', 'end', '9/2')])):
            view = self.view(side)
            self.assertEqual(expected, event_rows(view))
            self.assertEqual([dict(request_id='speed', walk=1, media=1, rate=2)], view['cuts'])
            self.assertEqual(2, view['rate'])

    def test_initial_coverage_gap_conflicts(self):
        denied = self.open_pair(left_selected=['A1'], window={'from': 1, 'until': 9}, status=409)
        self.assertEqual('coverage_gap', denied['error']['code'])
        self.assert_error_unknown_session('left')

    def test_double_cut_gap_is_rejected_and_layout_continues(self):
        self.open_pair(left_cues=[('A1', 1, 7)], right_cues=[('B1', 4, 7)])
        command = dict(pair_id='bridge', request_id='speed', cut=1)
        rejected = self.paired_rate(command, status=409)
        self.assertEqual('rejected', rejected['error']['code'])
        self.assertEqual('rejected', self.paired_rate_status('bridge', 'speed')['status'])
        self.assertEqual('rejected', self.paired_rate(command, status=409)['error']['code'])
        self.assertEqual([('A1', 'start', 1), ('A1', 'end', 7)], event_rows(self.advance('left', 7)))
        self.assertEqual([], self.view('left')['cuts'])
        self.assertEqual([('B1', 'start', 4), ('B1', 'end', 7)], event_rows(self.advance('right', 9)))

    def test_screen_already_at_the_point_is_rejected(self):
        self.open_pair()
        self.advance('right', 1)
        rejected = self.paired_rate(dict(pair_id='bridge', request_id='speed', cut=1), status=409)
        self.assertEqual('rejected', rejected['error']['code'])
        self.assertEqual([('B1', 'start', 4)], event_rows(self.advance('right', 4)))
        self.assertEqual([], self.view('right')['cuts'])

    def test_pending_hold_blocks_advance_then_rejection_releases(self):
        self.open_pair()
        command = dict(pair_id='bridge', request_id='speed', cut=1)
        self.rig.set_offline('right')
        pending = self.paired_rate(command, status=202)
        self.assertEqual('pending', pending['status'])
        self.assertEqual(pending, self.paired_rate_status('bridge', 'speed'))
        before = self.view('left')
        self.advance('left', 1, status=202)
        self.assertEqual(before, self.view('left'), '到点推进须整次返回 202 且屏面不变')
        self.assertEqual('1/2', self.advance('left', '1/2')['walk'])
        self.rig.set_offline('right', False)
        self.advance('right', 1)
        self.assertEqual('rejected', self.paired_rate(command, status=409)['error']['code'])
        self.assertEqual([('A1', 'start', 1), ('A1', 'end', 5), ('A2', 'start', 7), ('A2', 'end', 13)],
                         event_rows(self.advance('left', 13)))
        self.assertEqual([], self.view('left')['cuts'], '拒办后左屏按原排法继续')

    def test_lost_hold_reply_then_retry_settles(self):
        self.open_pair()
        command = dict(pair_id='bridge', request_id='speed', cut=1)
        ticket = self.rig.arm('right', drop_reply=True)
        self.assertEqual('pending', self.paired_rate(command, status=202)['status'])
        self.assertTrue(ticket.finished.wait(5))
        before = self.view('right')
        self.advance('right', 1, status=202)
        self.assertEqual(before, self.view('right'), '已受约束的屏到点须返回 202')
        accepted = self.paired_rate(command)
        self.assertEqual('settled', accepted['status'])
        self.assertEqual([('B1', 'start', '5/2'), ('B1', 'end', '9/2')],
                         event_rows(self.advance('right', 13)))

    def test_status_query_does_not_advance_processing(self):
        self.open_pair()
        command = dict(pair_id='bridge', request_id='speed', cut=1)
        self.rig.set_offline('right')
        self.assertEqual('pending', self.paired_rate(command, status=202)['status'])
        self.rig.set_offline('right', False)
        self.assertEqual('pending', self.paired_rate_status('bridge', 'speed')['status'],
                         '查单不推进办理')
        self.assertEqual('settled', self.paired_rate(command)['status'])

    def test_one_request_at_a_time_and_at_most_one_success(self):
        self.open_pair()
        self.rig.set_offline('right')
        self.assertEqual('pending', self.paired_rate(dict(pair_id='bridge', request_id='a', cut=1),
                                                     status=202)['status'])
        busy = self.paired_rate(dict(pair_id='bridge', request_id='b', cut=1), status=409)
        self.assertEqual('pair_busy', busy['error']['code'])
        conflict = self.paired_rate(dict(pair_id='bridge', request_id='a', cut=2), status=409)
        self.assertEqual('request_conflict', conflict['error']['code'])
        self.rig.set_offline('right', False)
        self.assertEqual('settled', self.paired_rate(dict(pair_id='bridge', request_id='a', cut=1))['status'])
        settled = self.paired_rate(dict(pair_id='bridge', request_id='b', cut=1), status=409)
        self.assertEqual('pair_settled', settled['error']['code'])

    def test_single_screen_rate_is_forbidden_in_pairs(self):
        self.open_pair()
        denied = self.rig.call('desk', 'POST', '/rate',
                               dict(session_id='left', request_id='r', rate=2), status=409)
        self.assertEqual('paired_session', denied['error']['code'])
        self.rig.call('desk', 'GET', '/rate/left/r', status=404)

    def test_close_waits_for_realized_cut(self):
        self.open_pair()
        self.assertEqual('settled', self.paired_rate(dict(pair_id='bridge', request_id='speed', cut=1))['status'])
        denied = self.close('left', status=409)
        self.assertEqual('cut_unrealized', denied['error']['code'])
        self.advance('left', 13)
        book = self.rig.call('desk', 'GET', f"/book/{self.close('left')['book_id']}")
        self.assertEqual([dict(request_id='speed', walk=1, media=1, rate=2)], book['cuts'])
        self.assertEqual(event_rows(self.view('left')),
                         [(event['cue_id'], event['kind'], event['walk']) for event in book['events']])

    def test_close_blocked_while_request_pending(self):
        self.open_pair()
        self.rig.set_offline('right')
        self.assertEqual('pending', self.paired_rate(dict(pair_id='bridge', request_id='speed', cut=1),
                                                     status=202)['status'])
        denied = self.close('left', status=409)
        self.assertEqual('request_pending', denied['error']['code'])
        self.rig.set_offline('right', False)
        self.assertEqual('settled', self.paired_rate(dict(pair_id='bridge', request_id='speed', cut=1))['status'])
        self.advance('left', 13)
        self.advance('right', 13)
        for side in ('left', 'right'):
            self.assertEqual(side, self.close(side)['session_id'])

    def test_closed_screen_rejects_new_linked_request(self):
        self.open_pair()
        command = dict(pair_id='bridge', request_id='speed', cut=1)
        accepted = self.paired_rate(command)
        self.advance('left', 13)
        self.advance('right', 13)
        self.close('left')
        self.close('right')
        self.assertEqual(accepted, self.paired_rate(command), '已结清申请重投仍复领')
        denied = self.paired_rate(dict(pair_id='bridge', request_id='later', cut=3), status=409)
        self.assertEqual('session_closed', denied['error']['code'])

    def test_paired_open_validation_and_replay(self):
        screens = [dict(screen='left', session_id='left', revision_id=self.proof(LEFT_CUES), cue_ids=['A1']),
                   dict(screen='right', session_id='right', revision_id=self.proof([('B1', 4, 8)], text='另一稿'),
                        cue_ids=['B1'])]
        denied = self.rig.call('desk', 'POST', '/paired-open',
                               dict(pair_id='bridge', screens=screens, window={'from': 1, 'until': 5}),
                               status=400)
        self.assertEqual('invalid_value', denied['error']['code'])
        for window in ({'from': 7, 'until': 7}, {'from': -1, 'until': 7}, {'until': 7}):
            with self.subTest(window=window):
                self.assertEqual('invalid_value', self.open_pair(window=window, status=400)['error']['code'])
        missing = self.open_pair(left_selected=['A1', 'ZZ'], status=404)
        self.assertEqual('unknown_cue', missing['error']['code'])
        body = dict(pair_id='bridge', window={'from': 1, 'until': 7}, screens=[
            dict(screen='left', session_id='left', revision_id=self.proof(LEFT_CUES), cue_ids=['A1', 'A2']),
            dict(screen='right', session_id='right', revision_id=self.proof(RIGHT_CUES), cue_ids=['B1']),
        ])
        opened = self.rig.call('desk', 'POST', '/paired-open', body)
        self.assertEqual('bridge', opened['pair_id'])
        self.assertEqual(opened, self.rig.call('desk', 'POST', '/paired-open', body),
                         '同号同参重投须返回原开场')
        conflict = self.rig.call('desk', 'POST', '/paired-open', dict(body, window={'from': 1, 'until': 8}),
                                 status=409)
        self.assertEqual('pair_conflict', conflict['error']['code'])
        reused = self.rig.call('desk', 'POST', '/paired-open', dict(body, pair_id='other'), status=409)
        self.assertEqual('session_conflict', reused['error']['code'])

    def test_paired_open_waits_for_screen_confirmation(self):
        self.rig.set_offline('left')
        self.open_pair(status=503)
        self.rig.set_offline('left', False)
        opened = self.open_pair()
        self.assertEqual('bridge', opened['pair_id'])
        self.assertEqual([], self.view('left')['events'])

    def test_unknown_numbers_and_invalid_cut(self):
        self.open_pair()
        self.assertEqual('unknown_pair', self.paired_rate_status('nope', 'x', status=404)['error']['code'])
        self.assertEqual('unknown_request',
                         self.paired_rate_status('bridge', 'x', status=404)['error']['code'])
        self.assertEqual('unknown_pair', self.paired_rate(dict(pair_id='nope', request_id='x', cut=1),
                                                          status=404)['error']['code'])
        for cut in (-1, 'later', None):
            with self.subTest(cut=cut):
                denied = self.paired_rate(dict(pair_id='bridge', request_id='x', cut=cut), status=400)
                self.assertEqual('invalid_value', denied['error']['code'])

    def assert_error_unknown_session(self, session):
        self.rig.call('left', 'GET', f'/view/{session}', status=404)


if __name__ == '__main__':
    unittest.main()
