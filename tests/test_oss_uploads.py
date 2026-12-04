from __future__ import annotations

import os
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import _token_hashes
from app.core import ApiError, utcnow
from app.main import create_app
from app.oss import SIGNATURE_TTL, ObjectInfo, OssConfig, OssStore
from conftest import upload

OWNER = {'Authorization': 'Bearer test-owner'}
ASSISTANT = {'Authorization': 'Bearer test-assistant'}
CONFIG = OssConfig('isolated-bucket', 'cn-hangzhou', 'https://oss.example.test',
                   'example-key', 'example-secret', cname=True)


class FakeOss:
    def __init__(self):
        self.objects = {}
        self.head_calls = []

    def sign_upload(self, key, size, expires):
        return {'url': f'{CONFIG.origin}/{key}?signature=discard-me', 'method': 'PUT',
                'headers': {'Content-Length': str(size), 'x-oss-forbid-overwrite': 'true'}}

    def head(self, key):
        self.head_calls.append(key)
        return self.objects.get(key)

    def sign_download(self, key, name):
        return f'{CONFIG.origin}/{key}?signature=download'


@pytest.fixture
def oss_client(settings, db):
    fake = FakeOss()
    configured = replace(settings, oss_upload_mode='enabled', oss=CONFIG,
                         api_token_hashes=_token_hashes('test-owner'),
                         assistant_token_hashes=_token_hashes('test-assistant'))
    with TestClient(create_app(configured, db, fake), headers=OWNER) as client:
        yield client, fake


def create_pdf(client, size=3):
    response = client.post('/api/uploads', json={'filename': '会议.pdf', 'size': size, 'mimeType': 'application/pdf'})
    assert response.status_code == 201, response.text
    return response.json()


def test_oss_and_local_files_share_ingest_and_download(oss_client, db, settings):
    client, oss = oss_client
    created = create_pdf(client)
    upload_url = f"/api/uploads/{created['uploadId']}"
    download_url = f"/api/files/{created['fileId']}/content"
    object_key = f"attachments/{created['fileId']}"
    assert created['storageTier'] == 'oss' and 'chunkSize' not in created
    assert db.files.find_one({'_id': created['fileId']})['objectKey'] == object_key
    assert client.patch(upload_url, headers={'Upload-Offset': '0'}, content=b'pdf').status_code == 415
    assert client.get(download_url).status_code == 404
    assert client.post(upload_url + '/complete').json()['code'] == 'oss_object_missing'
    oss.objects[object_key] = ObjectInfo(2, 'etag')
    assert client.post(upload_url + '/complete').status_code == 409
    oss.objects[object_key] = ObjectInfo(3, 'etag')
    done = client.post(upload_url + '/complete')
    assert done.json()['file']['id'] == created['fileId']
    assert client.post(upload_url + '/complete').json() == done.json()
    assert client.get(upload_url).json()['received'] == 3
    assert oss.head_calls == [object_key] * 3
    assert not list(settings.hot_root.rglob('*.part'))
    row = db.files.find_one({'_id': created['fileId']})
    assert row['objectETag'] == 'etag' and 'hotPath' not in row and row['sha256'] is None
    assert 'discard-me' not in str(row) + str(db.upload_sessions.find_one({'_id': created['uploadId']}))

    image = upload(client, b'photo', 'SNAP.HEIC', '')
    assert image['mimeType'] == 'image/heic'
    payload = {'content': '会议', 'fileIds': [image['id'], created['fileId']]}
    headers = {'Idempotency-Key': 'mixed-attachments'}
    saved = client.post('/api/ingest', json=payload, headers=headers)
    assert saved.status_code == 201
    assert client.post('/api/ingest', json=payload, headers=headers).status_code == 200
    assert client.post('/api/ingest', json=payload | {'content': '不同'}, headers=headers).status_code == 409
    assert client.head(f"/api/uploads/{created['uploadId']}").headers['Upload-Storage-Tier'] == 'oss'
    assert client.get(f"/api/files/{image['id']}/content").content == b'photo'
    assert client.get(download_url, headers={'Authorization': ''}, follow_redirects=False).status_code == 401
    response = client.get(download_url, headers=ASSISTANT, follow_redirects=False)
    assert response.status_code == 302 and response.headers['location'].startswith(CONFIG.origin)
    assert response.headers['cache-control'] == 'private, no-store'
    assert 'oss.example.test' in client.get('/').headers['content-security-policy']


