import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from f4_scheduler import HEALTH_PATH, WORKERS, run, wake_capture

NOW = datetime(2026, 11, 10, 1, 30, tzinfo=timezone.utc)


class FakeAPI:
    def __init__(self, age=None, active=False, fail_dispatch=False, next_window=None):
        self.age, self.active, self.fail_dispatch = age, active, fail_dispatch
        self.next_window = next_window or {}
        self.calls, self.health = [], None

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if method == 'GET' and '/runs?' in path:
            return {'workflow_runs': [{'id': 9, 'status': 'queued'}] if self.active else []}
        if method == 'GET' and path.startswith('/contents/' + HEALTH_PATH):
            return {'sha': 'previous-health'}
        if method == 'GET' and path.startswith('/contents/'):
            if self.age is None:
                return None
            data = {'checked_at': (NOW-timedelta(seconds=self.age)).isoformat(),
                    'finished_at_utc': (NOW-timedelta(seconds=self.age)).isoformat()}
            data.update(self.next_window)
            return {'content': base64.b64encode(json.dumps(data).encode()).decode(), 'sha': 'checkpoint'}
        if method == 'POST':
            if self.fail_dispatch:
                raise RuntimeError('GitHub HTTP 422')
            return None
        if method == 'PUT':
            assert path == '/contents/' + HEALTH_PATH
            assert body['sha'] == 'previous-health' and body['branch'] == 'main'
            self.health = json.loads(base64.b64decode(body['content']))
            return {}
        raise AssertionError((method, path))


class SchedulerTests(unittest.TestCase):
    def check(self, api):
        health = run('owner/test', 'fake', now=NOW, request=api, run_id='42', event_name='schedule')
        self.assertEqual(health, api.health)
        self.assertEqual(health['trigger_event'], 'schedule')
        return health

    def test_missing_or_stale_checkpoint_requests_recovery_and_saves_evidence(self):
        for age in (None, 27*3600):
            api = FakeAPI(age)
            health = self.check(api)
            self.assertEqual([r['action'] for r in health['workers']], ['dispatch_requested']*2)
            posts = [c for c in api.calls if c[0] == 'POST']
            self.assertEqual(posts[0][2], {'ref': 'main', 'inputs': {'command': 'capture'}})
            self.assertEqual(posts[1][2], {'ref': 'main', 'inputs': {}})
            self.assertTrue(all(r['completion_verified'] is False for r in health['workers']))

    def test_fresh_or_active_workers_do_not_duplicate_work(self):
        for api, action in ((FakeAPI(60), 'skip_fresh'), (FakeAPI(active=True), 'skip_active')):
            health = self.check(api)
            self.assertEqual([r['action'] for r in health['workers']], [action]*2)
            self.assertFalse(any(c[0] == 'POST' for c in api.calls))

    def test_thresholds_are_independent_for_hourly_and_daily_workers(self):
        health = self.check(FakeAPI(76*60))
        self.assertEqual([r['action'] for r in health['workers']], ['dispatch_requested', 'skip_fresh'])

    def test_open_window_within_ninety_minutes_overrides_freshness_only_for_f4(self):
        for minutes in (-2, 90):
            with self.subTest(minutes=minutes):
                target = NOW + timedelta(minutes=minutes)
                next_window = {'next_window_at': target.isoformat(),
                               'next_window_closes_at': (target + timedelta(minutes=5)).isoformat()}
                api = FakeAPI(age=60, next_window=next_window)
                health = self.check(api)
                capture, titan = health['workers']
                self.assertEqual(capture['action'], 'dispatch_requested')
                self.assertEqual(capture['dispatch_reason'], 'nearby_capture_window')
                self.assertEqual(capture['next_window_at'], next_window['next_window_at'])
                self.assertEqual(capture['next_window_closes_at'], next_window['next_window_closes_at'])
                self.assertEqual(titan['action'], 'skip_fresh')
                posts = [call for call in api.calls if call[0] == 'POST']
                self.assertEqual(posts, [('POST', '/actions/workflows/f4-shadow.yml/dispatches',
                                          {'ref': 'main', 'inputs': {'command': 'capture'}})])

    def test_ineligible_or_unusable_window_leaves_normal_freshness_rule_in_place(self):
        for target, closes in ((91, 96), (-5, 0), (30, 29), (30, 30), (30, None)):
            with self.subTest(target=target, closes=closes):
                next_window = {'next_window_at': (NOW + timedelta(minutes=target)).isoformat(),
                               'next_window_closes_at': (
                                   (NOW + timedelta(minutes=closes)).isoformat() if closes is not None else None)}
                api = FakeAPI(age=60, next_window=next_window)
                health = self.check(api)
                self.assertEqual(health['workers'][0]['action'], 'skip_fresh')
                self.assertFalse(any(call[0] == 'POST' for call in api.calls))

    def test_active_worker_keeps_priority_over_a_nearby_window(self):
        api = FakeAPI(age=60, active=True, next_window={
            'next_window_at': NOW.isoformat(),
            'next_window_closes_at': (NOW + timedelta(minutes=5)).isoformat(),
        })
        health = self.check(api)
        self.assertEqual(health['workers'][0]['action'], 'skip_active')
        self.assertFalse(any(call[0] == 'POST' for call in api.calls))

    def test_future_checkpoint_is_error_preserved_without_dispatch(self):
        api = FakeAPI(-1)
        health = self.check(api)
        self.assertEqual(health['status'], 'error')
        self.assertTrue(all(r['action'] == 'error' for r in health['workers']))
        self.assertFalse(any(c[0] == 'POST' for c in api.calls))

    def test_recent_idle_checkpoint_with_distant_window_does_not_wake_capture(self):
        for state in ('no_nearby_unrecorded_window', 'complete_or_no_nearby_window'):
            with self.subTest(state=state):
                target = NOW + timedelta(minutes=351)
                plan = {'state': state, 'arm_minutes': 350, 'next_window_at': target.isoformat(),
                        'next_window_closes_at': (target + timedelta(minutes=20)).isoformat()}
                api = FakeAPI(age=4 * 3600, next_window=plan)
                capture, titan = self.check(api)['workers']
                self.assertEqual(capture['action'], 'skip_distant_capture_window')
                self.assertEqual(capture['next_window_at'], plan['next_window_at'])
                self.assertEqual(titan['action'], 'skip_fresh')
                self.assertFalse(any(call[0] == 'POST' for call in api.calls))

    def test_unknown_or_stale_plan_and_in_range_target_preserve_capture_recovery(self):
        for age, state, arm, target_mins, closes_mins in (
            (4 * 3600 + 1, 'no_nearby_unrecorded_window', 350, 351, 371),
            (120 * 60, 'waiting', 350, 351, 371),
            (120 * 60, 'no_nearby_unrecorded_window', True, 351, 371),
            (120 * 60, 'no_nearby_unrecorded_window', 351, 352, 372),
            (120 * 60, 'no_nearby_unrecorded_window', 350, 351, 350),
            (120 * 60, 'no_nearby_unrecorded_window', 350, 350, 370),
        ):
            with self.subTest(age=age, state=state, arm=arm, target_mins=target_mins, closes_mins=closes_mins):
                plan = {'state': state, 'arm_minutes': arm,
                        'next_window_at': (NOW + timedelta(minutes=target_mins)).isoformat(),
                        'next_window_closes_at': (NOW + timedelta(minutes=closes_mins)).isoformat()}
                capture, titan = self.check(FakeAPI(age=age, next_window=plan))['workers']
                self.assertEqual(capture['action'], 'dispatch_requested')
                self.assertEqual(titan['action'], 'skip_fresh')

    def test_failed_dispatch_is_recorded_and_not_retried(self):
        api = FakeAPI(None, fail_dispatch=True)
        health = self.check(api)
        self.assertEqual(health['status'], 'error')
        self.assertEqual(len([c for c in api.calls if c[0] == 'POST']), 2)


