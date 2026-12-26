import errno
import hashlib

import pytest
from pymongo.errors import ServerSelectionTimeoutError

from conftest import upload


def ingest(client, headers=None, **body):
    return client.post('/api/ingest', json=body, headers=headers or {})


def test_text_only(client, state):
    response = ingest(client, content='  一句话  ')
    assert response.status_code == 201
    doc = response.json()['document']
    assert doc['content'] == '  一句话  ' and doc['files'] == []
    assert doc['id'].startswith('doc_') and doc['capturedAt'].endswith('Z')
    stored = state.db.documents.find_one({'_id': doc['id']})
    assert stored['source'] == {'kind': 'api', 'channel': 'api', 'clientRequestId': None}
    assert stored['derived']['understandingStatus'] == 'disabled'


def test_new_text_needs_only_insert_and_receipt_does_not_echo_content(client, state, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError('首次纯文字写入不应预读幂等键或访问文件')

    headers = {'Idempotency-Key': 'web-test-receipt'}
    body = {'content': '正文' * 10000}
    with monkeypatch.context() as patch:
        patch.setattr(state.ingest, 'existing', unexpected)
        patch.setattr(state.db.files, 'find', unexpected)
        patch.setattr(state.db.files, 'update_many', unexpected)
        patch.setattr(state.documents, 'public', unexpected)
        created = client.post('/api/ingest?receipt=true', json=body, headers=headers)
    assert created.status_code == 201
    doc_id = created.json()['document']['id']
    assert created.json() == {'document': {'id': doc_id, 'versionId': doc_id}}
    assert client.get(f'/api/documents/{doc_id}').json()['document']['content'] == body['content']
    replay = client.post('/api/ingest?receipt=true', json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == created.json()
    assert ingest(client, headers, content='另一条').status_code == 409
    assert state.db.documents.count_documents({}) == 1


def test_text_insert_response_lost_replays_original_and_rejects_edit_key(client, state, monkeypatch):
    original = state.ingest.documents.insert_one

    def lost_response(doc):
        original(doc)
        raise ServerSelectionTimeoutError('response lost')

    headers = {'Idempotency-Key': 'web-lost-response'}
    with monkeypatch.context() as patch:
        patch.setattr(state.ingest.documents, 'insert_one', lost_response)
        assert ingest(client, headers, content='原文').status_code == 503
    replay = ingest(client, headers, content='原文')
    assert replay.status_code == 200 and state.db.documents.count_documents({}) == 1
    root = replay.json()['document']['id']
    edit_key = {'Idempotency-Key': 'edit-cross-operation'}
    edit = client.post(f'/api/documents/{root}/versions', headers=edit_key,
                       json={'baseVersionId': root, 'content': '新版本'})
    assert edit.status_code == 201
    assert ingest(client, edit_key, content='新版本').status_code == 409
    assert ingest(client, headers, content='原文').status_code == 200
    assert state.db.documents.count_documents({'status': 'active'}) == 1


def test_files_only(client, state):
    file = upload(client, b'pdf-bytes', name='a.pdf', mime='application/pdf')
    doc = ingest(client, fileIds=[file['id']]).json()['document']
    assert doc['content'] == '' and [f['id'] for f in doc['files']] == [file['id']]
    assert state.db.files.find_one({'_id': file['id']})['docId'] == doc['id']


def test_text_and_multiple_files_keep_order(client):
    ids = [upload(client, f'file{i}'.encode(), name=f'{i}.txt')['id'] for i in range(3)]
    ids.reverse()
    doc = ingest(client, content='说明', fileIds=ids).json()['document']
    assert [f['id'] for f in doc['files']] == ids
    assert [f['name'] for f in doc['files']] == ['2.txt', '1.txt', '0.txt']


@pytest.mark.parametrize('body', [{}, {'content': '   \n'}, {'content': '', 'fileIds': []}])
def test_empty_is_400(client, body):
    response = client.post('/api/ingest', json=body)
    assert response.status_code == 400
    assert response.json()['error'] == '文字和文件不能同时为空'


@pytest.mark.parametrize('body, status', [
    ({'content': 5}, 400),
    ({'fileIds': 'file_x'}, 400),
    ({'fileIds': ['file_x', 'file_x']}, 400),
    ({'fileIds': ['file_missing']}, 409),
    ({'content': 'x' * (200 * 1024 + 1)}, 413),
    ({'content': 'x', 'capturedAt': 'yesterday'}, 400),
])
def test_invalid_payloads(client, body, status):
    assert client.post('/api/ingest', json=body).status_code == status


def test_too_many_files(make_client):
    client = make_client(max_files_per_entry=2)
    ids = [upload(client, b'x')['id'] for _ in range(3)]
    assert ingest(client, fileIds=ids).status_code == 413


def test_invalid_json_is_400(client):
    response = client.post('/api/ingest', content=b'{oops', headers={'Content-Type': 'application/json'})
    assert response.status_code == 400


def test_uncommitted_file_rejected(client):
    info = client.post('/api/uploads', json={'filename': 'a', 'size': 3}).json()
    assert ingest(client, fileIds=[info['fileId']]).status_code == 409


def test_file_cannot_join_two_documents(client):
    file = upload(client, b'x')
    assert ingest(client, fileIds=[file['id']]).status_code == 201
    response = ingest(client, fileIds=[file['id']])
    assert response.status_code == 409


def test_captured_at_is_kept(client):
    doc = ingest(client, content='x', capturedAt='2026-01-02T03:04:05+08:00').json()['document']
    assert doc['capturedAt'] == '2026-01-01T19:04:05.000Z'


def test_same_idempotency_key_creates_one_document(client, state):
    file = upload(client, b'x')
    headers = {'Idempotency-Key': 'web-0123456789abcdef'}
    first = ingest(client, headers, content='a', fileIds=[file['id']])
    second = ingest(client, headers, content='a', fileIds=[file['id']])
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json() == second.json()
    assert state.db.documents.count_documents({}) == 1
    conflict = ingest(client, headers, content='b')
    assert conflict.status_code == 409


def test_invalid_idempotency_key(client):
    assert ingest(client, {'Idempotency-Key': 'short'}, content='a').status_code == 400


def test_mongo_failure_is_not_a_fake_success(client, state, monkeypatch):
    def fail(*_, **__):
        raise ServerSelectionTimeoutError('down')
    monkeypatch.setattr(state.ingest.documents, 'insert_one', fail)
    response = ingest(client, {'Idempotency-Key': 'retry-key-0001'}, content='a')
    assert response.status_code == 503
    assert state.db.documents.count_documents({}) == 0


def test_retry_after_mongo_failure_reclaims_files(client, state, monkeypatch):
    file = upload(client, b'x')
    original = state.ingest.documents.insert_one
    calls = []

    def flaky(doc):
        calls.append(doc)
        if len(calls) == 1:
            raise ServerSelectionTimeoutError('down')
        return original(doc)
    monkeypatch.setattr(state.ingest.documents, 'insert_one', flaky)
    headers = {'Idempotency-Key': 'retry-key-0002'}
    assert ingest(client, headers, fileIds=[file['id']]).status_code == 503
    # The file stays claimed, so expiry can never delete it while the client retries.
    assert state.db.files.find_one({'_id': file['id']})['docId'] is not None
    assert ingest(client, headers, fileIds=[file['id']]).status_code == 201


def test_disk_full_returns_507(client, state, monkeypatch):
    def full(*_, **__):
        raise OSError(errno.ENOSPC, 'No space left on device')
    monkeypatch.setattr(state.store, 'write_stream', full)
    response = client.post('/api/ingest', data={'content': 'x'}, files={'files': ('a.bin', b'123')})
    assert response.status_code == 507
    assert state.db.documents.count_documents({}) == 0


def test_other_disk_errors_return_503(client, state, monkeypatch):
    def broken(*_, **__):
        raise OSError(errno.EIO, 'I/O error')
    monkeypatch.setattr(state.store, 'create_tmp', broken)
    assert client.post('/api/uploads', json={'filename': 'a', 'size': 1}).status_code == 503


def test_multipart_text_and_files(client, state):
    response = client.post('/api/ingest', data={'content': '会议纪要'}, files=[
        ('files', ('a.txt', b'aaa', 'text/plain')),
        ('files', ('b.png', b'\x89PNG....', 'image/png')),
    ])
    assert response.status_code == 201, response.text
    doc = response.json()['document']
    assert doc['content'] == '会议纪要'
    assert [(f['name'], f['mimeType'], f['size']) for f in doc['files']] == [
        ('a.txt', 'text/plain', 3), ('b.png', 'image/png', 8)]
    assert doc['files'][0]['sha256'] == hashlib.sha256(b'aaa').hexdigest()
    assert state.db.documents.find_one({'_id': doc['id']})['source']['kind'] == 'api'


def test_multipart_file_over_limit(make_client):
    client = make_client(max_file_bytes=10)
    response = client.post('/api/ingest', files={'files': ('a.bin', b'x' * 11)})
    assert response.status_code == 413
    assert client.app.state.db.files.count_documents({}) == 0


def test_multipart_idempotent(client, state):
    headers = {'Idempotency-Key': 'cli-key-000001'}
    first = client.post('/api/ingest', data={'content': 'x'}, files={'files': ('a', b'1')}, headers=headers)
    second = client.post('/api/ingest', data={'content': 'x'}, files={'files': ('a', b'1')}, headers=headers)
    assert (first.status_code, second.status_code) == (201, 200)
    assert state.db.files.count_documents({}) == 1


def test_multipart_replay_checks_order_and_accepts_identical_attachments(client, state):
    headers = {'Idempotency-Key': 'multipart-order-check'}
    one = ('files', ('one.png', b'a', 'image/png'))
    two = ('files', ('two.png', b'b', 'image/png'))
    first = client.post('/api/ingest', files=[one, two, one], headers=headers)
    replay = client.post('/api/ingest', files=[one, two, one], headers=headers)
    assert first.status_code == 201 and replay.status_code == 200 and first.json() == replay.json()
    assert client.post('/api/ingest', files=[one, one, two], headers=headers).status_code == 409
    assert state.db.files.count_documents({}) == 3


def test_multipart_reuses_claim_after_failure_and_checks_retried_image(client, state, monkeypatch):
    headers = {'Idempotency-Key': 'web-photo-retry', 'X-Memory-Client': 'web'}

    def send(content='一张图', data=b'picture', name='photo.png'):
        return client.post('/api/ingest?receipt=true', data={'content': content},
                           files={'files': (name, data, 'image/png')}, headers=headers)

    def fail(doc):
        raise ServerSelectionTimeoutError('not committed')

    with monkeypatch.context() as patch:
        patch.setattr(state.ingest.documents, 'insert_one', fail)
        assert send().status_code == 503
    file_id = state.db.files.find_one()['_id']
    saved = send()
    assert saved.status_code == 201
    replay = send()
    assert replay.status_code == 200 and replay.json() == saved.json()
    assert send(content='改了说明').status_code == 409
    assert send(data=b'changed').status_code == 409
    assert send(name='other.png').status_code == 409
    assert state.db.files.count_documents({}) == state.db.documents.count_documents({}) == 1
    doc = client.get('/api/documents/' + saved.json()['document']['id']).json()['document']
    assert doc['source'] == {'kind': 'manual', 'channel': 'web'}
    assert doc['files'][0]['id'] == file_id and doc['content'] == '一张图'
    assert client.get(f'/api/files/{file_id}/content').content == b'picture'


def test_web_client_marks_source(client, state):
    response = client.post('/api/ingest', json={'content': 'x'}, headers={'X-Memory-Client': 'web'})
    stored = state.db.documents.find_one({'_id': response.json()['document']['id']})
    assert stored['source']['kind'] == 'manual' and stored['source']['channel'] == 'web'
