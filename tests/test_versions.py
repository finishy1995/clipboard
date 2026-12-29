import pytest
from pymongo.errors import DuplicateKeyError

from app.core import utcnow
from app.db import ensure_indexes
from conftest import upload


def add(client, content='', file_ids=(), captured_at=None):
    body = {'content': content, 'fileIds': list(file_ids)}
    if captured_at:
        body['capturedAt'] = captured_at
    response = client.post('/api/ingest', json=body)
    assert response.status_code == 201, response.text
    return response.json()['document']


def edit(client, doc, content, status=201, **headers):
    response = client.post(f"/api/documents/{doc['id']}/versions",
                           json={'content': content, 'baseVersionId': doc['versionId']}, headers=headers)
    assert response.status_code == status, response.text
    return response.json().get('document')


def restore(client, doc, version_id, base_version_id, status=201):
    response = client.post(f"/api/documents/{doc['id']}/versions/{version_id}/restore",
                           json={'baseVersionId': base_version_id})
    assert response.status_code == status, response.text
    return response.json().get('document')


def versions(client, doc):
    response = client.get(f"/api/documents/{doc['id']}/versions")
    assert response.status_code == 200, response.text
    return response.json()['versions']


def test_new_record_is_version_one(client, state):
    doc = add(client, 'v1')
    assert doc['id'] == doc['versionId'] and doc['version'] == 1 and doc['editedAt'] is None
    stored = state.db.documents.find_one({'_id': doc['id']})
    assert stored['rootId'] == doc['id'] and stored['previousVersionId'] is None
    assert stored['revisedAt'] == stored['capturedAt']


def test_edit_appends_version_and_keeps_old(client, state):
    v1 = add(client, 'old text')
    v2 = edit(client, v1, 'new text')
    assert v2['id'] == v1['id'] and v2['versionId'] != v1['versionId']
    assert v2['version'] == 2 and v2['content'] == 'new text' and v2['editedAt'] is not None
    assert v2['capturedAt'] == v1['capturedAt']
    assert [doc['version'] for doc in client.get('/api/documents').json()['documents']] == [2]
    assert [doc['versionId'] for doc in versions(client, v1)] == [v2['versionId'], v1['versionId']]

    old = state.db.documents.find_one({'_id': v1['versionId']})
    new = state.db.documents.find_one({'_id': v2['versionId']})
    assert old['content'] == 'old text' and old['status'] == 'superseded'
    assert new['status'] == 'active' and new['rootId'] == v1['id']
    assert new['previousVersionId'] == v1['versionId']
    assert state.db.documents.count_documents({'rootId': v1['id']}) == 2
    assert state.db.documents.count_documents({'rootId': v1['id'], 'status': 'active'}) == 1


def test_edit_keeps_files(client):
    file = upload(client, b'abc', name='a.txt')
    v1 = add(client, 'x', [file['id']])
    v2 = edit(client, v1, 'y')
    assert [f['id'] for f in v2['files']] == [file['id']]
    assert client.get(f"/api/files/{file['id']}/content").content == b'abc'
    # A file-only record may drop its text; a text-only record may not become empty.
    assert edit(client, v2, '')['content'] == ''
    edit(client, add(client, 'only text'), '  ', status=400)


def test_unchanged_content_creates_no_version(client, state):
    v1 = add(client, 'same')
    same = edit(client, v1, 'same', status=200)
    assert same['versionId'] == v1['versionId'] and same['version'] == 1
    assert state.db.documents.count_documents({'rootId': v1['id']}) == 1


def test_stale_base_is_rejected(client):
    v1 = add(client, 'a')
    edit(client, v1, 'b')
    response = client.post(f"/api/documents/{v1['id']}/versions",
                           json={'content': 'c', 'baseVersionId': v1['versionId']})
    assert response.status_code == 409
    assert client.get(f"/api/documents/{v1['id']}").json()['document']['content'] == 'b'


