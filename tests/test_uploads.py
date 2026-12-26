import hashlib
import os
from datetime import timedelta

from app.config import Settings
from app.core import utcnow
from conftest import MB, upload


def create(client, size, name='a.bin'):
    response = client.post('/api/uploads', json={'filename': name, 'size': size, 'mimeType': 'text/plain'})
    assert response.status_code == 201, response.text
    return response.json()


def test_full_upload_commits_file(client, state):
    data = os.urandom(200 * 1024)
    file = upload(client, data, name='../../报告.pdf', mime='application/pdf; charset=x')
    assert file['name'] == '报告.pdf'
    assert file['mimeType'] == 'application/pdf'
    assert file['sha256'] == hashlib.sha256(data).hexdigest()
    row = state.db.files.find_one({'_id': file['id']})
    assert row['state'] == 'committed' and row['docId'] is None
    assert state.store.final_path(file['id']).read_bytes() == data


def test_size_limit_is_100mb(client):
    assert client.post('/api/uploads', json={'filename': 'x', 'size': 100 * MB}).status_code == 201
    response = client.post('/api/uploads', json={'filename': 'x', 'size': 100 * MB + 1})
    assert response.status_code == 413
    assert '100 MB' in response.json()['error']


def test_invalid_size_rejected(client):
    assert client.post('/api/uploads', json={'filename': 'x', 'size': -1}).status_code == 400
    assert client.post('/api/uploads', json={'filename': 'x', 'size': '5'}).status_code == 400


def test_offset_mismatch_returns_409_with_received(client):
    info = create(client, 10)
    url = f"/api/uploads/{info['uploadId']}"
    assert client.patch(url, content=b'abc', headers={'Upload-Offset': '0'}).status_code == 200
    response = client.patch(url, content=b'def', headers={'Upload-Offset': '1'})
    assert response.status_code == 409
    assert response.json()['received'] == 3
    head = client.head(url)
    assert head.headers['Upload-Offset'] == '3' and head.headers['Upload-Length'] == '10'


def test_chunk_beyond_declared_size_is_413(client):
    info = create(client, 2)
    response = client.patch(f"/api/uploads/{info['uploadId']}", content=b'abc', headers={'Upload-Offset': '0'})
    assert response.status_code == 413


def test_chunk_too_big_is_413(client, state):
    info = create(client, 10 * MB)
    chunk = b'0' * (state.settings.chunk_bytes + 1)
    response = client.patch(f"/api/uploads/{info['uploadId']}", content=chunk, headers={'Upload-Offset': '0'})
    assert response.status_code == 413


def test_default_chunk_is_1mb(make_client):
    client = make_client(chunk_bytes=Settings().chunk_bytes)
    info = create(client, 3 * MB)
    assert info['chunkSize'] == MB
    url = f"/api/uploads/{info['uploadId']}"
    assert client.patch(url, content=b'0' * (MB + 1), headers={'Upload-Offset': '0'}).status_code == 413
    assert client.patch(url, content=b'0' * MB, headers={'Upload-Offset': '0'}).status_code == 200


def test_missing_offset_is_400(client):
    info = create(client, 3)
    assert client.patch(f"/api/uploads/{info['uploadId']}", content=b'abc').status_code == 400


def test_complete_requires_all_bytes(client):
    info = create(client, 5)
    client.patch(f"/api/uploads/{info['uploadId']}", content=b'ab', headers={'Upload-Offset': '0'})
    assert client.post(f"/api/uploads/{info['uploadId']}/complete").status_code == 409


def test_complete_is_idempotent(client):
    info = create(client, 3)
    client.patch(f"/api/uploads/{info['uploadId']}", content=b'abc', headers={'Upload-Offset': '0'})
    first = client.post(f"/api/uploads/{info['uploadId']}/complete")
    second = client.post(f"/api/uploads/{info['uploadId']}/complete")
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


def test_complete_recovers_after_rename_without_metadata(client, state):
    info = create(client, 3)
    client.patch(f"/api/uploads/{info['uploadId']}", content=b'abc', headers={'Upload-Offset': '0'})
    state.store.commit(info['fileId'])  # crash happened right after the rename
    response = client.post(f"/api/uploads/{info['uploadId']}/complete")
    assert response.status_code == 200
    assert response.json()['file']['sha256'] == hashlib.sha256(b'abc').hexdigest()


def test_empty_file_upload(client):
    info = create(client, 0)
    response = client.post(f"/api/uploads/{info['uploadId']}/complete")
    assert response.status_code == 200
    assert response.json()['file']['size'] == 0


def test_cancel_removes_tmp(client, state):
    info = create(client, 3)
    assert client.delete(f"/api/uploads/{info['uploadId']}").json() == {'cancelled': True}
    assert not state.store.tmp_path(info['fileId']).exists()
    assert state.db.files.find_one({'_id': info['fileId']}) is None
    assert client.head(f"/api/uploads/{info['uploadId']}").status_code == 404
    assert client.delete(f"/api/uploads/{info['uploadId']}").json() == {'cancelled': False}


def test_expire_drops_stale_sessions_and_unattached_files(client, state):
    stale = create(client, 3)
    attached = upload(client, b'keep')
    orphan = upload(client, b'orphan')
    past = utcnow() - timedelta(days=3)
    state.db.upload_sessions.update_one({'_id': stale['uploadId']}, {'$set': {'expiresAt': past}})
    state.db.files.update_many({'_id': {'$in': [attached['id'], orphan['id']]}}, {'$set': {'createdAt': past}})
    state.db.files.update_one({'_id': attached['id']}, {'$set': {'docId': 'doc_x'}})

    assert state.uploads.expire() == 2
    assert not state.store.tmp_path(stale['fileId']).exists()
    assert state.db.upload_sessions.find_one({'_id': stale['uploadId']})['status'] == 'expired'
    assert state.db.files.find_one({'_id': orphan['id']}) is None
    assert not state.store.final_path(orphan['id']).exists()
    assert state.store.final_path(attached['id']).is_file()


def test_upload_burst_shares_cleanup_but_expired_sessions_fail_immediately(client, state, monkeypatch):
    now = state.uploads._next_expiry_scan
    monkeypatch.setattr('app.services.uploads.monotonic', lambda: now)
    stale = create(client, 3)
    state.db.upload_sessions.update_one({'_id': stale['uploadId']},
                                        {'$set': {'expiresAt': utcnow() - timedelta(seconds=1)}})
    create(client, 2)
    assert client.get(f"/api/uploads/{stale['uploadId']}").status_code == 404
    assert state.store.tmp_path(stale['fileId']).exists()
    now += 61
    create(client, 1)
    assert not state.store.tmp_path(stale['fileId']).exists()


def test_unknown_upload_is_404(client):
    assert client.post('/api/uploads/up_missing/complete').status_code == 404
