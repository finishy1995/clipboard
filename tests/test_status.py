from __future__ import annotations

from datetime import timedelta

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from app.config import _token_hashes
from app.core import iso, new_id, utcnow

MB = 1024 * 1024


def add_run(db, kind: str = 'backup', ok: bool = True, hours_ago: float = 1, error: str | None = None) -> str:
    started = utcnow() - timedelta(hours=hours_ago)
    run_id = new_id('bkp')
    db.backup_runs.insert_one({'_id': run_id, 'kind': kind, 'ok': ok, 'startedAt': started,
                               'finishedAt': started + timedelta(minutes=2), 'error': None if ok else error})
    return run_id


def status(client) -> dict:
    response = client.get('/api/status')
    assert response.status_code == 200, response.text
    return response.json()


def checks(body: dict) -> dict:
    return {check['key']: check for check in body['checks']}


def test_all_ok_without_backups(client):
    body = status(client)
    assert body['alerts'] == []
    found = checks(body)
    assert found['database']['level'] == 'ok'
    assert found['storage']['level'] == 'ok'
    assert found['backup']['level'] == 'unknown'
    assert found['backup-check']['level'] == 'unknown'
    assert found['analysis']['level'] == 'unknown'
    assert found['analysis']['at'] is None
    assert body['version'] and body['checkedAt'].endswith('Z')


@pytest.mark.parametrize(('age', 'level'), [
    (timedelta(days=2, milliseconds=-1), 'ok'),
    (timedelta(days=2), 'warning'),
    (timedelta(days=7, milliseconds=-1), 'warning'),
    (timedelta(days=7), 'error'),
])
def test_analysis_status_uses_last_success_but_displays_last_execution(client, db, monkeypatch, age, level):
    now = utcnow()
    monkeypatch.setattr('app.services.status.utcnow', lambda: now)
    db.analysis_runs.insert_many([
        {'_id': 'success', 'ok': True, 'finishedAt': now - age},
        {'_id': 'failed', 'ok': False, 'finishedAt': now},
    ])
    body = status(client)
    analysis = checks(body)['analysis']
    assert analysis['level'] == level
    assert analysis['atLabel'] == '上次执行'
    assert analysis['at'] == iso(now)
    assert '上次执行失败' in analysis['summary']
    assert body['alerts'] == []


def test_analysis_status_ages_from_first_attempt_without_any_success(client, db):
    now = utcnow()
    db.analysis_runs.insert_many([
        {'_id': 'first-failed', 'ok': False, 'finishedAt': now - timedelta(days=8)},
        {'_id': 'last-failed', 'ok': False, 'finishedAt': now},
    ])
    analysis = checks(status(client))['analysis']
    assert analysis['level'] == 'error'
    assert analysis['at'] == iso(now)


def test_analysis_runs_require_assistant_and_retries_preserve_timestamp(make_client, db, monkeypatch):
    client = make_client(api_token_hashes=_token_hashes('owner'),
                         assistant_token_hashes=_token_hashes('assistant'))
    path = '/api/assistant/analysis-runs'
    owner = {'Authorization': 'Bearer owner'}
    assistant = {'Authorization': 'Bearer assistant', 'Idempotency-Key': 'analysis-run-1'}
    assert client.post(path, json={'ok': True}).status_code == 401
    assert client.post(path, headers=owner, json={'ok': True}).status_code == 403
    assert client.post(path, headers=assistant, json={'ok': 'true'}).status_code == 400
    assert client.post(path, headers={'Authorization': 'Bearer assistant'}, json={'ok': True}).status_code == 400
    first = client.post(path, headers=assistant, json={'ok': True})
    assert first.status_code == 200
    assert first.json()['ok'] is True
    next_day = utcnow() + timedelta(days=1)
    monkeypatch.setattr('app.services.status.utcnow', lambda: next_day)
    assert client.post(path, headers=assistant, json={'ok': True}).json() == first.json()
    assert client.post(path, headers=assistant, json={'ok': False}).status_code == 409
    assert db.analysis_runs.count_documents({}) == 1
    check = checks(client.get('/api/status', headers=owner).json())['analysis']
    assert check['at'] == first.json()['finishedAt']
    assert check['level'] == 'ok'


