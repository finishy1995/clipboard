"""Runs against a real MongoDB: python -m pytest -m integration (needs TEST_MONGO_URI)."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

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


def test_selected_alias_and_ocr_event_preserve_original_analysis(settings, real_db):
    config = replace(settings, api_token_hashes=_token_hashes('test-owner'))
    with TestClient(create_app(config, real_db)) as client:
        client.headers.update({'Authorization': 'Bearer test-owner'})
        image = upload(client, b'example', name='ticket.webp', mime='image/webp')
        doc = client.post('/api/ingest', json={'content': 'QZM 联调', 'fileIds': [image['id']]}).json()['document']
        path = f"/api/documents/{doc['id']}"
        version = doc['versionId']
        ocr = '2026-12-07 G1234，10:36 从甲城东出发，11:43 到达乙城南。'
        assert client.put(path + '/analysis', json={'versionId': version, 'images': [
            {'fileId': image['id'], 'ocrText': ocr, 'description': '车票'}]}).status_code == 200
        before = real_db.document_analysis.find_one({'_id': version})
        assert client.put(path + '/target-time', json={
            'versionId': version, 'targetTime': {'precision': 'hour', 'value': '2026-12-07T10'}}).status_code == 200
        changes = client.get('/api/events/preview').json()['changes']
        assert len(changes) == 1 and changes[0]['targetTime']['value'] == '2026-12-07T10:36'
        assert client.post('/api/events/apply', json={'changes': changes}).json()['applied'] == 1
        goals = client.get('/api/target-timeline/week?date=2026-12-07').json()['documents']
        assert goals[0]['eventKind'] == 'ticket' and goals[0]['targetTime'] == changes[0]['targetTime']

        item = client.post('/api/profile', json={'kind': 'term', 'context': '软件', 'value': '私有依据',
                                                'term': 'QZM', 'alias': '示例工具'}).json()['item']
        profile = '/api/profile/' + item['id']
        revision = {'revision': item['revision']}
        candidates = client.post(profile + '/preview', json=revision).json()['candidates']
        assert [row['versionId'] for row in candidates] == [version]
        assert client.post(profile + '/apply', json=revision | {'versionIds': [version]}).json()['applied'] == 1
        query = {'q': '示例工具 联调 G1234', 'section': 'all'}
        assert client.get('/api/documents', params=query).json()['documents'][0]['versionId'] == version
        assert client.patch(profile, json=revision | {'status': 'disabled'}).status_code == 200
        assert not client.get('/api/documents', params=query).json()['documents']
        assert real_db.document_analysis.find_one({'_id': version}) == before


@pytest.mark.parametrize('with_image', [False, True])
def test_concurrent_create_retries_share_one_record_and_attachment(live, real_db, with_image):
    headers = {'Idempotency-Key': 'integration-web-retries'}

    def save(_):
        payload = ({'files': {'files': ('a.png', b'photo', 'image/png')}, 'data': {'content': '记录'}}
                   if with_image else {'json': {'content': '记录'}})
        return live.post('/api/ingest?receipt=true', headers=headers, **payload)

    with ThreadPoolExecutor(max_workers=4) as pool:
        replies = list(pool.map(save, range(6)))
    assert sorted(r.status_code for r in replies) == [200] * 5 + [201]
    assert len({r.json()['document']['id'] for r in replies}) == 1
    assert real_db.documents.count_documents({}) == 1
    assert real_db.files.count_documents({}) == int(with_image)


def test_sparse_search_filters_before_lookup_and_keeps_revision_order(live, real_db):
    start = datetime(2026, 12, 7, tzinfo=timezone.utc)
    docs = [{'_id': str(i), 'rootId': str(i), 'version': 1, 'status': 'active', 'content': '会议',
             'capturedAt': start, 'revisedAt': start + timedelta(minutes=i), 'pinnedAt': None}
            for i in range(300)]
    docs[2]['fileNames'] = ['BlueHarbor.jpg']
    docs[3]['content'] = '会议 harbor'
    real_db.documents.insert_many(docs)
    real_db.document_analysis.insert_one({'_id': '1', 'images': [{'ocrText': 'Harbor'}]})
    collection = live.app.state.documents.documents
    params = {'section': 'all', 'view': 'card', 'q': '会议 Harbor', 'limit': 2}
    with patch.object(collection, 'aggregate', wraps=collection.aggregate) as aggregate:
        first = live.get('/api/documents', params=params).json()
    assert [doc['id'] for doc in first['documents']] == ['3', '2']
    rest = live.get('/api/documents', params=params | {'before': first['nextCursor']}).json()
    assert [doc['id'] for doc in rest['documents']] == ['1']
    assert rest['documents'][0]['searchMatches'] == ['Harbor'] and rest['nextCursor'] is None
    pipeline = aggregate.call_args.args[0]
    lookup = next(i for i, stage in enumerate(pipeline) if '$lookup' in stage)
    candidates = list(collection.aggregate(pipeline[:lookup] + [{'$project': {'_id': 1}}]))
    assert [doc['_id'] for doc in candidates] == ['3', '2', '1']
    with patch.object(collection, 'aggregate', wraps=collection.aggregate) as frequent:
        assert live.get('/api/documents', params=params | {'q': '会议'}).status_code == 200
    assert frequent.call_count == 1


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


def test_pinned_and_week_query_plans(live, real_db):
    start = datetime(2026, 12, 7, tzinfo=timezone.utc)
    docs = [{'_id': str(i), 'rootId': str(i), 'version': 1, 'status': 'active',
             'capturedAt': start, 'revisedAt': start + timedelta(minutes=i),
             'pinnedAt': start if i < 5 else None} for i in range(200)]
    real_db.documents.insert_many(docs)
    pinned = {'status': 'active', 'pinnedAt': {'$type': 'date'}}
    explain = real_db.documents.find(pinned).sort(LATEST_SORT).limit(21).explain()
    plan = str(explain['queryPlanner']['winningPlan'])
    assert 'active_pinned_revised' in plan and "'SORT'" not in plan
    assert explain['executionStats']['totalDocsExamined'] == 5

    real_db.document_target_times.insert_many([
        {'_id': str(i), 'targetTime': {'precision': 'day', 'value': (start + timedelta(days=i)).date().isoformat()}}
        for i in range(200)])
    targets = live.app.state.documents.target_times
    with patch.object(targets, 'aggregate', wraps=targets.aggregate) as aggregate:
        result = live.get('/api/target-timeline/week?date=2026-12-07').json()
    assert [doc['id'] for doc in result['documents']] == [str(i) for i in range(7)]
    explain = real_db.command('explain', {'aggregate': targets.name, 'pipeline': aggregate.call_args.args[0],
                                          'cursor': {}}, verbosity='executionStats')
    cursor = explain['stages'][0]['$cursor'] if 'stages' in explain else explain
    assert 'target_value' in str(cursor['queryPlanner']['winningPlan'])
    # The cursor may include the seven indexed document lookups as well as the seven targets.
    assert cursor['executionStats']['totalDocsExamined'] <= 14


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
