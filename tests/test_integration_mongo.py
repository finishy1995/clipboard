"""Runs against a real MongoDB: python -m pytest -m integration (needs TEST_MONGO_URI)."""
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.filestore import FileStore
from app.services.documents import LATEST_SORT, parse_cursor
from conftest import upload
from scripts.migrate_v51 import migrate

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

    captured, doc_id = parse_cursor(data['nextCursor'])
    query = {'$and': [{'status': 'active'}, {'pinnedAt': None},
                      {'$or': [{'capturedAt': {'$lt': captured}}, {'capturedAt': captured, '_id': {'$lt': doc_id}}]}]}
    plan = str(real_db.documents.find(query).sort(LATEST_SORT).limit(21).explain()['queryPlanner']['winningPlan'])
    assert 'timeline_pinned' in plan and "'SORT'" not in plan


def test_migration_rerun_on_real_indexes(real_db, tmp_path):
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    real_db.entries.insert_many([
        {'_id': 1, 'entry_type': 'text', 'content': 'a', 'created_at': '2026-01-01T00:00:00Z'},
        {'_id': 2, 'entry_type': 'text', 'content': 'b', 'created_at': '2026-01-02T00:00:00Z'},
    ])
    store = FileStore(tmp_path / 'hot')
    assert migrate(real_db.entries, real_db, store, uploads)['imported'] == 2
    assert migrate(real_db.entries, real_db, store, uploads)['skippedExisting'] == 2