def test_recent_successful_backup_is_ok(client, db):
    add_run(db, hours_ago=3)
    add_run(db, kind='check', hours_ago=3)
    body = status(client)
    assert body['alerts'] == []
    assert checks(body)['backup']['level'] == 'ok'
    assert checks(body)['backup']['atLabel'] == '完成于'
    assert checks(body)['backup-check']['level'] == 'ok'


def test_failed_backup_raises_error_alert(client, db):
    add_run(db, hours_ago=20)
    failed = add_run(db, ok=False, hours_ago=1, error='restic backup 失败：连接超时')
    body = status(client)
    backup = checks(body)['backup']
    assert backup['level'] == 'error'
    assert backup['summary'] == 'restic backup 失败：连接超时'
    [alert] = body['alerts']
    assert alert['id'] == failed
    assert alert['level'] == 'error'
    assert alert['title'] == '异地备份失败'
    assert alert['resolvedAt'] is None


def test_failure_fixed_by_later_success_stays_as_resolved_alert(client, db):
    failed = add_run(db, ok=False, hours_ago=5, error='mongodump documents 失败')
    add_run(db, hours_ago=1)
    body = status(client)
    assert checks(body)['backup']['level'] == 'ok'
    [alert] = body['alerts']
    assert alert['id'] == failed and alert['resolvedAt'] is not None


def test_old_failures_are_not_reported(client, db):
    add_run(db, ok=False, hours_ago=24 * 31, error='旧失败')
    add_run(db, hours_ago=1)
    assert status(client)['alerts'] == []


def test_stale_backup_raises_warning_with_stable_id(client, db):
    last_ok = add_run(db, hours_ago=40)
    body = status(client)
    assert checks(body)['backup']['level'] == 'warning'
    [alert] = body['alerts']
    assert alert['id'] == f'backup-stale:{last_ok}'
    assert alert['level'] == 'warning'
    assert status(client)['alerts'][0]['id'] == alert['id']


def test_backup_max_age_is_configurable(make_client, db):
    add_run(db, hours_ago=40)
    assert status(make_client(backup_max_age_hours=48))['alerts'] == []


def test_failed_check_raises_alert(client, db):
    add_run(db, hours_ago=1)
    failed = add_run(db, kind='check', ok=False, hours_ago=1, error='restic check 失败：pack 损坏')
    body = status(client)
    assert checks(body)['backup-check']['level'] == 'error'
    assert [a['id'] for a in body['alerts']] == [failed]
    assert body['alerts'][0]['title'] == '备份完整性检查失败'


def test_database_outage_is_reported_and_kept_after_recovery(client, state, monkeypatch):
    original = state.db.command

    def down(*args, **kwargs):
        raise ServerSelectionTimeoutError('down')

    monkeypatch.setattr(state.db, 'command', down)
    body = status(client)
    assert checks(body)['database']['level'] == 'error'
    assert checks(body)['backup']['level'] == 'unknown'
    [alert] = body['alerts']
    assert alert['id'].startswith('database:') and alert['resolvedAt'] is None
    assert status(client)['alerts'][0]['id'] == alert['id']

    monkeypatch.setattr(state.db, 'command', original)
    body = status(client)
    assert checks(body)['database']['level'] == 'ok'
    [recovered] = body['alerts']
    assert recovered['id'] == alert['id'] and recovered['resolvedAt'] is not None


def test_failed_request_between_polls_leaves_an_alert(client, state, monkeypatch):
    def down(*args, **kwargs):
        raise ServerSelectionTimeoutError('down')

    monkeypatch.setattr(state.documents, 'list', down)
    assert client.get('/api/documents').status_code == 503
    monkeypatch.undo()
    [alert] = status(client)['alerts']
    assert alert['title'] == '数据库连接失败'
    assert alert['resolvedAt'] is not None