def test_new_oss_uploads_require_owner_and_legacy_requests_cannot_bypass(oss_client, db):
    client, _ = oss_client
    payload = {'filename': 'notes.txt', 'size': 3, 'mimeType': 'text/plain'}
    assert client.post('/api/uploads', json=payload, headers={'Authorization': ''}).status_code == 401
    assert client.post('/api/uploads', json=payload, headers=ASSISTANT).status_code == 403
    declined = client.post('/api/ingest', files=[
        ('files', ('photo.png', b'png', 'image/png')), ('files', ('a.zip', b'zip', 'application/zip'))])
    assert declined.status_code == 415
    assert db.files.count_documents({}) == 0
    assert client.post('/api/ingest', files={'files': ('photo.png', b'png', 'image/png')}).status_code == 201


def test_empty_analysis_marks_oss_only_record_as_analyzed(oss_client):
    client, oss = oss_client
    created = create_pdf(client)
    oss.objects[f"attachments/{created['fileId']}"] = ObjectInfo(3, 'etag')
    assert client.post(f"/api/uploads/{created['uploadId']}/complete").status_code == 200
    saved = client.post('/api/ingest', json={'fileIds': [created['fileId']]}).json()['document']
    feed = '/api/documents?section=all'
    assert client.get(feed, headers=ASSISTANT).json()['documents'][0]['analyzed'] is False

    path = f"/api/documents/{saved['id']}/analysis"
    fields = {'versionId': saved['versionId'], 'tags': [], 'aliases': [], 'description': '', 'images': []}
    assert client.put(path, headers=ASSISTANT, json=fields).status_code == 200
    result = client.get(path, headers=ASSISTANT).json()['analysis']
    assert {key: result[key] for key in fields} == fields
    assert client.get(feed, headers=ASSISTANT).json()['documents'][0]['analyzed'] is True


def test_renew_cancel_and_expire_leave_oss_objects_intact(oss_client, db):
    client, oss = oss_client
    created = create_pdf(client, 0)
    key = f"attachments/{created['fileId']}"
    url = f"/api/uploads/{created['uploadId']}"
    renewed = client.post(url + '/renew')
    assert renewed.json()['fileId'] == created['fileId']
    assert renewed.headers['cache-control'] == 'no-store'
    oss.objects[key] = ObjectInfo(0, 'empty')
    assert client.delete(url).json()['cancelled']
    assert client.post(url + '/complete').status_code == 404
    assert key in oss.objects

    created = create_pdf(client)
    key = f"attachments/{created['fileId']}"
    oss.objects[key] = ObjectInfo(3, 'etag')
    db.upload_sessions.update_one({'_id': created['uploadId']},
                                  {'$set': {'expiresAt': utcnow() - timedelta(seconds=1)}})
    assert client.post(f"/api/uploads/{created['uploadId']}/renew").status_code == 404
    client.app.state.uploads.expire()
    assert db.files.find_one({'_id': created['fileId']}) is None and key in oss.objects


def test_transition_preserves_old_files_and_pause_keeps_downloads(client, db, settings):
    old = upload(client, b'old', 'legacy.txt', 'text/plain')
    assert client.post('/api/ingest', json={'fileIds': [old['id']]}).status_code == 201
    pending = client.post('/api/uploads', json={'filename': 'pending.txt', 'size': 0}).json()
    configured = replace(settings, oss_upload_mode='enabled', oss=CONFIG, api_token_hashes=_token_hashes('test-owner'))
    oss = FakeOss()
    with TestClient(create_app(configured, db, oss), headers=OWNER) as current:
        assert current.get(f"/api/uploads/{pending['uploadId']}").json()['code'] == 'upload_route_changed'
        created = create_pdf(current)
        oss.objects[f"attachments/{created['fileId']}"] = ObjectInfo(3, 'etag')
        assert current.post(f"/api/uploads/{created['uploadId']}/complete").status_code == 200
        assert current.post('/api/ingest', json={'fileIds': [created['fileId']]}).status_code == 201

    with TestClient(create_app(replace(configured, oss_upload_mode='paused'), db, oss), headers=OWNER) as paused:
        assert paused.post('/api/uploads', json={'filename': 'new.txt', 'size': 0}).status_code == 503
        assert upload(paused, b'image', 'photo.png')['mimeType'] == 'image/png'
        assert paused.get(f"/api/files/{old['id']}/content").content == b'old'
        assert paused.get(f"/api/files/{created['fileId']}/content", follow_redirects=False).status_code == 302


