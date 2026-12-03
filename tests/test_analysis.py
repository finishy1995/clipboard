from __future__ import annotations

import pytest

from app.config import Settings, _token_hashes

from conftest import upload

OWNER = {'Authorization': 'Bearer test-owner'}
ASSISTANT = {'Authorization': 'Bearer test-assistant'}


@pytest.fixture
def secured(make_client):
    client = make_client(api_token_hashes=_token_hashes('test-owner'),
                         assistant_token_hashes=_token_hashes('test-assistant'))
    client.headers.update(OWNER)
    return client


def create(client, content='', file_ids=None, captured=None):
    body = {'content': content, 'fileIds': file_ids or []}
    if captured:
        body['capturedAt'] = captured
    response = client.post('/api/ingest', json=body)
    assert response.status_code == 201, response.text
    return response.json()['document']


def analysis_path(document):
    return f"/api/documents/{document['id']}/analysis"


def put_analysis(client, document, **fields):
    return client.put(analysis_path(document), headers=ASSISTANT, json={'versionId': document['versionId'], **fields})


def post_note(client, document, key='test-note-one', **fields):
    return client.post(f'{analysis_path(document)}/notes', headers=ASSISTANT | {'Idempotency-Key': key},
                       json={'versionId': document['versionId'], **fields})


def test_assistant_requires_distinct_owner_credentials():
    hashes = _token_hashes('test-key')
    with pytest.raises(ValueError, match='需要同时配置'):
        Settings(assistant_token_hashes=hashes)
    with pytest.raises(ValueError, match='不同的凭据'):
        Settings(api_token_hashes=hashes, assistant_token_hashes=hashes)


def test_assistant_can_read_current_records_and_files_but_not_edit(secured, db):
    attachment = upload(secured, b'example', 'test.png', 'image/png')
    orphan = upload(secured, b'orphan', 'other.png', 'image/png')
    document = create(secured, file_ids=[attachment['id']])
    path = f"/api/documents/{document['id']}"
    file_path = f"/api/files/{attachment['id']}/content"

    assert secured.get(f'{path}/analysis', headers=ASSISTANT).json() == {
        'versionId': document['versionId'], 'analysis': None}
    assert secured.get(path, headers=ASSISTANT).status_code == 200
    assert secured.get(file_path, headers=ASSISTANT | {'Range': 'bytes=0-2'}).content == b'exa'
    assert secured.get(f"/api/files/{orphan['id']}/content", headers=ASSISTANT).status_code == 404
    db.files.update_one({'_id': orphan['id']}, {'$set': {'docId': document['id']}})
    assert secured.get(f"/api/files/{orphan['id']}/content", headers=ASSISTANT).status_code == 404

    for method, endpoint in [('POST', '/api/ingest'), ('GET', f'{path}/versions'),
                             ('POST', f'{path}/versions'), ('PATCH', f'{path}/pin'),
                             ('POST', f"{path}/versions/{document['versionId']}/restore"),
                             ('POST', '/api/uploads'), ('GET', '/api/status')]:
        assert secured.request(method, endpoint, headers=ASSISTANT).status_code == 403
    assert secured.get(path, headers={'Authorization': ''}).status_code == 401


def test_analysis_requires_auth_even_when_legacy_reads_are_open(client):
    document = create(client, '文本')
    assert client.get('/api/documents').status_code == 200
    assert client.get(analysis_path(document)).status_code == 401
    assert put_analysis(client, document).status_code == 401


def test_all_feed_paginates_pinned_and_unpinned_by_revision_time(secured):
    old = create(secured, '旧', captured='2025-01-01T00:00:00Z')
    middle = create(secured, '中', captured='2025-01-02T00:00:00Z')
    recent = create(secured, '新', captured='2025-01-03T00:00:00Z')
    assert secured.patch(f"/api/documents/{old['id']}/pin", json={'pinned': True}).status_code == 200
    assert put_analysis(secured, middle, tags=['测试']).status_code == 200

    params = {'section': 'all', 'limit': 1}
    seen = []
    while True:
        response = secured.get('/api/documents', params=params, headers=ASSISTANT)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend((doc['id'], doc['analyzed'], doc['pinned']) for doc in page['documents'])
        if not page['nextCursor']:
            break
        assert len(seen) < 4
        params['before'] = page['nextCursor']
    assert seen == [(recent['id'], False, False), (middle['id'], True, False), (old['id'], False, True)]