def test_low_disk_is_warning(client, state, monkeypatch):
    monkeypatch.setattr(state.store, 'free_bytes', lambda: 100 * MB)
    body = status(client)
    assert checks(body)['storage']['level'] == 'warning'
    assert body['alerts'][0]['title'] == '磁盘空间不足'
    assert body['alerts'][0]['level'] == 'warning'


@pytest.mark.parametrize('writable, free', [(False, 10 * 1024 * MB), (True, 0)])
def test_unwritable_or_full_storage_is_error(client, state, monkeypatch, writable, free):
    monkeypatch.setattr(state.store, 'writable', lambda: writable)
    monkeypatch.setattr(state.store, 'free_bytes', lambda: free)
    body = status(client)
    assert checks(body)['storage']['level'] == 'error'
    assert body['alerts'][0]['title'] == '文件存储不可用'


def test_ack_hides_alert_on_every_device(make_client, db):
    phone, laptop = make_client(), make_client()
    failed = add_run(db, ok=False, hours_ago=1, error='连接超时')
    stale = add_run(db, hours_ago=40)
    assert {a['id'] for a in status(laptop)['alerts']} == {failed, f'backup-stale:{stale}'}

    response = phone.post('/api/status/acks', json={'ids': [failed, failed]})
    assert response.status_code == 200 and response.json() == {'acknowledged': 1}
    assert [a['id'] for a in status(laptop)['alerts']] == [f'backup-stale:{stale}']
    assert checks(status(laptop))['backup']['level'] == 'error'


def test_ack_is_idempotent_and_keeps_first_time(client, db):
    assert client.post('/api/status/acks', json={'ids': ['bkp_x']}).status_code == 200
    first = db.alert_acks.find_one({'_id': 'bkp_x'})['ackedAt']
    assert client.post('/api/status/acks', json={'ids': ['bkp_x']}).status_code == 200
    assert db.alert_acks.find_one({'_id': 'bkp_x'})['ackedAt'] == first
    assert db.alert_acks.count_documents({}) == 1


@pytest.mark.parametrize('payload', [{}, {'ids': []}, {'ids': 'bkp_x'}, {'ids': [1]}, {'ids': ['']},
                                     {'ids': ['x' * 201]}, {'ids': ['a'] * 101}])
def test_ack_rejects_invalid_ids(client, payload):
    response = client.post('/api/status/acks', json=payload)
    assert response.status_code == 400
    assert response.json()['error']


def test_incidents_survive_restart_and_can_be_acked(make_client, db, monkeypatch):
    first = make_client()
    monkeypatch.setattr(first.app.state.documents, 'list', lambda *a: (_ for _ in ()).throw(
        ServerSelectionTimeoutError('down')))
    assert first.get('/api/documents').status_code == 503
    [alert] = status(first)['alerts']

    restarted = make_client()
    [again] = status(restarted)['alerts']
    assert again['id'] == alert['id'] and again['resolvedAt'] is not None
    assert restarted.post('/api/status/acks', json={'ids': [alert['id']]}).status_code == 200
    assert status(first)['alerts'] == []


def test_incident_left_open_by_previous_process_is_closed(client, db):
    db.status_incidents.insert_one({'_id': 'database:old', 'key': 'database', 'level': 'error', 'title': '数据库连接失败',
                                    'detail': '', 'at': utcnow() - timedelta(hours=1), 'resolvedAt': None})
    [alert] = status(client)['alerts']
    assert alert['id'] == 'database:old' and alert['resolvedAt'] is not None


def test_status_requires_token(make_client):
    secured = make_client(api_token_hashes=_token_hashes('secret'))
    assert secured.get('/api/status').status_code == 401
    assert secured.get('/api/status', headers={'Authorization': 'Bearer secret'}).status_code == 200
