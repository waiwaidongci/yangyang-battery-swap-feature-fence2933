import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

from service.application import Application
from service.domain import morning, morning_dispatch, workflow
from service.errors import ServiceError


SAMPLE_SPEC = {
    'shift': 'sample-shift',
    'bays': [
        {'key': 'bay-a', 'available_wh': 430, 'max_spread_mv': 40, 'plug': 'plug-x'},
        {'key': 'bay-b', 'available_wh': 320, 'max_spread_mv': 0, 'plug': 'plug-x'},
    ],
    'forecasts': [
        {'name': 'f1-favorite', 'riders': [
            {'key': 'r1', 'min_wh': 320, 'max_spread_mv': 40, 'plug': 'plug-x', 'can_wait': True},
            {'key': 'r2-long', 'min_wh': 430, 'max_spread_mv': 40, 'plug': 'plug-x'}]},
        {'name': 'f2-b-only', 'riders': [
            {'key': 'r1', 'min_wh': 320, 'max_spread_mv': 40, 'plug': 'plug-x', 'can_wait': True},
            {'key': 'r3-small', 'min_wh': 320, 'max_spread_mv': 0, 'plug': 'plug-x'}]},
        {'name': 'f3-alone', 'riders': [
            {'key': 'r1', 'min_wh': 320, 'max_spread_mv': 40, 'plug': 'plug-x', 'can_wait': True}]},
        {'name': 'f4-two-flex', 'riders': [
            {'key': 'r1', 'min_wh': 320, 'max_spread_mv': 40, 'plug': 'plug-x', 'can_wait': True},
            {'key': 'r4-flex', 'min_wh': 320, 'max_spread_mv': 40, 'plug': 'plug-x'}]},
    ],
    'favorite': 'f1-favorite',
    'at': 100,
}

FLEX_RIDER = {'key': 'r1', 'min_wh': 320, 'max_spread_mv': 40, 'plug': 'plug-x', 'can_wait': True}
LONG_RIDER = {'key': 'r2-long', 'min_wh': 430, 'max_spread_mv': 40, 'plug': 'plug-x'}
SMALL_RIDER = {'key': 'r3-small', 'min_wh': 320, 'max_spread_mv': 0, 'plug': 'plug-x'}


class PlanningTests(unittest.TestCase):
    def test_sample_shift_meets_all_three_floors(self):
        spec = morning.open_request(SAMPLE_SPEC)
        plan = morning.plan_shift(spec)
        self.assertTrue(plan['accepted'])
        selection = plan['selection']
        self.assertGreaterEqual(selection['favorite_ratio'], 0.80)
        self.assertGreaterEqual(selection['worst_ratio'], 0.65)
        self.assertGreaterEqual(selection['firm_first_rate'], 2 / 3)
        for row in selection['stats']:
            self.assertGreaterEqual(row['offline_optimum'], 1)

    def test_offline_optimum_matches_hand_analysis(self):
        spec = morning.open_request(SAMPLE_SPEC)
        self.assertEqual(morning.offline_optimum(spec['bays'], spec['forecasts'][0]['riders']), 2)
        self.assertEqual(morning.offline_optimum(spec['bays'], spec['forecasts'][2]['riders']), 1)

    def test_infeasible_floors_are_rejected(self):
        data = {**SAMPLE_SPEC, 'worst_ratio_bp': 9900}
        plan = morning.plan_shift(morning.open_request(data))
        self.assertFalse(plan['accepted'])
        self.assertIsNone(plan['selection'])

    def test_selected_plan_is_not_dominated_by_any_feasible_alternative(self):
        plan = morning.plan_shift(morning.open_request(SAMPLE_SPEC))
        selection = plan['selection']
        metric_names = ('favorite_ratio', 'worst_ratio', 'firm_first_rate')
        for candidate in plan['evaluations']:
            no_worse = all(candidate[name] >= selection[name] for name in metric_names)
            strictly_better = any(candidate[name] > selection[name] for name in metric_names)
            self.assertFalse(no_worse and strictly_better,
                             f"probability {candidate['firm_probability']} dominates the selection")
        self.assertIn(selection['firm_probability'], plan['pareto_frontier'])

    def test_forecast_without_any_usable_bay_is_rejected(self):
        data = {**SAMPLE_SPEC,
                'forecasts': [{'name': 'hopeless', 'riders': [
                    {'key': 'x', 'min_wh': 900, 'max_spread_mv': 0, 'plug': 'plug-x'}]}],
                'favorite': 'hopeless'}
        with self.assertRaises(ServiceError) as raised:
            morning.plan_shift(morning.open_request(data))
        self.assertEqual(raised.exception.code, 'unreachable_forecast')

    def test_validation_rejects_too_many_forecasts(self):
        forecasts = [dict(forecast, name=f'f{i}') for i, forecast in enumerate(SAMPLE_SPEC['forecasts'])]
        forecasts.append({'name': 'f5', 'riders': [FLEX_RIDER]})
        with self.assertRaises(ValueError):
            morning.open_request({**SAMPLE_SPEC, 'forecasts': forecasts, 'favorite': 'f0'})


class MorningApplicationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.app = Application(Path(self.directory.name) / 'morning.db', workflow.configure,
                               workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.opened = self.app.dispatch(workflow.MORNING_ACTIONS['open_shift'], SAMPLE_SPEC)[0]
        self.assertTrue(self.opened['accepted'])

    def invoke(self, action, data):
        return self.app.dispatch(workflow.MORNING_ACTIONS[action], data)[0]

    def issue(self, receipt, rider, shift='sample-shift'):
        return self.invoke('issue', {'shift': shift, 'receipt': receipt, 'rider': rider})

    def test_open_shift_is_idempotent_and_rejects_revised_content(self):
        again = self.invoke('open_shift', SAMPLE_SPEC)
        self.assertTrue(again['reused'])
        revised = {**SAMPLE_SPEC, 'bays': [
            {'key': 'bay-a', 'available_wh': 500, 'max_spread_mv': 40, 'plug': 'plug-x'},
            {'key': 'bay-b', 'available_wh': 320, 'max_spread_mv': 0, 'plug': 'plug-x'}]}
        with self.assertRaises(ServiceError) as raised:
            self.invoke('open_shift', revised)
        self.assertEqual(raised.exception.code, 'shift_plan_changed')

    def test_firm_ticket_reserves_bay_and_blocks_other_holders(self):
        # Force a firm first ticket by using a non-waiting rider.
        ticket = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        self.assertEqual(ticket['kind'], 'firm')
        self.assertEqual(ticket['status'], 'reserved')
        self.assertIn(ticket['bay'], ('bay-a', 'bay-b'))
        # The long-haul rider can only use bay-a; if the first firm ticket holds bay-a
        # there is no bay left, otherwise bay-a is still available.
        second = self.issue('rcpt-2', LONG_RIDER)
        if ticket['bay'] == 'bay-a':
            self.assertEqual(second['status'], 'rejected')
        else:
            self.assertEqual(second['bay'], 'bay-a')
        collected = self.invoke('collect', {'shift': 'sample-shift',
                                            'ticket_no': ticket['ticket_no'], 'at': 120})
        self.assertEqual(collected['bay'], ticket['bay'])
        view = self.invoke('read', {'shift': 'sample-shift', 'ticket_no': ticket['ticket_no']})
        self.assertEqual(view['status'], 'collected')
        self.assertEqual(view['collected_at'], 120)

    def test_standby_ticket_is_settled_by_next_arrival_or_expires_at_close(self):
        # Build a shift whose stored firm probability forces the first draw to standby.
        self._open_standby_shift('standby-settle')
        first = self.issue('rcpt-1', FLEX_RIDER, shift='standby-settle')
        self.assertEqual(first['kind'], 'standby')
        self.assertEqual(first['status'], 'standby')
        self.assertIsNone(first['bay'])
        with self.assertRaises(ServiceError) as raised:
            self.invoke('collect', {'shift': 'standby-settle',
                                    'ticket_no': first['ticket_no'], 'at': 110})
        self.assertEqual(raised.exception.code, 'ticket_not_collectable')
        second = self.app.dispatch(workflow.MORNING_ACTIONS['issue'],
                                   {'shift': 'standby-settle', 'receipt': 'rcpt-2',
                                    'rider': SMALL_RIDER})[0]
        standby_view = self.invoke('read', {'shift': 'standby-settle',
                                            'ticket_no': first['ticket_no']})
        # The small-spread rider can only use bay-b, so both riders get served.
        self.assertEqual(second['kind'], 'firm')
        self.assertEqual(second['bay'], 'bay-b')
        self.assertEqual(standby_view['status'], 'reserved')
        self.assertEqual(standby_view['bay'], 'bay-a')
        self.assertTrue(standby_view['waited_one_number'])
        new_view = self.invoke('read', {'shift': 'standby-settle',
                                        'ticket_no': second['ticket_no']})
        self.assertFalse(new_view['waited_one_number'])
    def test_standby_expires_when_nobody_else_arrives(self):
        self._open_standby_shift('standby-alone')
        first = self.issue('rcpt-1', FLEX_RIDER, shift='standby-alone')
        self.assertEqual(first['kind'], 'standby')
        closed = self.invoke('close', {'shift': 'standby-alone'})
        self.assertIn(first['ticket_no'], closed['expired_standby'])
        view = self.invoke('read', {'shift': 'standby-alone',
                                    'ticket_no': first['ticket_no']})
        self.assertEqual(view['status'], 'expired')
        with self.assertRaises(ServiceError):
            self.app.dispatch(workflow.MORNING_ACTIONS['issue'],
                              {'shift': 'standby-alone', 'receipt': 'rcpt-2',
                               'rider': LONG_RIDER})

    def _open_standby_shift(self, shift_name):
        from service.domain import morning_dispatch
        spec = morning.open_request({**SAMPLE_SPEC, 'shift': shift_name})
        plan = morning.plan_shift(spec)
        selection = plan['selection']
        # Persist the row directly with firm_probability = 0 so the first draw waits.
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                import json
                from service.codec import encode
                db.execute('''INSERT INTO morning_shift(shift,fingerprint,accepted,firm_probability,
                    favorite,bays,forecasts,floors,plan,opened_at,closed)
                    VALUES(?,?,?,?,?,?,?,?,?,?,0)''',
                           (shift_name, morning.plan_fingerprint(spec), 1, 0.0, spec['favorite'],
                            encode(spec['bays']), encode(spec['forecasts']),
                            encode(spec['floors']), encode(plan), 100))

    def test_each_bay_is_bound_to_a_single_holder_ticket(self):
        first = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        second = self.issue('rcpt-2', dict(FLEX_RIDER, can_wait=False))
        # With two bays and two eligible firm tickets, the held bays are distinct.
        if second['status'] == 'reserved':
            self.assertNotEqual(first['bay'], second['bay'])
            # The collection row always carries the exact bay reserved for that ticket.
            c1 = self.invoke('collect', {'shift': 'sample-shift',
                                         'ticket_no': first['ticket_no'], 'at': 125})
            c2 = self.invoke('collect', {'shift': 'sample-shift',
                                         'ticket_no': second['ticket_no'], 'at': 126})
            self.assertEqual(c1['bay'], first['bay'])
            self.assertEqual(c2['bay'], second['bay'])
            self.assertNotEqual(c1['bay'], c2['bay'])
        else:
            # The second rider found no bay left; only the original holder can collect.
            self.assertIsNone(second['bay'])
            ok = self.invoke('collect', {'shift': 'sample-shift',
                                         'ticket_no': first['ticket_no'], 'at': 125})
            self.assertEqual(ok['bay'], first['bay'])

    def test_ticket_remains_readable_after_shift_close(self):
        first = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        self.invoke('collect', {'shift': 'sample-shift',
                                'ticket_no': first['ticket_no'], 'at': 127})
        self.invoke('close', {'shift': 'sample-shift'})
        view = self.invoke('read', {'shift': 'sample-shift',
                                    'ticket_no': first['ticket_no']})
        self.assertEqual(view['status'], 'collected')
        self.assertEqual(view['bay'], first['bay'])
        self.assertEqual(view['collected_at'], 127)
        self.assertFalse(view['waited_one_number'])

    def test_identical_arrival_prefix_gives_identical_decision_across_forecasts(self):
        # The teller decision depends only on bays, the live arrival prefix and the
        # stored plan, never on which forecast eventually materialises.
        from service.domain import morning
        bays = morning.open_request(SAMPLE_SPEC)['bays']
        rider = morning.rider_record(FLEX_RIDER)
        seed = 'sample-shift:fixed-fingerprint'
        d1 = morning.decide_arrival(bays, set(), None, rider, 0, True, 0.75,
                                    morning.TicketRng(seed), 1)
        d2 = morning.decide_arrival(bays, set(), None, rider, 0, True, 0.75,
                                    morning.TicketRng(seed), 1)
        self.assertEqual(d1, d2)

        first = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        retry = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        self.assertTrue(retry['reused'])
        self.assertEqual((retry['ticket_no'], retry['bay']),
                         (first['ticket_no'], first['bay']))
        # A reused receipt with different content must be rejected.
        with self.assertRaises(ServiceError) as raised:
            self.app.dispatch(workflow.MORNING_ACTIONS['issue'],
                              {'shift': 'sample-shift', 'receipt': 'rcpt-1',
                               'rider': LONG_RIDER})
        self.assertEqual(raised.exception.code, 'receipt_collision')

    def test_collection_retry_is_idempotent_under_concurrent_submission(self):
        from concurrent.futures import ThreadPoolExecutor
        ticket = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        payload = {'shift': 'sample-shift', 'ticket_no': ticket['ticket_no'], 'at': 130}
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch(workflow.MORNING_ACTIONS['collect'], payload,
                                            f'collect-{ticket["ticket_no"]}'), range(16)))
        bays = {item[0]['bay'] for item in results}
        self.assertEqual(bays, {ticket['bay']})
        self.assertEqual(sum(not item[1] for item in results), 1)

    def test_collection_retry_without_idempotency_key_is_safe(self):
        ticket = self.issue('rcpt-1', dict(FLEX_RIDER, can_wait=False))
        payload = {'shift': 'sample-shift', 'ticket_no': ticket['ticket_no'], 'at': 140}
        first = self.invoke('collect', payload)
        second = self.invoke('collect', payload)
        self.assertFalse(first['reused'])
        self.assertTrue(second['reused'])
        self.assertEqual(second['bay'], ticket['bay'])
        # A different collection request against the same ticket must be rejected.
        with self.assertRaises(ServiceError) as raised:
            self.invoke('collect', {**payload, 'at': 141})
        self.assertEqual(raised.exception.code, 'collection_collision')