def test_sdk_signs_length_and_no_overwrite(monkeypatch):
    store = OssStore(CONFIG)
    key = 'attachments/file_test'
    signer = store.oss.signer.SignerV4
    original = signer.sign

    def sign(self, context):
        original(self, context)
        captured.append(context.string_to_sign)

    captured = []
    monkeypatch.setattr(signer, 'sign', sign)
    for size in (0, 100 * 1024 * 1024):
        signed = store.sign_upload(key, size, SIGNATURE_TTL)
        url = urlsplit(signed['url'])
        query = parse_qs(url.query)
        assert url.netloc == 'oss.example.test' and url.path == f'/{key}'
        assert query['x-oss-signature-version'] == ['OSS4-HMAC-SHA256']
        assert query['x-oss-additional-headers'] == ['content-length;host']
        assert query['x-oss-expires'] == ['300']
        assert signed['headers']['Content-Length'] == str(size)
        assert signed['headers']['x-oss-forbid-overwrite'] == 'true'
    assert captured[0] != captured[1]


def test_sdk_signs_download_with_supported_response_headers():
    store = OssStore(CONFIG)
    key = 'attachments/file_test'
    download = parse_qs(urlsplit(store.sign_download(key, '中文.pdf')).query)
    assert 'response-content-type' not in download
    assert download['response-content-disposition'] == ["attachment; filename*=UTF-8''%E4%B8%AD%E6%96%87.pdf"]
    assert download['response-cache-control'] == ['private, no-store']


def test_sdk_head_handles_404_and_sanitizes_errors(monkeypatch):
    store = OssStore(CONFIG)

    def unavailable(request):
        err = store.oss.exceptions.ServiceError(status_code=status, code='Error', request_id='', message='',
                                                ec='', timestamp='', request_target='credential-must-not-leak')
        raise store.oss.exceptions.OperationError(name='HeadObject', error=err)

    status = 404
    monkeypatch.setattr(store.client, 'head_object', unavailable)
    assert store.head('attachments/missing') is None
    status = 403
    with pytest.raises(ApiError, match='OSS 文件存储暂时不可用') as caught:
        store.head('attachments/missing')
    assert caught.value.status == 503 and 'credential-must-not-leak' not in str(caught.value)
    monkeypatch.setattr(store.client, 'head_object', lambda _: SimpleNamespace(content_length=0, etag='"empty"'))
    assert store.head('attachments/empty') == ObjectInfo(0, 'empty')


@pytest.mark.integration
@pytest.mark.parametrize('size', [0, 100 * 1024 * 1024])
def test_live_oss_put_is_size_bound_and_create_only(settings, db, size):
    config = OssConfig.from_env('TEST_OSS')
    if config is None or os.environ.get('TEST_OSS_ISOLATED') != '1':
        pytest.skip('需要 TEST_OSS_* 和 TEST_OSS_ISOLATED=1，且只能使用可清理的隔离桶')
    configured = replace(settings, oss_upload_mode='enabled', oss=config, api_token_hashes=_token_hashes('test-owner'))
    with TestClient(create_app(configured, db), headers=OWNER) as client, httpx.Client(timeout=180) as transport:
        created = create_pdf(client, size)
        path = f"/api/uploads/{created['uploadId']}/complete"
        signed = created['upload']
        headers = signed['headers']
        assert transport.put(signed['url'], headers=headers | {'Content-Length': '1'}, content=b'x').status_code == 403
        assert client.post(path).json()['code'] == 'oss_object_missing'
        data = bytes(size)
        assert transport.put(signed['url'], headers=headers, content=data).status_code == 200
        assert transport.put(signed['url'], headers=headers, content=data).status_code == 409
        assert client.post(path).status_code == 200