def test_edit_during_activation_reports_conflict_or_replays_same_key(client, state, monkeypatch):
    base = add(client, '原文')
    winner = edit(client, base, '新版本', **{'Idempotency-Key': 'concurrent-key'})
    collection = state.ingest.documents
    original = collection.find_one
    first_lookup = True

    def concurrent(query, *args, **kwargs):
        nonlocal first_lookup
        if query == {'rootId': base['id'], 'status': 'active'}:
            return None
        if first_lookup and query == {'source.clientRequestId': 'concurrent-key'}:
            first_lookup = False
            return None
        return original(query, *args, **kwargs)

    monkeypatch.setattr(collection, 'find_one', concurrent)
    edit(client, base, '另一个编辑', status=409)
    replay = edit(client, base, '新版本', status=200, **{'Idempotency-Key': 'concurrent-key'})
    assert replay['versionId'] == winner['versionId']
    assert collection.count_documents({'rootId': base['id']}) == 2


def test_edit_validation(client):
    v1 = add(client, 'a')
    assert client.post(f"/api/documents/{v1['id']}/versions", json={'content': 'b'}).status_code == 400
    assert client.post(f"/api/documents/{v1['id']}/versions",
                       json={'content': 1, 'baseVersionId': v1['versionId']}).status_code == 400
    assert client.post('/api/documents/doc_missing/versions',
                       json={'content': 'b', 'baseVersionId': 'doc_missing'}).status_code == 404
    edit(client, v1, 'x' * (200 * 1024 + 1), status=413)


def test_edit_idempotency_key(client, state):
    v1 = add(client, 'a')
    key = {'Idempotency-Key': 'edit-key-0001'}
    first = edit(client, v1, 'b', **key)
    replay = edit(client, v1, 'b', status=200, **key)
    assert replay['versionId'] == first['versionId']
    edit(client, v1, 'c', status=409, **key)
    assert state.db.documents.count_documents({'rootId': v1['id']}) == 2


def test_reads_only_return_current_version(client):
    v1 = add(client, 'alpha original', captured_at='2026-11-29T02:00:00Z')
    edit(client, v1, 'beta edited')
    for params in ({}, {'section': 'latest'}):
        docs = client.get('/api/documents', params=params).json()['documents']
        assert [d['content'] for d in docs] == ['beta edited']
    assert client.get('/api/documents', params={'q': 'alpha'}).json()['documents'] == []
    assert len(client.get('/api/documents', params={'q': 'beta'}).json()['documents']) == 1
    timeline = client.get('/api/timeline', params={'date': '2026-11-29'}).json()['documents']
    assert [d['content'] for d in timeline] == ['beta edited']
    assert client.get(f"/api/documents/{v1['id']}").json()['document']['content'] == 'beta edited'
    # Version ids other than the root are not record ids.
    current = client.get(f"/api/documents/{v1['id']}").json()['document']
    assert client.get(f"/api/documents/{current['versionId']}").status_code == 404


def test_edit_moves_record_to_top_of_latest(client):
    a = add(client, 'a', captured_at='2026-11-01T00:00:00Z')
    b = add(client, 'b', captured_at='2026-11-02T00:00:00Z')
    edit(client, a, 'a2')
    data = client.get('/api/documents', params={'section': 'latest'}).json()
    assert [d['id'] for d in data['documents']] == [a['id'], b['id']]


def test_latest_pages_stay_complete_with_history(client):
    docs = [add(client, f'n{i}', captured_at=f'2026-11-{1 + i:02d}T00:00:00Z') for i in range(25)]
    for doc in docs[:5]:
        current = doc
        for round_ in range(3):
            current = edit(client, current, f'{doc["content"]}-{round_}')
    seen, cursor = [], None
    while True:
        params = {'section': 'latest'} | ({'before': cursor} if cursor else {})
        data = client.get('/api/documents', params=params).json()
        seen += [d['id'] for d in data['documents']]
        if (cursor := data['nextCursor']) is None:
            break
    assert len(seen) == 25 and set(seen) == {d['id'] for d in docs}
    assert seen[:5] == [d['id'] for d in reversed(docs[:5])]


def test_pin_follows_record_across_versions(client, state):
    v1 = add(client, 'a')
    client.patch(f"/api/documents/{v1['id']}/pin", json={'pinned': True})
    v2 = edit(client, client.get(f"/api/documents/{v1['id']}").json()['document'], 'b')
    assert v2['pinned'] is True
    pinned = client.get('/api/documents', params={'section': 'pinned'}).json()['documents']
    assert [d['versionId'] for d in pinned] == [v2['versionId']]
    unpinned = client.patch(f"/api/documents/{v1['id']}/pin", json={'pinned': False}).json()['document']
    assert unpinned['pinned'] is False and unpinned['versionId'] == v2['versionId']
    assert state.db.documents.find_one({'_id': v1['versionId']})['content'] == 'a'