class SymmetryAndLatencyTests(unittest.TestCase):
    def test_identical_bays_split_first_tickets_evenly_and_quickly(self):
        import time
        spec = morning.open_request({
            'shift': 'symmetric-shift',
            'bays': [
                {'key': 'bay-a', 'available_wh': 400, 'max_spread_mv': 10, 'plug': 'plug-x'},
                {'key': 'bay-b', 'available_wh': 400, 'max_spread_mv': 10, 'plug': 'plug-x'},
            ],
            'forecasts': [{'name': 'only', 'riders': [
                {'key': 'r1', 'min_wh': 300, 'max_spread_mv': 20, 'plug': 'plug-x',
                 'can_wait': False}]}],
            'favorite': 'only',
            'at': 1,
        })
        plan = morning.plan_shift(spec)
        self.assertTrue(plan['accepted'])
        bays = spec['bays']
        rider = spec['forecasts'][0]['riders'][0]
        counts = {'bay-a': 0, 'bay-b': 0}
        durations = []
        for run in range(1024):
            rng = morning.TicketRng(f'symmetric-shift:{run}')
            start = time.perf_counter()
            choices = morning.eligible_bays(bays, {}, rider)
            chosen = rng.choice(choices, 'first-firm-bay')
            durations.append(time.perf_counter() - start)
            counts[chosen] += 1
        share_a = counts['bay-a'] / 1024
        self.assertLessEqual(abs(share_a - 0.5), 0.06)
        ordered = sorted(durations)
        p95 = ordered[int(0.95 * len(ordered)) - 1]
        self.assertLessEqual(p95, 0.08)


if __name__ == '__main__':
    unittest.main()
