from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.config import _token_hashes
from app.core import utcnow

OWNER = {'Authorization': 'Bearer owner'}
HELPER = {'Authorization': 'Bearer helper'}
DUE = '/api/assistant/analysis-schedule'


@pytest.fixture
def owner(make_client):
    return make_client(api_token_hashes=_token_hashes('owner'), assistant_token_hashes=_token_hashes('helper'))


def test_task_access_and_defaults(owner, client):
    assert client.get('/api/tasks').status_code == 403
    assert client.patch('/api/tasks/backup', json={'schedule': '00:00'}).status_code == 403
    assert owner.get('/api/tasks').status_code == 401
    assert owner.get('/api/tasks', headers=HELPER).status_code == 403
    assert owner.patch('/api/tasks/calendar', headers=HELPER, json={'paused': True}).status_code == 403
    assert owner.get(DUE, headers=OWNER).status_code == 403
    data = owner.get('/api/tasks', headers=OWNER).json()
    assert data['backup'] == dict(schedule='03:25', timezone='Asia/Shanghai', checkFrequency='weekly', checkWeekday=6)
    assert data['analysis']['schedule'] == '02:30'
    assert data['calendar']['schedule'] == '02:20'


def test_task_validation_and_persistence(owner):
    for key in ('analysis', 'backup', 'calendar'):
        url = '/api/tasks/' + key
        for schedule in ('24:00', '12:60', '2:00', None, 5):
            assert owner.patch(url, headers=OWNER, json={'schedule': schedule}).status_code == 400
        if key != 'calendar':
            assert owner.patch(url, headers=OWNER, json={'paused': True}).status_code == 400
    for bad in ({'checkWeekday': True}, {'checkWeekday': 7}, {'checkFrequency': 'never'}):
        assert owner.patch('/api/tasks/backup', headers=OWNER, json=bad).status_code == 400
    plan = dict(checkWeekday=0, checkFrequency='monthly', schedule='23:59')
    assert owner.patch('/api/tasks/backup', headers=OWNER, json=plan).status_code == 200
    assert owner.get('/api/tasks', headers=OWNER).json()['backup'] == dict(plan, timezone='Asia/Shanghai')
    changes = dict(schedule='06:00', paused=True, excludePatterns=['工作'])
    assert owner.patch('/api/tasks/calendar', headers=OWNER, json=changes).status_code == 200
    current = owner.get('/api/calendar-worker', headers=OWNER).json()
    assert all(current[k] == v for k, v in changes.items())


def test_analysis_due_uses_local_day_and_one_run(owner, db, monkeypatch):
    now = datetime(2026, 1, 1, 16, 5, tzinfo=timezone.utc)
    monkeypatch.setattr('app.services.tasks.utcnow', lambda: now)
    db.analysis_runs.insert_one({'ok': True, 'finishedAt': now - timedelta(minutes=6)})
    assert not owner.get(DUE, headers=HELPER).json()['due']
    assert owner.patch('/api/tasks/analysis', headers=OWNER, json={'schedule': '00:05'}).status_code == 200
    assert owner.get(DUE, headers=HELPER).json()['due']
    db.analysis_runs.insert_one({'ok': False, 'finishedAt': now})
    assert not owner.get(DUE, headers=HELPER).json()['due']


def test_calendar_health(owner, db):
    def check():
        report = owner.get('/api/status', headers=OWNER).json()
        return next(item for item in report['checks'] if item['key'] == 'calendar')

    assert check()['level'] == 'disabled'
    worker = owner.app.state.calendar
    worker.credentials = 'test-only'
    assert check()['level'] == 'unknown'
    db.calendar_worker.insert_one(dict(_id='settings', lastSuccess=utcnow(), counts={'created': 3}))
    assert check()['level'] == 'ok' and '新增 3 条' in check()['summary']
    with worker.lock:
        assert check()['level'] == 'running'
    db.calendar_worker.update_one({}, {'$set': {'lastSuccess': utcnow() - timedelta(days=3)}})
    assert check()['level'] == 'warning'
    db.calendar_worker.update_one({}, {'$set': {'error': '同步失败'}})
    assert check()['level'] == 'error'
    worker.configure({'paused': True})
    assert check()['level'] == 'disabled'