def test_search_matches_metadata_and_original_fields_before_paginating(secured, db):
    image = upload(secured, b'screenshot', 'IMG_1234.jpg', 'image/jpeg')
    older = create(secured, '出差 1208', [image['id']], captured='2025-01-01T00:00:00Z')
    recent = create(secured, '新出差记录', captured='2025-01-02T00:00:00Z')
    fields = {'tags': ['住宿'], 'aliases': ['房间号'], 'description': '会议后的酒店截图', 'images': [
        {'fileId': image['id'], 'ocrText': 'Blue Harbor Café', 'description': '蓝色招牌'}]}
    response = put_analysis(secured, older, **fields)
    assert response.status_code == 200, response.text
    assert put_analysis(secured, older, **fields).json() == response.json()
    assert db.documents.find_one({'_id': older['versionId']})['content'] == '出差 1208'
    assert put_analysis(secured, recent, tags=['住宿']).status_code == 200

    for query in ('房间号', 'blue harbor', '蓝色招牌', '会议后的酒店截图', '住宿 1208 IMG_1234', '出差 招牌'):
        body = secured.get('/api/documents', params={'section': 'latest', 'limit': 1, 'q': query}).json()
        assert [doc['id'] for doc in body['documents']] == [older['id']], query
        assert body['nextCursor'] is None
    page = secured.get('/api/documents', params={'section': 'latest', 'limit': 1, 'q': '住宿'}).json()
    assert page['documents'][0]['id'] == recent['id']
    page2 = secured.get('/api/documents', params={'section': 'latest', 'limit': 1, 'q': '住宿',
                                                'before': page['nextCursor']}).json()
    assert page2['documents'][0]['id'] == older['id']
    assert secured.patch(f"/api/documents/{older['id']}/pin", json={'pinned': True}).status_code == 200
    pinned = secured.get('/api/documents', params={'section': 'pinned', 'q': 'Harbor 招牌'}).json()
    assert [doc['id'] for doc in pinned['documents']] == [older['id']]
    assert secured.get('/api/documents', params={'q': 'Harbor 无关词'}).json()['documents'] == []
    assert secured.get('/api/documents', params={'q': '.*'}).json()['documents'] == []


def test_notes_are_append_only_and_idempotent_with_version_scoped_parents(secured):
    document = create(secured, '1208')
    other = create(secured, '1309')
    first = post_note(secured, document, content='可能是设备编号')
    assert first.status_code == 201, first.text
    replay = post_note(secured, document, content='可能是设备编号')
    assert replay.status_code == 200 and replay.json() == first.json()
    assert post_note(secured, document, content='不同内容').status_code == 409
    parent = first.json()['note']['id']
    nested = post_note(secured, document, key='test-note-two', parentNoteId=parent, content='等待用户确认')
    assert nested.status_code == 201 and nested.json()['note']['parentNoteId'] == parent
    assert post_note(secured, other, key='test-note-three', parentNoteId=parent, content='无效').status_code == 400
    notes = secured.get(f'{analysis_path(document)}/notes', headers=ASSISTANT).json()['notes']
    assert {note['id'] for note in notes} == {parent, nested.json()['note']['id']}
    assert secured.get('/api/documents', params={'q': '设备编号'}).json()['documents'] == []


def test_edits_hide_previous_analysis_and_reject_stale_writes(secured, db):
    document = create(secured, '1208')
    assert put_analysis(secured, document, aliases=['房间号']).status_code == 200
    assert post_note(secured, document, content='个人速记').status_code == 201
    revised = secured.post(f"/api/documents/{document['id']}/versions",
                           json={'content': '1309', 'baseVersionId': document['versionId']})
    assert revised.status_code == 201
    current = revised.json()['document']
    assert put_analysis(secured, document, tags=['旧标签']).status_code == 409
    assert post_note(secured, document, content='旧版本').status_code == 409
    assert secured.get(analysis_path(current), headers=ASSISTANT).json()['analysis'] is None
    assert secured.get(f'{analysis_path(current)}/notes', headers=ASSISTANT).json()['notes'] == []
    assert secured.get('/api/documents?q=房间号').json()['documents'] == []
    assert db.document_analysis.find_one({'_id': document['versionId']})['aliases'] == ['房间号']
    assert put_analysis(secured, current, aliases=['房间号']).status_code == 200
    assert secured.get('/api/documents?q=房间号').json()['documents'][0]['versionId'] == current['versionId']


def test_analysis_rejects_images_from_other_records_or_unsupported_types(secured):
    photo = upload(secured, b'photo', 'test.png', 'image/png')
    pdf = upload(secured, b'pdf', 'test.pdf', 'application/pdf')
    create(secured, file_ids=[photo['id']])
    document = create(secured, file_ids=[pdf['id']])
    assert put_analysis(secured, document, images=[{'fileId': photo['id']}]).status_code == 400
    assert put_analysis(secured, document, images=[{'fileId': pdf['id']}]).status_code == 400
    assert put_analysis(secured, document, tags=[{}]).status_code == 400
    assert post_note(secured, document, key='', content='需要幂等键').status_code == 400
