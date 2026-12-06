"""Bounded scheduler health check and repository-local recovery requests."""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

HEALTH_PATH = 'data/f4/status/scheduler-health.json'
ACTIVE = {'queued', 'in_progress', 'waiting', 'requested', 'pending'}
WORKERS = (
    ('f4-shadow.yml', 'data/f4/status/watch-latest.json', 'checked_at', 75 * 60, {'command': 'capture'}),
    ('f4-titan-history.yml', 'data/f4/titan-history/status.json', 'finished_at_utc', 26 * 3600, {}),
)


def instant(value):
    if not isinstance(value, str):
        raise ValueError('checkpoint timestamp missing')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.utcoffset() is None:
        raise ValueError('checkpoint timestamp requires timezone')
    return result.astimezone(timezone.utc)


def capture_window(checkpoint):
    try:
        target = instant(checkpoint.get('next_window_at'))
        closes = instant(checkpoint.get('next_window_closes_at'))
    except ValueError:
        return None
    if target < closes:
        return target, closes
    return None


def idle_window_is_distant(checkpoint, age, target, now):
    arm = checkpoint.get('arm_minutes')
    return (checkpoint.get('state') in ('no_nearby_unrecorded_window', 'complete_or_no_nearby_window')
            and age <= 4 * 3600
            and type(arm) in (int, float) and 1 <= arm <= 350
            and target > now + timedelta(minutes=arm))


class Client:
    def __init__(self, repo, token, request=None):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
            raise ValueError('repository identity invalid')
        self.repo, self.token, self.request = repo, token, request

    def call(self, method, path, body=None):
        if self.request:
            return self.request(method, path, body)
        headers = {'Authorization': 'Bearer ' + self.token,
                   'Accept': 'application/vnd.github+json', 'User-Agent': 'f4-scheduler-health'}
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            headers['Content-Type'] = 'application/json'
        url = 'https://api.github.com/repos/' + self.repo + path
        try:
            with urlopen(Request(url, data=data, headers=headers, method=method), timeout=20) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as exc:
            if method == 'GET' and exc.code == 404 and path.startswith('/contents/'):
                return None
            raise RuntimeError('GitHub HTTP ' + str(exc.code)) from None
        except (URLError, TimeoutError):
            raise RuntimeError('GitHub network request failed') from None

    def active_runs(self, workflow):
        runs = self.call('GET', '/actions/workflows/' + workflow + '/runs?branch=main&per_page=20')['workflow_runs']
        return [r['id'] for r in runs if r.get('status') in ACTIVE]

    def content(self, path):
        record = self.call('GET', '/contents/' + path + '?ref=main')
        if record is None:
            return None
        return json.loads(base64.b64decode(record['content']))

    def save_health(self, health):
        previous = self.call('GET', '/contents/' + HEALTH_PATH + '?ref=main')
        body = {'message': 'chore(f4): record scheduler health', 'branch': 'main',
                'content': base64.b64encode((json.dumps(health, ensure_ascii=False, indent=2) + '\n').encode()).decode()}
        if previous is not None:
            body['sha'] = previous['sha']
        self.call('PUT', '/contents/' + HEALTH_PATH, body)


def wake_capture(repo, token, *, now, targets, arm_minutes, request=None):
    """Request just the F4 capture worker from an existing prematch runner."""
    deadline = now + timedelta(minutes=arm_minutes)
    if not any(t['at'] <= deadline and now < t['closes_at'] for t in targets):
        return {'action': 'skip_no_nearby_window'}
    client = Client(repo, token, request)
    workflow, _, _, _, inputs = WORKERS[0]
    active = client.active_runs(workflow)
    if active:
        return {'action': 'skip_active', 'active_run_ids': active}
    # A recent run can have exited before a fixture came into range. The
    # current window and active runs matter more than that old checkpoint.
    client.call('POST', '/actions/workflows/' + workflow + '/dispatches', {'ref': 'main', 'inputs': inputs})
    return {'action': 'dispatch_requested', 'completion_verified': False}


def run(repo, token, *, now=None, request=None, run_id=None, event_name=None):
    now = now or datetime.now(timezone.utc)
    if now.utcoffset() is None:
        raise ValueError('health check requires timezone')
    client = Client(repo, token, request)
    health = {'checked_at': now.astimezone(timezone.utc).isoformat(), 'repository': repo,
              'run_id': run_id, 'trigger_event': event_name, 'workers': [], 'status': 'ok'}
    for workflow, path, time_key, max_age, inputs in WORKERS:
        record = {'workflow': workflow, 'checkpoint_path': path}
        health['workers'].append(record)
        try:
            active = client.active_runs(workflow)
            if active:
                record.update(action='skip_active', active_run_ids=active)
                continue
            checkpoint = client.content(path)
            if checkpoint is not None:
                checked = instant(checkpoint.get(time_key))
                age = (now - checked).total_seconds()
                record.update(checkpoint_at=checked.isoformat(), age_seconds=age)
                if age < 0:
                    raise ValueError('checkpoint timestamp is in the future')
                window = capture_window(checkpoint) if workflow == WORKERS[0][0] else None
                if window:
                    target, closes = window
                    if now < closes and target <= now + timedelta(minutes=90):
                        record.update(dispatch_reason='nearby_capture_window',
                                      next_window_at=target.isoformat(), next_window_closes_at=closes.isoformat())
                    elif idle_window_is_distant(checkpoint, age, target, now):
                        record.update(action='skip_distant_capture_window',
                                      next_window_at=target.isoformat(), next_window_closes_at=closes.isoformat())
                        continue
                if age <= max_age and 'dispatch_reason' not in record:
                    record['action'] = 'skip_fresh'
                    continue
            client.call('POST', '/actions/workflows/' + workflow + '/dispatches', {'ref': 'main', 'inputs': inputs})
            record.update(action='dispatch_requested', completion_verified=False)
        except (RuntimeError, ValueError, KeyError, TypeError) as exc:
            record.update(action='error', error=str(exc))
            health['status'] = 'error'
    client.save_health(health)
    return health


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture-fallback', action='store_true')
    args = parser.parse_args()
    repo, token = os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_TOKEN']
    if args.capture_fallback:
        from f4_watch import F4_WATCH_ARM_MINUTES, fixture_targets

        now = datetime.now(timezone.utc)
        root = Path(__file__).resolve().parents[2]
        result = wake_capture(repo, token, now=now, targets=fixture_targets(root, now),
                              arm_minutes=F4_WATCH_ARM_MINUTES)
    else:
        result = run(repo, token, run_id=os.environ.get('GITHUB_RUN_ID'),
                     event_name=os.environ.get('GITHUB_EVENT_NAME'))
    print(json.dumps(result, ensure_ascii=False))
    # Operational failures stay explicit in the saved health record. Repeated
    # hourly API failures must not create a stream of failure emails.
    # Unexpected code errors and inability to save health still fail the job.
    raise SystemExit(0)