def test_versions_lists_history_newest_first(client):
    v1 = add(client, 'one')
    v2 = edit(client, v1, 'two')
    v3 = edit(client, v2, 'three')
    items = versions(client, v1)
    assert [v['version'] for v in items] == [3, 2, 1]
    assert [v['content'] for v in items] == ['three', 'two', 'one']
    assert [v['current'] for v in items] == [True, False, False]
    assert items[0]['versionId'] == v3['versionId']
    assert client.get('/api/documents/doc_missing/versions').status_code == 404


def test_restore_creates_new_version_from_old_content(client, state):
    v1 = add(client, 'one')
    v2 = edit(client, v1, 'two')
    v3 = restore(client, v1, v1['versionId'], v2['versionId'])
    assert v3['version'] == 3 and v3['content'] == 'one' and v3['versionId'] != v1['versionId']
    items = versions(client, v1)
    assert items[0]['restoredFromVersion'] == 1 and items[1]['restoredFromVersion'] is None
    assert state.db.documents.find_one({'_id': v1['versionId']})['status'] == 'superseded'

    same = restore(client, v1, v1['versionId'], v3['versionId'], status=200)
    assert same['versionId'] == v3['versionId']
    restore(client, v1, v2['versionId'], v2['versionId'], status=409)
    restore(client, v1, 'doc_missing', v3['versionId'], status=404)
    other = add(client, 'other')
    restore(client, v1, other['versionId'], v3['versionId'], status=404)


def test_database_allows_only_one_active_version(client, state):
    v1 = add(client, 'a')
    with pytest.raises(DuplicateKeyError):
        state.db.documents.insert_one({'_id': 'doc_dup', 'rootId': v1['id'], 'version': 2, 'status': 'active'})
    with pytest.raises(DuplicateKeyError):
        state.db.documents.insert_one({'_id': 'doc_dup', 'rootId': v1['id'], 'version': 1, 'status': 'pending'})


def test_pending_version_is_rolled_forward(client, state):
    v1 = add(client, 'a')
    stored = state.db.documents.find_one({'_id': v1['versionId']})
    pending = dict(stored, _id='doc_pending', content='b', version=2, previousVersionId=v1['versionId'],
                   status='pending', source={'kind': 'api', 'channel': 'api', 'clientRequestId': None})
    state.db.documents.insert_one(pending)
    assert client.get(f"/api/documents/{v1['id']}").json()['document']['content'] == 'a'

    assert state.ingest.finish_pending() == 1
    current = client.get(f"/api/documents/{v1['id']}").json()['document']
    assert current['versionId'] == 'doc_pending' and current['content'] == 'b'
    assert state.db.documents.find_one({'_id': v1['versionId']})['status'] == 'superseded'


def test_pending_version_finished_before_next_edit(client, state):
    v1 = add(client, 'a')
    stored = state.db.documents.find_one({'_id': v1['versionId']})
    state.db.documents.update_one({'_id': v1['versionId']}, {'$set': {'status': 'superseded'}})
    state.db.documents.insert_one(dict(stored, _id='doc_pending', content='b', version=2,
                                       previousVersionId=v1['versionId'], status='pending',
                                       source={'kind': 'api', 'channel': 'api', 'clientRequestId': None}))
    v3 = edit(client, {'id': v1['id'], 'versionId': 'doc_pending'}, 'c')
    assert v3['version'] == 3


def test_backfill_existing_documents(client, state):
    now = utcnow()
    state.db.documents.insert_one({'_id': 'doc_old', 'content': 'old', 'fileIds': [], 'fileNames': [],
                                   'status': 'active', 'pinnedAt': None, 'capturedAt': now, 'createdAt': now})
    ensure_indexes(state.db)
    stored = state.db.documents.find_one({'_id': 'doc_old'})
    assert stored['rootId'] == 'doc_old' and stored['version'] == 1 and stored['revisedAt'] == stored['capturedAt']
    doc = client.get('/api/documents/doc_old').json()['document']
    assert doc['id'] == 'doc_old' and doc['version'] == 1
    assert edit(client, doc, 'new')['version'] == 2
    assert 'timeline_pinned' not in state.db.documents.index_information()
