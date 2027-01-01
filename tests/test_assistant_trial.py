"""Trial startup must never use the installed application's data paths or login credentials."""
from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app.config import _token_hashes
from app.main import create_app
from scripts.assistant_trial import lan_interface, trial_app, trial_database, trial_settings
from scripts.check_assistant import assistant_config


def test_trial_uses_only_cloud_allowlist_and_reuses_private_testing_identity(tmp_path, monkeypatch):
    private = tmp_path / 'private'
    private.mkdir()
    env = private / 'memory.env'
    env.write_text('AAE_Project_ID=sample\nAAE_Client_ID=trial\nAAE_Client_Secret="fixture"\n'
                   'OPENAI_API_KEY=mock\nMONGO_URI=mongodb://ignored.invalid\nMEMORY_USER_ID=owner\n'
                   'API_TOKENS=original\nHOT_ROOT=/forbidden\nGOOGLE_CALENDAR_CREDENTIALS=/forbidden\n'
                   'OSS_UPLOAD_MODE=enabled\nAAE_MONGODB_URI=mongodb://ignored.invalid\n')
    monkeypatch.setenv('MONGO_URI', 'mongodb://unreachable.invalid')
    assert assistant_config(env, False) == {
        'aae_client_id': 'trial', 'aae_client_secret': 'fixture', 'aae_project_id': 'sample'}
    settings, password = trial_settings(private, tmp_path)
    assert settings.recommendations_configured
    assert not (settings.mongo_uri or settings.oss or settings.google_calendar_credentials)
    assert settings.hot_root.parent.parent == tmp_path
    assert settings.memory_user_id.startswith('memory-trial-')
    assert settings.api_token_hashes != _token_hashes('original')
    assert not password.stat().st_mode & 0o077
    assert not (password.parent / 'token').stat().st_mode & 0o077
    assert trial_settings(private, tmp_path) == (settings, password)
    (password.parent / 'directory').write_text('../forbidden')
    with pytest.raises(SystemExit, match='试用目录已失效'):
        trial_settings(private, tmp_path)


@pytest.mark.parametrize('value', ['0.0.0.0', '192.168.42.10/8', '192.168.42.0/24', '192.168.42.255/24',
                                   '192.168.42.10', '10.1.0.10/24', '::1', 'localhost'])
def test_lan_requires_an_explicit_192_168_host_and_subnet(value):
    with pytest.raises(argparse.ArgumentTypeError):
        lan_interface(value)


def test_lan_trial_allows_only_local_devices_and_same_origin(settings, db):
    config = replace(settings, api_token_hashes=_token_hashes('test-owner'))
    lan = lan_interface('192.168.42.10/24')
    app = trial_app(config, db, lan, 18351, no_token=True)
    url = 'http://192.168.42.10:18351'
    with TestClient(app, base_url=url, client=('192.168.42.132', 32100)) as c:
        assert c.get('/api/copilot').is_success
        assert c.post('/api/ingest', headers={'Origin': url}, json={'content': '测试条目'}).status_code == 201
        assert c.get('/api/documents').is_success
        assert c.get('/api/assistant/profile').status_code == 401
        for headers in ({'Host': 'other.invalid:18351'}, {'Origin': 'https://other.invalid'},
                        {'Origin': 'null'}, {'Sec-Fetch-Site': 'same-site'}, {'Sec-Fetch-Site': 'cross-site'}):
            assert c.post('/api/ingest', json={'content': '不接收'}, headers=headers).status_code == 403
        assert db.documents.count_documents({}) == 1
    with TestClient(app, base_url='http://127.0.0.1:18351', client=('127.0.0.1', 50320)) as c:
        assert c.get('/api/copilot').is_success
    with TestClient(app, base_url=url, client=('192.168.43.1', 50320)) as c:
        assert c.get('/api/copilot', headers={'X-Forwarded-For': '192.168.42.1'}).status_code == 403
    for secured in (trial_app(config, db, lan, 18351), trial_app(config, db, None, 18351), create_app(config, db)):
        with TestClient(secured, base_url=url, client=('192.168.42.132', 32100)) as c:
            assert c.get('/api/copilot').status_code == 401
    with pytest.raises(ValueError, match='免令牌'):
        trial_app(config, db, None, 18351, no_token=True)


def test_resume_only_the_existing_isolated_database(tmp_path, settings, monkeypatch):
    config = replace(settings, memory_user_id='memory-trial-fixture', hot_root=tmp_path / 'files')
    password = tmp_path / 'password'
    password.write_text('0' * 64)
    monkeypatch.setattr(Path, 'is_socket', lambda self: True)
    get = Mock(side_effect=['trial-id', 'mongo:8.0 bind /unexpected'])
    stop = Mock()
    mongo = Mock()
    monkeypatch.setattr('scripts.assistant_trial.subprocess.check_output', get)
    monkeypatch.setattr('scripts.assistant_trial.subprocess.run', stop)
    monkeypatch.setattr('scripts.assistant_trial.MongoClient', mongo)
    with pytest.raises(SystemExit, match='同名容器'):
        with trial_database(config, password):
            pytest.fail('不能复用其他数据目录')
    source = f'mongo:8.0 bind {tmp_path}/mongo'
    get.side_effect = ['trial-id', source, '0.0.0.0:12345']
    with pytest.raises(SystemExit, match='端口异常'):
        with trial_database(config, password):
            pytest.fail('试用 MongoDB 应只映射到回环地址')
    mongo.assert_not_called()
    get.side_effect = ['trial-id', source, '127.0.0.1:12345']
    client = Mock()
    mongo.return_value.__enter__ = Mock(return_value=client)
    mongo.return_value.__exit__ = Mock(return_value=False)
    with trial_database(config, password) as db:
        assert db is client.memory_trial
    assert mongo.call_args.args[0] == 'mongodb://127.0.0.1:12345'
    stop.assert_not_called()
