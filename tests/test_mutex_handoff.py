"""互斥转人工分流契约的端到端回归。

覆盖任务要求的六条业务规则：
1. 命中实验互斥的会话仍拿到合规的人工补票入口，并标出冲突域；
2. 全域保留（reserved=['*']）生效时，域内所有操作者转人工；
3. 曝光记录区分 mutex_manual 与自然分到对照组的 control；
4. 互斥转人工的有效回执在互斥解除后仍可入账；
5. 互斥回执不计入实验失败率/熔断统计，真实变体回执仍能触发熔断；
6. HTTP 分流接口与回执接口走同一业务路径。
"""
import json
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from railentry.cli import SAMPLES
from railentry.desk import FareDesk
from railentry.gateway import Gateway, RequestHandler
from railentry.schema import ContractError

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / 'configs' / 'demo-access.json'
TOKEN = 'railentry-replay-local'


class MutexHandoffBase(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.engine = FareDesk(self.root / 'mutex.sqlite3')
        self.sample = json.loads(SAMPLES.read_text(encoding='utf-8'))
        self.engine.publish(self.sample['seed'])

    def demand(self, at=None, **facts):
        request = json.loads(json.dumps(self.sample['demand']))
        if at is not None:
            request['at'] = at
        request['facts'] = dict(self.sample['demand']['facts'])
        request['facts'].update(facts)
        return request

    def lookup_row(self, exposure):
        with self.engine.journal.transaction() as db:
            return dict(db.execute('SELECT * FROM lookups WHERE id=?', (exposure,)).fetchone())

    def publish_rows(self, stage, rows, command, expected):
        release = {'command': command, 'expected': expected, 'reason': 'mutex regression',
                   'operations': {stage: rows}}
        return self.engine.publish(release)


class TestMutexHandoffRouting(MutexHandoffBase):
    def test_mutex_session_gets_compliant_desk_entry_and_marks_domain(self):
        response = self.engine.lookup(self.demand(**{'occupied_namespaces': ['rail-payment']}))
        context = response['context']
        assignment = context['experiment']

        self.assertEqual(context['allocation_kind'], 'mutex_manual')
        self.assertEqual(assignment['arm'], 'desk')
        self.assertEqual(assignment['kind'], 'mutex_manual')
        self.assertEqual(assignment['reason'], 'parallel_experiment')
        self.assertEqual(assignment['conflict_domains'], ['rail-payment'])
        self.assertEqual(context['blocked_namespaces'], ['rail-payment'])
        self.assertEqual(context['conflict_domains'], ['rail-payment'])
        self.assertEqual(response['reasons']['parallel_experiment'], 1)

        # 合规入口仍然由同一条交付路径产出：列车员补票服务台 + crew 交接。
        self.assertTrue(response['result'])
        delivered = response['result'][0]
        self.assertEqual(delivered['ref'], 'replacement-a')
        self.assertEqual(delivered['ticket_destination']['arm'], 'desk')
        self.assertEqual(delivered['ticket_destination']['allocation_kind'], 'mutex_manual')
        navigation = delivered['fare_navigation']
        self.assertEqual(navigation['handoff'], 'crew')
        self.assertEqual(navigation['handoff_reason'], 'mutex_conflict')
        self.assertEqual(navigation['conflict_domains'], ['rail-payment'])
        self.assertEqual(context['decision'], 'route-ticket_ready')

        row = self.lookup_row(response['request'])
        self.assertEqual(row['experiment'], 'interval-fare')
        self.assertEqual(row['arm'], 'desk')
        self.assertEqual(row['allocation_kind'], 'mutex_manual')
        self.assertEqual(json.loads(row['conflict_domains']), ['rail-payment'])

    def test_exposure_record_distinguishes_mutex_from_natural_control(self):
        # 把实验流量全部切到对照桶：无互斥时是“自然分到对照组”。
        control_policy = [dict(self.sample['seed']['operations']['rail_experiment'][0], traffic=0)]
        self.publish_rows('rail_experiment', control_policy, 'all-control-bucket', 1)

        natural = self.engine.lookup(self.demand())
        self.assertEqual(natural['context']['experiment']['arm'], 'desk')
        self.assertEqual(natural['context']['allocation_kind'], 'control')
        natural_row = self.lookup_row(natural['request'])
        self.assertEqual(natural_row['arm'], 'desk')
        self.assertEqual(natural_row['allocation_kind'], 'control')

        mutex = self.engine.lookup(self.demand(**{'occupied_namespaces': ['rail-payment']}))
        self.assertEqual(mutex['context']['allocation_kind'], 'mutex_manual')
        mutex_row = self.lookup_row(mutex['request'])
        self.assertEqual(mutex_row['arm'], 'desk')
        self.assertEqual(mutex_row['allocation_kind'], 'mutex_manual')

        # 两条曝光最终都落在 desk 臂，仅凭 arm 无法区分；分类列必须分开。
        self.assertNotEqual(natural_row['allocation_kind'], mutex_row['allocation_kind'])

    def test_wildcard_reservation_hands_every_actor_to_manual(self):
        wildcard = [{
            'ref': 'global-reservation', 'starts': 19000, 'lane': 'global',
            'namespace': 'global-pay-domain', 'reserved': ['*'], 'flag': 'global-checkout-flag',
        }]
        self.publish_rows('ticket_namespace', wildcard, 'global-reserve', 1)

        for actor in ('operator', 'partner'):
            request = self.demand()
            request['actor'] = actor
            response = self.engine.lookup(request)
            context = response['context']
            self.assertEqual(context['allocation_kind'], 'mutex_manual')
            self.assertEqual(context['experiment']['arm'], 'desk')
            self.assertTrue(context['global_reservation'])
            self.assertEqual(context['global_conflict_domains'], ['global-pay-domain'])
            self.assertEqual(context['conflict_domains'], ['global-pay-domain'])
            self.assertEqual([item['ref'] for item in response['result']], ['replacement-a'])
            self.assertEqual(response['result'][0]['fare_navigation']['handoff'], 'crew')
            row = self.lookup_row(response['request'])
            self.assertEqual(row['actor'], actor)
            self.assertEqual(row['allocation_kind'], 'mutex_manual')

    def test_lane_scoped_wildcard_only_affects_its_domain(self):
        wildcard = [{
            'ref': 'desk-domain-reservation', 'starts': 19000, 'lane': 'desk',
            'namespace': 'desk-pay-domain', 'reserved': ['*'], 'flag': 'desk-checkout-flag',
        }]
        self.publish_rows('ticket_namespace', wildcard, 'desk-reserve', 1)

        in_domain = self.engine.lookup({**self.demand(), 'scope': 'desk'})
        self.assertEqual(in_domain['context']['allocation_kind'], 'mutex_manual')
        self.assertEqual(in_domain['context']['conflict_domains'], ['desk-pay-domain'])

        out_of_domain = self.engine.lookup({**self.demand(), 'scope': 'station-hall'})
        self.assertNotEqual(out_of_domain['context'].get('allocation_kind'), 'mutex_manual')
        self.assertEqual(out_of_domain['context']['experiment']['arm'], 'pilot')
        self.assertEqual([item['ref'] for item in out_of_domain['result']], ['replacement-b'])


class TestMutexReceiptLedger(MutexHandoffBase):
    def _mutex_exposure(self, at=20000):
        response = self.engine.lookup(self.demand(at=at, **{'occupied_namespaces': ['rail-payment']}))
        self.assertEqual(response['context']['allocation_kind'], 'mutex_manual')
        return response

    def test_valid_receipt_books_after_mutex_is_lifted(self):
        response = self._mutex_exposure()
        exposure = response['request']

        # 互斥规则被发布删除（互斥解除）。
        self.publish_rows('ticket_namespace', [{'ref': 'desk-policy', 'delete': True}],
                          'lift-mutex', 1)

        observation = {'exposure': exposure, 'actor': 'operator', 'event': 'observed-failure',
                       'success': False, 'elapsed_ms': 1400, 'at': 20002}
        booked = self.engine.feedback(observation)
        self.assertEqual(booked['status'], 'recorded')
        replayed = self.engine.feedback(observation)
        self.assertEqual(replayed['status'], 'replayed')

        with self.engine.journal.transaction() as db:
            count = db.execute('SELECT count(*) AS c FROM feedback WHERE exposure=?', (exposure,)).fetchone()['c']
            self.assertEqual(count, 1)

        # 回执归属由不可变曝光记录决定，换操作者仍被拒绝。
        with self.assertRaises(ContractError) as denied:
            self.engine.feedback(dict(observation, actor='intruder', event='other-event'))
        self.assertEqual(denied.exception.code, 'unknown_exposure')

        # 互斥解除后，携带占用事实的新会话不再被转人工。
        again = self.engine.lookup(self.demand(at=20005, **{'occupied_namespaces': ['rail-payment']}))
        self.assertEqual(again['context']['experiment']['arm'], 'pilot')
        self.assertEqual(again['context']['allocation_kind'], 'variant')

    def test_mutex_receipts_excluded_from_circuit_breaker(self):
        exposures = []
        for index, at in enumerate((20000, 20001, 20002, 20003)):
            exposures.append(self._mutex_exposure(at=at)['request'])
        for index, exposure in enumerate(exposures):
            outcome = self.engine.feedback({'exposure': exposure, 'actor': 'operator',
                                            'event': 'observed-failure', 'success': False,
                                            'elapsed_ms': 9000, 'at': 20000 + index + 1})
            self.assertEqual(outcome['status'], 'recorded')

        with self.engine.journal.transaction() as db:
            # 熔断统计窗口里不应出现任何互斥回执分组。
            self.assertEqual(self.engine.journal.measured(db, 20010), {})

        normal = self.engine.lookup(self.demand(at=20010))
        self.assertEqual(normal['context']['experiment']['arm'], 'pilot')
        self.assertEqual(normal['context']['allocation_kind'], 'variant')
        self.assertNotIn('rail_entry_circuit_open', normal['reasons'])
        self.assertEqual([item['ref'] for item in normal['result']], ['replacement-b'])

        # 对照：真实变体臂的失败回执仍按原规则触发熔断。
        pilot = self.engine.lookup(self.demand(at=20011))
        self.assertEqual(pilot['context']['allocation_kind'], 'variant')
        self.engine.feedback({'exposure': pilot['request'], 'actor': 'operator',
                              'event': 'observed-failure', 'success': False,
                              'elapsed_ms': 1400, 'at': 20012})
        tripped = self.engine.lookup(self.demand(at=20013))
        self.assertEqual(tripped['context']['experiment']['arm'], 'desk')
        self.assertEqual(tripped['context']['experiment']['reason'], 'rail_entry_circuit_open')
        self.assertEqual(tripped['reasons']['rail_entry_circuit_open'], 1)

    def test_concurrent_mutex_lookups_all_record_distinct_exposures(self):
        # 并发分流不得共用/串改曝光台账。
        def route(_):
            desk = FareDesk(self.engine.journal.filename)
            response = desk.lookup(self.demand(**{'occupied_namespaces': ['rail-payment']}))
            return response['request'], response['context']['allocation_kind']

        with ThreadPoolExecutor(max_workers=4) as pool:
            observed = list(pool.map(route, range(8)))
        self.assertEqual({kind for _, kind in observed}, {'mutex_manual'})
        self.assertEqual(len({exposure for exposure, _ in observed}), 8)


class TestMutexHandoffHttp(MutexHandoffBase):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), RequestHandler)
        self.server.desk = self.engine
        self.server.gateway = Gateway(CONFIG)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method, path, payload, token=TOKEN):
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={'Content-Type': 'application/json; charset=utf-8',
                     'Authorization': f'Bearer {token}'})
        with self.opener.open(request, timeout=8) as response:
            return response.status, json.loads(response.read().decode('utf-8'))

    def test_http_route_returns_compliant_entry_and_records_outcome(self):
        status, receipt = self.call('POST', '/api/releases', self.sample['seed'])
        self.assertEqual(status, 200)
        self.assertEqual(receipt['revision'], 1)

        request = self.demand(at=20000, **{'occupied_namespaces': ['rail-payment']})
        status, answer = self.call('POST', '/api/route-ticket', request)
        self.assertEqual(status, 200)
        self.assertEqual(answer['context']['allocation_kind'], 'mutex_manual')
        self.assertEqual(answer['context']['conflict_domains'], ['rail-payment'])
        self.assertEqual(answer['result'][0]['ref'], 'replacement-a')

        status, outcome = self.call('POST', '/api/outcomes', {
            'exposure': answer['request'], 'actor': 'operator', 'event': 'observed-failure',
            'success': False, 'elapsed_ms': 1200, 'at': 20002})
        self.assertEqual(status, 200)
        self.assertEqual(outcome['status'], 'recorded')

        # 无凭据调用被网关拒绝。
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.call('POST', '/api/route-ticket', self.demand(), token='not-a-real-token')
        self.assertEqual(denied.exception.code, 401)