class CaptureFallbackTests(unittest.TestCase):
    # Four Team ran at 21:21 HK, while the next F4 run was after kickoff.
    RESCUE_AT = datetime(2026, 12, 3, 13, 21, tzinfo=timezone.utc)
    TARGET = {
        'at': datetime(2026, 12, 3, 17, tzinfo=timezone.utc),
        'closes_at': datetime(2026, 12, 3, 17, 20, tzinfo=timezone.utc),
    }

    def check(self, api, targets=None):
        return wake_capture('owner/test', 'fake', now=self.RESCUE_AT,
                            targets=[self.TARGET] if targets is None else targets,
                            arm_minutes=350, request=api)

    def test_four_team_event_requests_only_capture_without_health_write(self):
        api = FakeAPI(age=60)
        result = self.check(api)
        self.assertEqual(result, {'action': 'dispatch_requested', 'completion_verified': False})
        self.assertEqual(api.calls, [
            ('GET', '/actions/workflows/f4-shadow.yml/runs?branch=main&per_page=20', None),
            ('POST', '/actions/workflows/f4-shadow.yml/dispatches', {'ref': 'main', 'inputs': {'command': 'capture'}}),
        ])

    def test_each_active_or_pending_state_prevents_duplicate(self):
        for status in ('queued', 'in_progress', 'waiting', 'requested', 'pending'):
            with self.subTest(status=status):
                calls = []

                def request(method, path, body):
                    calls.append(method)
                    return {'workflow_runs': [{'id': 9, 'status': status}]}

                result = self.check(request)
                self.assertEqual(result, {'action': 'skip_active', 'active_run_ids': [9]})
                self.assertEqual(calls, ['GET'])

    def test_empty_closed_or_far_window_does_not_contact_github(self):
        for targets in ([], [{**self.TARGET, 'closes_at': self.RESCUE_AT}],
                        [{'at': self.RESCUE_AT + timedelta(minutes=351),
                          'closes_at': self.RESCUE_AT + timedelta(minutes=371)}]):
            with self.subTest(targets=targets):
                api = FakeAPI()
                self.assertEqual(self.check(api, targets), {'action': 'skip_no_nearby_window'})
                self.assertEqual(api.calls, [])


if __name__ == '__main__':
    unittest.main()
