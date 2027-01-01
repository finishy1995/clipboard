"""Trial startup must never use the installed application's data paths or login credentials."""
from __future__ import annotations

import pytest

from app.config import _token_hashes
from scripts.assistant_trial import trial_settings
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
