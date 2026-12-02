import json
from pathlib import Path
from unittest import TestCase

from railentry.schema import FareInquiry, FareDestination, TicketReview
from railentry.ticket_namespace import service
from railentry.ticket_namespace import decisions as engine


DATA = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'interval_fare_entries.json').read_text(encoding='utf-8'))
ROWS = DATA['seed']['operations']['ticket_namespace']
BASE_FACTS = ('trip_code', 'journey_type', 'occupied_namespaces')
CLOCK = DATA['demand']['at']


def incoming(at=CLOCK, **journey_facts):
    request = DATA['demand'] | {'at': at, 'facts': {name: value for name, value in DATA['demand']['facts'].items()
                                                    if name in BASE_FACTS} | journey_facts}
    return TicketReview(FareInquiry.parse(request))



def ready(values, **request):
    frame = incoming(**request)
    frame.eligible_entries['option'] = FareDestination('option','candidate','north',values)
    return frame


class TestBusinessRules(TestCase):
    def test_reject_duplicate_references(self):
        # TRAP-14: same sheet has two competing updates for a single business key.
        updates = [ROWS[0], ROWS[0]]
        stored, denied = service.apply_patch([], updates, 1)
        self.assertEqual(stored, [])
        self.assertEqual([row['code'] for row in denied], ['duplicate_patch_key'] * 2)

    def test_all_supplied_rows_round_trip(self):
        stored, denied = service.apply_patch([], ROWS, 1)
        self.assertEqual(denied, [])
        self.assertEqual(len(stored), len(ROWS))
        actual = [type(row['ref']) for row in stored]
        self.assertEqual(actual, [str] * len(ROWS))

    def test_tombstone_writes_one_record(self):
        stored, _ = service.apply_patch([], ROWS, 1)
        after, denied = service.apply_patch(stored, [{'ref': ROWS[0]['ref'], 'delete': True}], 2)
        self.assertEqual(denied, [])
        self.assertEqual(len(after), len(stored) - 1)
        self.assertNotIn(ROWS[0]['ref'], {row['ref'] for row in after})


    def test_namespace_forces_control(self):
        trial = ready({'arm':'pilot'}, **{'occupied_namespaces': [ROWS[0]['namespace']]})
        trial.fare_trace['experiment'] = {'name':'interval-fare', 'arm':'pilot', 'kind':'variant',
                                          'control':'desk', 'variant':'pilot', 'epoch':'reissue-v2'}
        service.evaluate(trial, ROWS)
        assignment = trial.fare_trace['experiment']
        self.assertEqual(assignment['arm'], 'desk')
        # 互斥转人工必须带独立分类，不能只把 arm 改成对照臂而与自然对照组混淆。
        self.assertEqual(assignment['kind'], 'mutex_manual')
        self.assertEqual(assignment['reason'], 'parallel_experiment')
        self.assertEqual(trial.fare_exclusions['parallel_experiment'], 1)
        self.assertEqual(trial.fare_trace['blocked_namespaces'], [ROWS[0]['namespace']])
        self.assertEqual(trial.fare_trace['conflict_domains'], [ROWS[0]['namespace']])

    def test_independent_namespace_can_coexist(self):
        stream = ready({'arm':'pilot'}, **{'occupied_namespaces': ['external']})
        stream.fare_trace['experiment'] = {'arm':'pilot', 'kind':'variant', 'control':'desk'}
        service.evaluate(stream, ROWS)
        self.assertEqual(stream.fare_trace['experiment']['arm'], 'pilot')
        self.assertEqual(stream.fare_trace['experiment']['kind'], 'variant')
        self.assertNotIn('conflict_domains', stream.fare_trace)

    def test_explicitly_reserved_user_falls_back(self):
        request = ready({'arm':'pilot'})
        request.fare_trace['experiment'] = {'arm':'pilot','kind':'variant','control':'desk'}
        service.evaluate(request, [dict(ROWS[0], reserved=[request.demand.actor])])
        self.assertEqual(request.fare_trace['experiment']['arm'], 'desk')
        self.assertEqual(request.fare_trace['experiment']['kind'], 'mutex_manual')
        self.assertEqual(request.fare_trace['blocked_namespaces'], [ROWS[0]['namespace']])

    def test_wildcard_reservation_routes_every_actor_and_marks_domain(self):
        # 全域保留：reserved=['*'] 对规则所在域内的所有操作者生效，无需占用事实。
        lock = dict(ROWS[0], ref='global-lock', namespace='global-pay', flag='global-check', reserved=['*'])

        def frame_for(actor):
            request = DATA['demand'] | {'actor': actor,
                                        'facts': {name: value for name, value in DATA['demand']['facts'].items()
                                                  if name in BASE_FACTS}}
            frame = TicketReview(FareInquiry.parse(request))
            frame.eligible_entries['option'] = FareDestination('option', 'candidate', 'north', {'arm': 'pilot'})
            frame.fare_trace['experiment'] = {'arm': 'pilot', 'kind': 'variant', 'control': 'desk'}
            return frame

        frame = frame_for('operator')
        service.evaluate(frame, [lock])
        self.assertEqual(frame.fare_trace['experiment']['arm'], 'desk')
        self.assertEqual(frame.fare_trace['experiment']['kind'], 'mutex_manual')
        self.assertEqual(frame.fare_trace['conflict_domains'], ['global-pay'])
        self.assertTrue(frame.fare_trace['global_reservation'])
        self.assertEqual(frame.fare_trace['global_conflict_domains'], ['global-pay'])
        # 换一个操作者同样命中。
        other = frame_for('partner')
        service.evaluate(other, [lock])
        self.assertEqual(other.fare_trace['experiment']['kind'], 'mutex_manual')
        self.assertEqual(other.fare_trace['global_conflict_domains'], ['global-pay'])

    def test_conflict_domains_are_deduped_and_sorted(self):
        first = dict(ROWS[0], ref='lock-a', namespace='dup-domain', flag='flag-a',
                      reserved=[], lane='global')
        second = dict(ROWS[0], ref='lock-b', namespace='dup-domain', flag='flag-b',
                      reserved=[], lane='desk')
        frame = incoming(**{'occupied_namespaces': ['dup-domain']})
        frame.fare_trace['experiment'] = {'arm':'pilot','kind':'variant','control':'desk'}
        service.evaluate(frame, [first, second])
        self.assertEqual(frame.fare_trace['conflict_domains'], ['dup-domain'])
        self.assertEqual(frame.fare_exclusions['parallel_experiment'], 1)
