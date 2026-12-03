"""Runs against a real MongoDB: python -m pytest -m integration (needs TEST_MONGO_URI)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from pymongo.errors import DuplicateKeyError

from app.config import _token_hashes
from app.main import create_app
from app.services.documents import LATEST_SORT, parse_cursor
from conftest import upload

pytestmark = pytest.mark.integration


@pytest.fixture
def live(settings, real_db):
    with TestClient(create_app(replace(settings), real_db)) as client:
        yield client


def test_partial_unique_indexes_allow_many_unkeyed_documents(live, real_db):
    for i in range(3):
        assert live.post('/api/ingest', json={'content': str(i)}).status_code == 201
    headers = {'Idempotency-Key': 'integration-key-1'}
    assert live.post('/api/ingest', json={'content': 'k'}, headers=headers).status_code == 201
    assert live.post('/api/ingest', json={'content': 'k'}, headers=headers).status_code == 200
    assert real_db.documents.count_documents({}) == 4


def test_upload_ingest_read_roundtrip(live):
    file = upload(live, b'hello world', name='a.txt', mime='text/plain')
    doc = live.post('/api/ingest', json={'content': 'x', 'fileIds': [file['id']]}).json()['document']
    assert live.get(f"/api/files/{file['id']}/content").content == b'hello world'
    assert live.get('/api/documents', params={'q': 'a.txt'}).json()['documents'][0]['id'] == doc['id']


def test_latest_page_uses_index_without_memory_sort(live, real_db):
    for i in range(30):
        live.post('/api/ingest', json={'content': str(i)})
    data = live.get('/api/documents', params={'section': 'latest'}).json()
    assert len(data['documents']) == 20 and data['nextCursor']
    second = live.get('/api/documents', params={'section': 'latest', 'before': data['nextCursor']}).json()
    assert len(second['documents']) == 10 and second['nextCursor'] is None

    revised, doc_id = parse_cursor(data['nextCursor'])
    query = {'$and': [{'status': 'active'}, {'pinnedAt': None},
                      {'$or': [{'revisedAt': {'$lt': revised}}, {'revisedAt': revised, '_id': {'$lt': doc_id}}]}]}
    def plan_for(filters):
        explain = real_db.documents.find(filters).sort(LATEST_SORT).limit(21).explain()
        return str(explain['queryPlanner']['winningPlan'])

    plan = plan_for(query)
    assert ('active_timeline' in plan or 'active_revised' in plan) and "'SORT'" not in plan
    all_records = plan_for({'status': 'active'})
    assert 'active_revised' in all_records and "'SORT'" not in all_records


def test_history_versions_stay_out_of_list_index(live, real_db):
    doc = live.post('/api/ingest', json={'content': 'v1'}).json()['document']
    for i in range(5):
        doc = live.post(f"/api/documents/{doc['id']}/versions",
                        json={'content': f'v{i + 2}', 'baseVersionId': doc['versionId']}).json()['document']
    assert real_db.documents.count_documents({}) == 6
    explain = real_db.command('explain', {'find': 'documents', 'filter': {'status': 'active', 'pinnedAt': None},
                                          'sort': dict(LATEST_SORT)}, verbosity='executionStats')
    assert explain['executionStats']['nReturned'] == 1
    assert explain['executionStats']['totalDocsExamined'] == 1


def test_database_rejects_second_active_version(live, real_db):
    doc = live.post('/api/ingest', json={'content': 'a'}).json()['document']
    with pytest.raises(DuplicateKeyError):
        real_db.documents.insert_one({'_id': 'doc_dup', 'rootId': doc['id'], 'version': 9, 'status': 'active'})


def test_concurrent_edits_on_same_base_yield_one_version(live, real_db):
    doc = live.post('/api/ingest', json={'content': 'base'}).json()['document']

    def attempt(i):
        return live.post(f"/api/documents/{doc['id']}/versions",
                         json={'content': f'edit {i}', 'baseVersionId': doc['versionId']}).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(attempt, range(8)))
    assert codes.count(201) == 1 and codes.count(409) == 7
    assert real_db.documents.count_documents({'rootId': doc['id'], 'status': 'active'}) == 1
    assert real_db.documents.count_documents({'rootId': doc['id']}) == 2


def test_analysis_lookup_and_concurrent_note_replay(settings, real_db):
    secured = replace(settings, api_token_hashes=_token_hashes('test-owner'),
                      assistant_token_hashes=_token_hashes('test-assistant'))
    owner = {'Authorization': 'Bearer test-owner'}
    assistant = {'Authorization': 'Bearer test-assistant'}
    with TestClient(create_app(secured, real_db)) as client:
        client.headers.update(owner)
        image = upload(client, b'example', name='photo.webp', mime='image/webp')
        doc = client.post('/api/ingest', json={'content': '出差', 'fileIds': [image['id']]}).json()['document']
        path = f"/api/documents/{doc['id']}/analysis"
        assert client.put(path, headers=assistant, json={'versionId': doc['versionId'], 'images': [
            {'fileId': image['id'], 'ocrText': '门牌 1208', 'description': '白色门牌'}]}).status_code == 200
        matches = client.get('/api/documents', params={'section': 'latest', 'q': '出差 1208 白色'}).json()['documents']
        assert [item['versionId'] for item in matches] == [doc['versionId']]

        def attempt(_):
            return client.post(f'{path}/notes', headers=assistant | {'Idempotency-Key': 'integration-note-replay'},
                               json={'versionId': doc['versionId'], 'content': '住宿记录'})

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(attempt, range(8)))
        assert sorted(reply.status_code for reply in replies) == [200] * 7 + [201]
        assert len({reply.json()['note']['id'] for reply in replies}) == 1
        assert real_db.document_analysis_notes.count_documents({}) == 1
