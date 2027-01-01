from __future__ import annotations

import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi.testclient import TestClient
from PIL import Image
from pymongo.errors import ServerSelectionTimeoutError

from app.config import Settings, _token_hashes
from app.core import utcnow
from app.main import create_app
from app.services.memory_providers import AtlasMemory, RemoteError
from app.services.recommendation_model import RecommendationModel
from app.services.recommendations import Recommendations
from conftest import upload

CONFIG = dict(api_token_hashes=_token_hashes('test-owner'), assistant_token_hashes=_token_hashes('test-helper'),
              openai_api_key='fixture-openai', aae_project_id='project', aae_service_account_token='fixture-aae',
              memory_user_id='owner-1')
OWNER = {'Authorization': 'Bearer test-owner'}
WEB = {'X-Memory-Client': 'web'}
CHOICES = [{'template': 'note', 'content': '整理稿一'}, {'template': 'idea', 'content': '整理稿二'}]


@pytest.fixture(autouse=True)
def no_external_http(monkeypatch):
    monkeypatch.setattr(requests.Session, 'request', Mock(side_effect=AssertionError('unexpected network')))


def response(data, code=200):
    return SimpleNamespace(status_code=code, json=lambda: data)


def generated(data):
    return response({'status': 'completed', 'output': [{'type': 'reasoning'}, {
        'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(data)}]}]})


def create(c, content='原始手写内容', ids=(), *, key='record-00001'):
    result = c.post('/api/ingest', json={'content': content, 'fileIds': list(ids)},
                    headers=WEB | {'Idempotency-Key': key})
    assert result.status_code in (200, 201), result.content
    return result.json()['document']


def path(doc):
    return f"/api/documents/{doc['id']}/recommendations"


def structured_result(packet):
    ids = [note['id'] for note in packet['notes']]
    if packet['kind'] == 'ask':
        result = {'answer': '请先看这条记录', 'sourceIds': ids[:1], 'searches': [], 'profileChanges': []}
        if 'catalog' in packet:
            result['tools'] = {'read_projects': [], 'read_notes': [], 'read_tasks': False, 'read_schedule': False}
        return result
    result = {'summary': '整理完成', 'sourceIds': ids, 'suggestions': [], 'projects': [], 'tasks': [],
              'questions': [], 'observations': [], 'resolved': []}
    if packet['kind'] == 'note':
        result.update(analysis={'title': '铁路出行', 'tags': ['出行'], 'aliases': ['列车'], 'description': '出行记录'},
                      targetTime=None, profileClues=[], recommendations=CHOICES if packet['recommend'] else [])
    if packet['kind'] == 'week':
        result['tools'] = {k: [] for k in ('read_records', 'read_tasks', 'read_projects', 'search_records',
                                           'read_profile', 'read_reviews')}
    if packet['kind'] == 'day':
        for key in ('tasks', 'projects', 'questions'):
            del result[key]
        result['tools'] = {k: [] for k in ('read_records', 'read_tasks', 'read_projects', 'search_records',
                                           'read_profile', 'ask_user', 'request_reanalysis')}
    if packet.get('stage'):
        from app.services.recommendation_model import contract
        schema = contract(packet['kind'], packet['stage'])[1]
        result = {k: result[k] for k in schema['required']}
        if 'tools' in result:
            result['tools'] = {k: [] for k in schema['properties']['tools']['required']}
    if packet['kind'] == 'answer':
        result['analysis'] = None
    return result


def setup_providers(monkeypatch, log):
    def post(url, **kwargs):
        data = kwargs['json']
        assert kwargs['allow_redirects'] is False
        if url.startswith('https://agentengine.mongodb.com/api/v1/projects/project/memory/'):
            assert kwargs['headers']['Authorization'] == 'Bearer fixture-aae'
            assert data['user_id'] == CONFIG['memory_user_id']
            if url.endswith('/context'):
                log.append(('aae-recall', data['query']))
                assert data['visibility'] == 'private' and data['include_memories'] is True
                return response({'selected_memories': [{'content': '同一份记忆'}, {'content': '旧约定'}]})
            assert url.endswith('/turns')
            log.append(('aae-add', data))
            return response({'acknowledged': True})
        assert url == 'https://api.openai.com/v1/responses'
        assert kwargs['headers']['Authorization'] == 'Bearer fixture-openai'
        name = data['text']['format']['name']
        assert data['model'] == 'gpt-6.2-sol'
        assert data['reasoning'] == {'effort': 'low' if name == 'ask' else 'medium'}
        assert data['store'] is False and data['text']['format']['strict']
        parts = data['input'][0]['content']
        if name == 'image_description':
            pictures = [p for p in parts if p['type'] == 'input_image']
            assert pictures and all(p['image_url'].startswith('data:image/jpeg;base64,') for p in pictures)
            log.append(('vision', len(pictures)))
            return generated({'description': '车票 G1234'})
        packet = json.loads(parts[0]['text'])
        assert packet['kind'] == name and data['instructions']
        log.append((name, packet))
        result = structured_result(packet)
        schema = data['text']['format']['schema']
        assert schema['additionalProperties'] is False
        assert set(schema['required']) == set(schema['properties']) == set(result)
        if name == 'note':
            assert schema['properties']['recommendations']['maxItems'] == 3
        return generated(result)

    monkeypatch.setattr(requests, 'post', post)


@pytest.fixture
def manual(make_client, monkeypatch):
    log = []
    setup_providers(monkeypatch, log)
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    c = make_client(**CONFIG)
    c.headers.update(OWNER)
    return c, c.app.state.recommendations, log


def run(worker):
    worker.reconcile()
    assert worker.process_one()


def png():
    data = io.BytesIO()
    Image.new('RGB', (3, 4), 'blue').save(data, format='PNG')
    return data.getvalue()


def test_manual_recall_before_import_owner_confirmation_and_rollback(manual):
    c, worker, log = manual
    photo = upload(c, png(), '敏感图片名.png', 'image/png')
    other = upload(c, b'unrelated contents', 'private.pdf', 'application/pdf')
    files = [photo['id'], other['id']]
    doc = create(c, '车次', files)
    root = doc['id']
    url = path(doc)
    assert c.get(url).json()['state'] == 'queued'
    assert create(c, '车次', files) == doc
    assert not log
    c.patch(f'/api/documents/{root}/pin', json={'pinned': True})
    run(worker)
    assert [op for op, _ in log] == ['vision', 'aae-recall', 'note']
    assert log[0][1] == 1
    assert '车次' in log[1][1] and 'G1234' in log[1][1]
    packet = log[-1][1]
    assert packet['context'] == ['同一份记忆', '旧约定']
    assert packet['recommend'] and packet['notes'][0]['text'] == '车次'
    assert packet['notes'][0]['imageText'] == '车票 G1234'
    assert worker.sync_one() and not worker.sync_one()
    turns = [data for op, data in log if op == 'aae-add']
    assert [(row['role'], row['content'], row['idempotency_key']) for row in turns] == [
        ('user', '车次\n图片识别\n车票 G1234', root), ('assistant', '已收录。', root + ':receipt')]
    assert all(row['session_id'] == root and row['metadata'] == {
        'document_id': root, 'version_id': root, 'version': 1} for row in turns)
    assert all(v not in str(log) for v in ('private.pdf', '敏感图片名', 'unrelated contents', '整理稿一'))
    assert not worker.process_one()
    result = c.get(url)
    assert result.headers['cache-control'] == 'no-store'
    assert '旧约定' not in result.text and result.json()['recallCount'] == 2
    items = result.json()['recommendations']
    assert [item['content'] for item in items] == ['整理稿一', '整理稿二']
    assert c.get('/api/documents', params={'q': '整理稿一'}).json()['documents'] == []
    analysis = worker.db.document_analysis.find_one({'_id': root})
    assert analysis['tags'] == ['出行'] and analysis['aliases'] == ['列车']
    assert analysis['images'] == [{'fileId': photo['id'], 'ocrText': '车票 G1234', 'description': ''}]
    assert '整理稿' not in str(analysis)
    assert worker.db.documents.count_documents({}) == 1
    assert c.get(f'/api/documents/{root}').json()['document']['content'] == '车次'

    accept = url + '/accept'
    body = {'baseVersionId': root, 'recommendationId': items[1]['id']}
    assert c.post(accept, json=body | {'content': '篡改'}).status_code == 400
    assert c.post(accept, json=body | {'recommendationId': 'invalid'}).status_code == 409
    chosen = c.post(accept, json=body)
    assert chosen.status_code == 201
    new = chosen.json()['document']
    assert new['content'] == '整理稿二' and new['version'] == 2 and new['pinned']
    assert new['files'] == doc['files'] and new['capturedAt'] == doc['capturedAt']
    assert new['manualProcessing'] == 'remember'
    assert c.post(accept, json=body).json()['document'] == new
    assert c.post(accept, json=body | {'recommendationId': items[0]['id']}).status_code == 409
    assert c.get(url).json()['recommendations'] == []
    versions = c.get(f'/api/documents/{root}/versions').json()['versions']
    assert [v['content'] for v in versions] == ['整理稿二', '车次']
    run(worker)
    assert c.get(url).json()['state'] == 'pending_sync'
    assert [data['recommend'] for op, data in log if op == 'note'] == [True, False]
    assert sum(op == 'vision' for op, _ in log) == 1
    assert worker.sync_one()
    assert log[-2][1]['content'] == '整理稿二\n图片识别\n车票 G1234'
    assert log[-2][1]['metadata'] == {'document_id': root, 'version_id': new['versionId'], 'version': 2}
    assert log[-1][1]['idempotency_key'] == new['versionId'] + ':receipt'
    assert c.get(url).json()['state'] == 'remembered'
    restored = c.post(f'/api/documents/{root}/versions/{root}/restore', json={'baseVersionId': new['versionId']})
    assert restored.json()['document']['content'] == '车次'
    assert c.post(accept, json=body).status_code == 409
    assert worker.db.documents.count_documents({}) == 3


def test_accept_edited_recommendation_saves_and_syncs_exact_text_once(manual):
    c, worker, log = manual
    attachment = upload(c, b'file', 'sample.txt', 'text/plain')
    doc = create(c, ids=[attachment['id']])
    url = path(doc)
    run(worker)
    choices = c.get(url).json()['recommendations']
    selected = choices[1]['id']
    edited = 'Memory 接入 GPT 聊天会话\n\n  - 考虑用 dots 压缩\n'
    body = {'baseVersionId': doc['versionId'], 'recommendationId': selected, 'editedContent': edited}
    headers = {'Idempotency-Key': 'accept:' + selected}
    for invalid in ('', '  \n', None, 42, doc['content'], '\ud800'):
        assert c.post(url + '/accept', content=json.dumps(body | {'editedContent': invalid})).status_code == 400
    assert c.post(url + '/accept', json=body | {'editedContent': '好' * 70000}).status_code == 413
    assert c.post(url + '/accept', json=body | {'recommendationId': 'missing'}).status_code == 409
    assert c.get(url).json()['recommendations'] == choices
    accepted = c.post(url + '/accept', json=body, headers=headers)
    assert accepted.status_code == 201
    saved = accepted.json()['document']
    assert saved['manualProcessing'] == 'remember' and saved['content'] == edited
    assert saved['files'] == doc['files'] and saved['version'] == 2
    replay = c.post(url + '/accept', json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == accepted.json()
    assert c.post(url + '/accept', json=body | {'editedContent': '另一次修改'}, headers=headers).status_code == 409
    versions = c.get(f"/api/documents/{doc['id']}/versions").json()['versions']
    assert [v['content'] for v in versions] == [edited, doc['content']]
    assert worker.jobs.find_one({'_id': doc['versionId']})['recommendations'] == choices
    run(worker)
    assert worker.sync_one() and worker.sync_one() and not worker.sync_one()
    assert [packet['recommend'] for op, packet in log if op == 'note'] == [True, False]
    assert [row['content'] for op, row in log if op == 'aae-add' and row['role'] == 'user'] == [edited.strip()]
    assert c.get(url).json()['state'] == 'remembered'


def test_accept_preserves_visible_projects_before_and_after_sync(manual, monkeypatch):
    c, worker, _ = manual
    doc = create(c)
    base = doc['versionId']
    url = path(doc)

    def organize(packet):
        if not packet['recommend']:
            assert packet['notes'][0]['projects'] == ['Memory 系统', '开发', '项目时间线']
        names = ['Memory 系统', '开发'] if packet['recommend'] else ['另一个项目']
        return structured_result(packet) | {'projects': [
            {'name': name, 'sourceIds': [packet['notes'][0]['id']], 'description': name, 'details': name}
            for name in names]}

    monkeypatch.setattr(worker.copilot, 'run', organize)
    run(worker)
    project = c.post('/api/projects', headers={'Idempotency-Key': 'timeline-project'},
                     json={'name': '项目时间线', 'keywords': ['时间线']}).json()['project']
    mark = {'documentId': doc['id'], 'versionId': base, 'kind': 'decision', 'reason': '先采用原方案'}
    c.post(f"/api/projects/{project['id']}/entries", headers={'Idempotency-Key': 'timeline-mark'},
           json=mark).raise_for_status()
    names = ['Memory 系统', '开发', '项目时间线']
    assert c.get('/api/documents/' + doc['id']).json()['document']['projects'] == names
    selected = c.get(url).json()['recommendations'][0]['id']
    body = {'baseVersionId': base, 'recommendationId': selected}
    accepted = c.post(url + '/accept', json=body).json()['document']
    assert accepted['projects'] == names and accepted['project'] == names[0]
    vid = accepted['versionId']
    assert not worker.db.assistant_labels.find_one({'_id': vid}).get('manual')
    assert worker.db.project_entries.count_documents({}) == 1
    assert worker.db.project_entries.find_one()['versionId'] == base
    for name in names:
        [card] = c.get('/api/documents', params={'section': 'all', 'view': 'card', 'q': name}).json()['documents']
        assert card['versionId'] == vid and card['projects'] == names
    run(worker)
    assert c.get(url).json()['state'] == 'pending_sync'
    assert worker.sync_one() and worker.sync_one() and not worker.sync_one()
    assert c.get(url).json()['state'] == 'remembered'
    assert c.get('/api/documents/' + doc['id']).json()['document']['projects'] == names
    assert {p['name']: [s['versionId'] for s in p['sources']] for p in c.get('/api/copilot').json()['projects']} == {
        name: [vid] for name in names}
    c.post('/api/copilot/projects', json={'versionId': vid, 'projects': []}).raise_for_status()
    assert c.post(url + '/accept', json=body).json()['document']['projects'] == []


def test_startup_repairs_only_missing_accepted_memberships(manual, make_client):
    c, worker, _ = manual
    db = worker.db
    doc = create(c)
    run(worker)
    choice = c.get(path(doc)).json()['recommendations'][0]
    body = {'baseVersionId': doc['versionId'], 'recommendationId': choice['id']}
    accepted = c.post(path(doc) + '/accept', json=body).json()['document']
    # Simulate the old database with a single-project label on the original alone.
    db.assistant_labels.insert_one({'_id': doc['versionId'], 'rootId': doc['id'], 'project': '原归属',
                                    'updatedAt': utcnow()})
    versions = list(db.documents.find())
    restarted = make_client(**CONFIG)
    restarted.headers.update(OWNER)
    url = '/api/documents/' + doc['id']
    assert restarted.get(url).json()['document']['projects'] == ['原归属']
    assert restarted.get('/api/documents?q=原归属').json()['documents'][0]['versionId'] == accepted['versionId']
    for projects in (['新归属'], []):
        changes = {'versionId': accepted['versionId'], 'projects': projects}
        restarted.post('/api/copilot/projects', json=changes).raise_for_status()
        restarted.app.state.ingest.backfill_accepted_projects()
        assert restarted.get(url).json()['document']['projects'] == projects
    assert list(db.documents.find()) == versions


def test_accept_and_reject_are_mutually_exclusive(manual):
    c, worker, _ = manual
    doc = create(c)
    run(worker)
    url = path(doc)
    body = {'baseVersionId': doc['versionId']}
    choice = c.get(url).json()['recommendations'][0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        accept = pool.submit(c.post, url + '/accept', json=body | {'recommendationId': choice['id']})
        reject = pool.submit(c.post, url + '/reject', json=body)
    result = accept.result().status_code, reject.result().status_code
    assert result in ((201, 409), (409, 200))
    assert worker.db.documents.count_documents({}) == (2 if result[0] == 201 else 1)


def test_reject_is_durable_version_bound_and_keeps_original_sync(manual):
    c, worker, log = manual
    doc = create(c)
    url = path(doc)
    body = {'baseVersionId': doc['versionId']}
    assert c.post(url + '/reject', json=body).status_code == 409
    run(worker)
    selected = c.get(url).json()['recommendations'][0]['id']
    assert c.post(url + '/reject', json={'baseVersionId': 'other'}).status_code == 409
    for _ in range(2):
        assert c.post(url + '/reject', json=body).json()['state'] == 'rejected'
    assert worker.sync_one() and not worker.sync_one()
    assert log[-2][1]['content'] == doc['content']
    assert c.get(url).json()['recommendations'] == []
    assert c.post(url + '/accept', json=body | {'recommendationId': selected}).status_code == 409
    assert c.post(url + '/retry', json=body).status_code == 409
    assert worker.db.documents.count_documents({}) == 1
    current = c.get('/api/documents/' + doc['id']).json()['document']
    assert current['content'] == doc['content'] and current['recommendationState'] == 'rejected'
    assert c.get('/api/documents?section=all&view=card').json()['documents'] == [current]
    new = c.post(f"/api/documents/{doc['id']}/versions", headers=WEB,
                 json=body | {'content': '重新编辑'}).json()['document']
    assert new['manualProcessing'] == 'recommend' and new['recommendationState'] == 'queued'
    run(worker)
    assert c.get(url).json()['state'] == 'ready'
    assert c.post(url + '/reject', json=body).status_code == 409


def test_manual_image_only_and_non_images_never_sent(manual):
    c, worker, log = manual
    image = c.post('/api/ingest?receipt=true', headers=WEB, files={'files': ('x.png', png(), 'image/png')})
    doc = image.json()['document']
    assert set(doc) == {'id', 'versionId', 'manualProcessing'}
    run(worker)
    assert 'G1234' in log[1][1] and c.get(path(doc)).json()['state'] == 'ready'
    log.clear()
    file = upload(c, b'secret words', 'private.txt', 'text/plain')
    fake = upload(c, b'<html>text</html>', 'fake.png', 'image/png')
    oss = upload(c, png(), 'oss.png', 'image/png')
    worker.db.files.update_one({'_id': oss['id']}, {'$set': {'storageTier': 'oss'}})
    doc = create(c, '', [file['id'], fake['id'], oss['id']])
    run(worker)
    assert c.get(path(doc)).json()['state'] == 'skipped'
    assert not log


def test_ignore_other_channels_and_their_web_edits(manual):
    c, worker, log = manual
    api = c.post('/api/ingest', json={'content': '脚本提交', 'channel': 'web'}).json()['document']
    script = c.post('/api/ingest', headers=WEB, json={'content': '接口导入', 'channel': 'other'}).json()['document']
    for kind in ('google_calendar', 'garmin', 'legacy'):
        c.app.state.ingest.ingest('不处理', [], kind=kind, channel='web')
    for doc in (api, script):
        assert c.get(path(doc)).json()['state'] == 'disabled'
        for text in ('修改外部条目', '再次修改'):
            doc = c.post(f"/api/documents/{doc['id']}/versions", headers=WEB,
                         json={'content': text, 'baseVersionId': doc['versionId']}).json()['document']
            assert 'manualProcessing' not in doc
    worker.reconcile()
    assert not worker.process_one() and worker.inbox.empty() and not log


def test_stale_and_foreign_selection_never_overwrite_manual_edit(manual):
    c, worker, log = manual
    first = create(c)
    run(worker)
    selected = c.get(path(first)).json()['recommendations'][0]['id']
    body = {'recommendationId': selected, 'baseVersionId': first['versionId']}
    other = create(c, '另一条', key='different-record')
    assert c.post(path(other) + '/accept', json=body).status_code == 409
    response = c.post(f"/api/documents/{first['id']}/versions", headers=WEB,
                      json={'baseVersionId': first['versionId'], 'content': '手工编辑'})
    assert response.status_code == 201
    assert c.post(path(first) + '/accept', json=body).status_code == 409
    assert c.get(path(first)).json()['state'] == 'queued'
    run(worker)
    assert worker.process_one()
    assert c.get(path(first)).json()['versionId'] == response.json()['document']['versionId']
    assert c.get(path(first)).json()['state'] == 'ready'
    assert sum(op == 'note' for op, _ in log) == 3
    assert worker.sync_one()
    assert worker.jobs.find_one({'_id': first['id']})['aaeSaved'] is False
    assert not any(op == 'aae-add' for op, _ in log)


def test_recall_excludes_the_same_record_superseded_and_nonmanual_sources(manual, monkeypatch):
    c, worker, log = manual
    first = create(c)
    old = create(c, '准备修改', key='older-source')
    new = c.post(f"/api/documents/{old['id']}/versions", headers=WEB,
                 json={'content': '修正', 'baseVersionId': old['id']}).json()['document']
    external = c.post('/api/ingest', json={'content': '外部数据'}).json()['document']
    keep = create(c, '另一条记忆', key='newer-source')
    rows = [{'content': doc['content'], 'metadata': {'version_id': doc['versionId'], 'document_id': doc['id']}}
            for doc in (first, old, external, new, keep)]
    rows.extend([{'content': '他人记忆', 'user_id': 'other'}, {'content': '他人记忆', 'metadata': {'user_id': 'other'}},
                 {'content': '修正'}, {'content': '无效', 'metadata': {'version_id': 'missing'}}])
    monkeypatch.setattr(worker.aae, 'recall', lambda query: rows)
    worker._enqueue(first['id'])
    assert worker.process_one()
    assert log[-1][1]['context'] == ['修正', '另一条记忆']


def test_extracted_memories_match_actual_cited_turn_and_disappear_after_edit(manual, monkeypatch):
    c, worker, log = manual
    first = create(c, '栗树项目测试样本 5917')
    run(worker)
    assert worker.sync_one()
    sent = next(data['content'] for op, data in log if op == 'aae-add')

    def cited(role, text):
        return {'contextual_metadata': {'cited_text': [{'cited_idx': 0, 'cited_text': {
            'role': role, 'content': text}}]}}

    rows = [{'source': 'episodic', 'content': '原始事件', 'metadata': {'session_id': first['versionId']}},
            {'source': 'semantic', 'content': '有依据', 'metadata': cited('user', sent)},
            {'source': 'procedural', 'content': '不完整', 'metadata': cited('user', sent[:-1])},
            {'source': 'semantic', 'content': '错误角色', 'metadata': cited('assistant', sent)}]
    monkeypatch.setattr(worker.aae, 'recall', lambda query: rows)
    assert worker.copilot.recall('栗树') == (['原始事件', '有依据'], [first['versionId']])
    assert worker.copilot.recall('栗树', first['id']) == ([], [])
    assert c.post(f"/api/documents/{first['id']}/versions", headers=WEB, json={
        'baseVersionId': first['versionId'], 'content': '编号变更'}).status_code == 201
    assert worker.copilot.recall('栗树') == ([], [])


def test_no_credentials_no_network_and_owner_only_access(make_client, monkeypatch):
    post = Mock(side_effect=AssertionError('unexpected network'))
    monkeypatch.setattr(requests, 'post', post)
    disabled = make_client(api_token_hashes=CONFIG['api_token_hashes'])
    disabled.headers.update(OWNER)
    assert 'manualProcessing' not in create(disabled)
    c = make_client(**(CONFIG | {'aae_project_id': ''}))
    c.headers.update(OWNER)
    doc = create(c, '新记录', key='waiting-01')
    url = path(doc)
    assert c.get(url).json()['state'] == 'unconfigured'
    for method, suffix in [('GET', ''), ('POST', '/retry'), ('POST', '/accept'), ('POST', '/reject')]:
        assert c.request(method, url + suffix, headers={'Authorization': 'Bearer test-helper'}).status_code == 403
        assert c.request(method, url + suffix, headers={'Authorization': ''}).status_code == 401
    assert not post.called
    monkeypatch.setattr('app.config.os.environ', {
        'OPENAI_API_KEY': '  fixture-openai  ', 'AAE_SERVICE_ACCOUNT_TOKEN': 'fixture-aae',
        'API_TOKENS': 'test-owner', 'AAE_WORKSPACE_ID': '  workspace  '})
    settings = Settings.from_env()
    assert settings.openai_api_key == 'fixture-openai'
    assert settings.aae_workspace_id == 'workspace'
    assert 'fixture-openai' not in repr(settings) and 'fixture-aae' not in repr(settings)


def test_retry_recovers_expired_lease_and_resumes_checked_plan(manual, monkeypatch):
    c, worker, log = manual
    doc = create(c)
    worker.reconcile()
    job = {'_id': doc['id']}
    worker.jobs.update_one(job, {'$set': {'state': 'running', 'lease': 'lost', 'dueAt': utcnow() - timedelta(seconds=1)}})
    with monkeypatch.context() as patch:
        patch.setattr(worker.copilot.state, 'apply', Mock(side_effect=OSError('private error')))
        assert worker.process_one()
        assert not worker.process_one()
        assert c.get(path(doc)).json()['state'] == 'retrying'
        assert 'private error' not in str(worker.jobs.find_one(job))
        assert 'plan' in worker.jobs.find_one(job) and 'plan' not in c.get(path(doc)).json()
        assert not worker.sync_one()
    worker.jobs.update_one(job, {'$set': {'dueAt': utcnow()}})
    assert worker.process_one()
    assert c.get(path(doc)).json()['state'] == 'ready'
    assert [op for op, _ in log] == ['aae-recall', 'note']
    assert 'plan' not in worker.jobs.find_one(job)
    assert worker.sync_one() and not worker.sync_one()
    assert worker.jobs.find_one(job)['aaeSaved']


def test_unprovisioned_memory_keeps_notes_and_qa_available_then_resumes_sync(manual, monkeypatch):
    c, worker, log = manual
    doc = create(c)
    post = requests.post
    calls = []

    def unavailable(url, **kwargs):
        if '/memory/' in url:
            calls.append(url)
            return response({'error': 'private runtime error'}, 404)
        return post(url, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(requests, 'post', unavailable)
        run(worker)
        assert c.get(path(doc)).json()['state'] == 'ready'
        assert log[-1][1]['context'] == []
        assert not worker.sync_one()
        overview = c.get('/api/copilot')
        assert overview.json()['enabled'] and '暂不可用' in overview.json()['message']
        assert 'private runtime error' not in overview.text
        asked = c.post('/api/copilot/ask', json={'question': '手写内容在哪？'},
                       headers={'Idempotency-Key': 'ask-00001'})
        assert asked.status_code == 200
        assert asked.json()['message']['sources'][0]['versionId'] == doc['versionId']
        assert len(calls) == 1 and calls[0].endswith('/memory/context')
    worker.copilot.memory_backoff = 0
    assert worker.sync_one() and not worker.sync_one()
    assert [op for op, _ in log] == ['note', 'ask', 'aae-add', 'aae-add']
    assert c.get('/api/copilot').json()['message'] == ''


def test_missing_receipt_replays_same_turn_keys_without_regenerating(manual, monkeypatch):
    c, worker, log = manual
    doc = create(c)
    run(worker)
    key = {'_id': doc['versionId']}
    post = requests.post

    def missing_receipt(url, **kwargs):
        res = post(url, **kwargs)
        return response({'acknowledged': False}) if kwargs['json'].get('role') == 'assistant' else res

    with monkeypatch.context() as patch:
        patch.setattr(requests, 'post', missing_receipt)
        assert worker.sync_one() and not worker.sync_one()
    row = worker.jobs.find_one(key)
    assert row['syncError'] and row['syncDueAt'] > utcnow() and 'syncLease' not in row
    assert c.get(path(doc)).json()['state'] == 'ready'
    worker.jobs.update_one(key, {'$set': {'syncDueAt': utcnow()}})
    assert not worker.sync_one()
    worker.copilot.memory_backoff = 0
    assert worker.sync_one() and not worker.process_one() and not worker.sync_one()
    assert [op for op, _ in log] == ['aae-recall', 'note'] + ['aae-add'] * 4
    assert log[2:4] == log[4:]
    row = worker.jobs.find_one(key)
    assert row['aaeSaved'] and all(k not in row for k in ('syncError', 'syncLease', 'syncDueAt'))


def test_failed_model_does_not_publish_and_owner_can_retry(manual, monkeypatch):
    c, worker, log = manual
    doc = create(c)
    url = path(doc)
    with monkeypatch.context() as patch:
        post = requests.post
        patch.setattr(requests, 'post', lambda url, **kw: response({'error': 'sensitive'}, 401)
                      if url.endswith('/responses') else post(url, **kw))
        run(worker)
        failure = c.get(url)
        assert failure.json()['state'] == 'failed' and 'sensitive' not in failure.text
        assert [op for op, _ in log] == ['aae-recall'] and not worker.sync_one()
    assert c.post(url + '/retry', json={'baseVersionId': 'wrong'}).status_code == 409
    body = {'baseVersionId': doc['versionId']}
    assert c.post(url + '/retry', json=body).status_code == 200
    assert c.post(url + '/retry', json=body).status_code == 409
    run(worker)
    assert c.get(url).json()['state'] == 'ready'


def test_ambiguous_insert_recovered_without_duplicate_jobs(manual, monkeypatch):
    c, worker, log = manual
    insert = worker.db.documents.insert_one

    def lost(doc):
        insert(doc)
        raise ServerSelectionTimeoutError('lost response')

    headers = WEB | {'Idempotency-Key': 'response-lost-1'}
    with monkeypatch.context() as patch:
        patch.setattr(worker.db.documents, 'insert_one', lost)
        assert c.post('/api/ingest', headers=headers, json={'content': '原文'}).status_code == 503
    assert worker.inbox.empty()
    run(worker)
    assert c.post('/api/ingest', headers=headers, json={'content': '原文'}).status_code == 200
    worker.reconcile()
    assert not worker.process_one()
    assert sum(op == 'note' for op, _ in log) == 1


def test_real_worker_does_not_block_or_publish_after_edit(settings, db, monkeypatch):
    log, started, release = [], threading.Event(), threading.Event()
    setup_providers(monkeypatch, log)
    original = RecommendationModel.run

    def slow(self, packet):
        if packet['kind'] == 'note' and packet['notes'][0]['text'] == '第一版':
            started.set()
            assert release.wait(5)
        return original(self, packet)

    monkeypatch.setattr(RecommendationModel, 'run', slow)
    with TestClient(create_app(replace(settings, **CONFIG), db), headers=OWNER) as c:
        doc = create(c, '第一版')
        try:
            assert started.wait(3)
            assert c.get(path(doc)).json()['state'] == 'running'
            new = c.post(f"/api/documents/{doc['id']}/versions", headers=WEB,
                         json={'baseVersionId': doc['id'], 'content': '第二版'}).json()['document']
        finally:
            release.set()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if (c.get(path(doc)).json()['state'] == 'ready'
                    and db.document_recommendations.find_one({'_id': doc['id'], 'state': 'stale'})):
                break
            time.sleep(.02)
        assert db.document_recommendations.find_one({'_id': doc['id']})['state'] == 'stale'
        assert not db.document_analysis.find_one({'_id': doc['id']})
        assert all(data['metadata']['version_id'] == new['versionId'] for op, data in log if op == 'aae-add')
        result = c.get(path(doc)).json()
        assert result['versionId'] == new['versionId'] and result['state'] == 'ready'
        assert db.documents.count_documents({'rootId': doc['id']}) == 2


@pytest.mark.parametrize('items', [CHOICES * 2, [None], [{'template': 'bad', 'content': 'abc'}],
                                   [{'template': 'code', 'content': '  '}], [{'template': 'note', 'content': '字' * 15}]])
def test_invalid_output_is_not_published(items, settings):
    model = RecommendationModel(replace(settings, max_content_bytes=20))
    with pytest.raises(RemoteError):
        model.candidates('原文', {'recommendations': items})


def test_duplicate_or_unchanged_outputs_omitted(settings):
    model = RecommendationModel(replace(settings, max_content_bytes=128))
    output = {'recommendations': [*CHOICES, {'template': 'code', 'content': '整理稿二'}]}
    assert len(model.candidates('整理稿一', output)) == 1


def test_aae_oauth_refresh_does_not_send_secrets_to_model(settings, monkeypatch):
    atlas = AtlasMemory(replace(settings, aae_project_id='project', aae_client_id='id', aae_client_secret='value'))
    post = Mock(side_effect=[response({'access_token': 'access', 'expires_in': 1200}),
                             response({'selected_memories': []}), response({'acknowledged': True}),
                             response({'acknowledged': True})])
    monkeypatch.setattr(requests, 'post', post)
    assert atlas.recall('记录') == []
    atlas.remember('version', 'version', '这是原文', {'document_id': 'record', 'version_id': 'version'})
    assert post.call_args_list[0].kwargs['auth'] == ('id', 'value')
    assert post.call_args_list[1].kwargs['headers']['Authorization'] == 'Bearer access'
    assert post.call_count == 4


def test_restart_after_setup_recalls_only_the_accepted_version(settings, db, monkeypatch):
    log = []
    setup_providers(monkeypatch, log)
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    config = replace(settings, **CONFIG)
    with TestClient(create_app(replace(config, aae_project_id=''), db), headers=OWNER) as c:
        doc = create(c)
        assert c.get(path(doc)).json()['state'] == 'unconfigured' and not log

    with TestClient(create_app(config, db), headers=OWNER) as c:
        worker = c.app.state.recommendations
        run(worker)
        assert worker.sync_one()
        first = c.get(path(doc)).json()
        selected = first['recommendations'][0]['id']
        assert c.post(path(doc) + '/accept', json={'baseVersionId': doc['id'],
                                                   'recommendationId': selected}).status_code == 201
        run(worker)
        assert c.get(path(doc)).json()['state'] == 'pending_sync'

    with TestClient(create_app(config, db), headers=OWNER) as c:
        worker = c.app.state.recommendations
        assert worker.sync_one()
        assert c.get(path(doc)).json()['state'] == 'remembered'
        rows = [data for op, data in log if op == 'aae-add' and data['role'] == 'user']
        assert [row['content'] for row in rows] == ['原始手写内容', '整理稿一']
        monkeypatch.setattr(worker.aae, 'recall', lambda query: rows)
        next_doc = create(c, '相关的另一条记录', key='new-record-2')
        run(worker)
        assert c.get(path(next_doc)).json()['state'] == 'ready'
        assert log[-1][1]['context'] == ['整理稿一']
        assert '整理稿二' not in str(log)


def test_workspace_uses_structured_invocation_and_isolated_sessions(make_client, monkeypatch):
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    invocations = []

    def post(url, **kwargs):
        assert kwargs['headers']['Authorization'] == 'Bearer fixture-aae'
        if url.endswith('/memory/context'):
            return response({'selected_memories': []})
        assert url == 'https://agentengine.mongodb.com/api/v1/projects/project/workspaces/workspace/invoke'
        assert kwargs['allow_redirects'] is False and kwargs['timeout'][1] == 180
        data = kwargs['json']
        assert 'fixture-' not in data['message']
        packet = json.loads(data['message'])
        invocations.append((data['session_id'], packet))
        return response({'success': True, 'status': 'completed', 'response': json.dumps(structured_result(packet))})

    monkeypatch.setattr(requests, 'post', post)
    c = make_client(**CONFIG, aae_workspace_id='workspace')
    c.headers.update(OWNER)
    doc = create(c)
    run(c.app.state.recommendations)
    assert c.get(path(doc)).json()['state'] == 'ready'
    result = c.post('/api/copilot/ask', json={'question': '原文在哪？'}, headers={'Idempotency-Key': 'ask-00001'})
    assert result.status_code == 200
    assert [packet['kind'] for _, packet in invocations] == ['note', 'ask']
    assert invocations[0][0] != invocations[1][0]
    assert invocations[0][1]['notes'][0]['id'] == doc['versionId']


@pytest.mark.parametrize('data', [
    {'success': False, 'response': '{}'}, {'status': 'running', 'response': '{}'},
    {'success': True, 'status': 'completed', 'response': 'not-json'}, {'response': '[]'}])
def test_workspace_rejects_failed_or_incomplete_invocation(settings, monkeypatch, data):
    atlas = AtlasMemory(replace(settings, **CONFIG, aae_workspace_id='workspace'))
    monkeypatch.setattr(requests, 'post', lambda *args, **kwargs: response(data))
    with pytest.raises(RemoteError):
        atlas.invoke({'kind': 'ask', 'question': '测试'})


def test_answer_sync_only_sends_confirmed_reply_with_receipt(manual):
    c, worker, log = manual
    question = c.app.state.feedback.create({
        'question': '要优先提醒吗？', 'options': ['是', '否'], 'context': '尚未确认的推断'})
    qid = question['id']
    body = {'action': 'answer', 'option': '是', 'text': '请提前一天'}
    assert c.post(f'/api/questions/{qid}/response', json=body).status_code == 200
    worker._enqueue(worker.inbox.get_nowait(), 'answer', qid)
    assert worker.process_one() and worker.sync_one() and not worker.sync_one()
    assert [op for op, _ in log] == ['aae-recall', 'answer', 'aae-add', 'aae-add']
    assert log[1][1]['feedback'] == {'question': question['question'], 'answer': '是 · 请提前一天'}
    turns = [data for op, data in log if op == 'aae-add']
    assert [(row['role'], row['content'], row['idempotency_key']) for row in turns] == [
        ('user', '问题：要优先提醒吗？\n我的回答：是 · 请提前一天', 'answer:' + qid),
        ('assistant', '已收录。', 'answer:' + qid + ':receipt')]
    assert all(row['session_id'] == qid and row['metadata'] == {'question_id': qid} for row in turns)


@pytest.mark.parametrize('kind', ['day', 'week'])
def test_shared_contract_for_background_model_calls(manual, kind):
    _, worker, log = manual
    packet = {'kind': kind, 'notes': []}
    assert worker.copilot.run(packet) == structured_result(packet)
    assert log == [(kind, packet)]


@pytest.mark.integration
def test_mongo_one_claim_and_one_confirmation_under_contention(settings, real_db, monkeypatch):
    log = []
    setup_providers(monkeypatch, log)
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    with TestClient(create_app(replace(settings, **CONFIG), real_db), headers=OWNER) as c:
        worker = c.app.state.recommendations
        doc = create(c)
        worker.reconcile()
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sum(pool.map(lambda _: worker.process_one(), range(4))) == 1
        choices = c.get(path(doc)).json()['recommendations']

        def accept(i):
            return c.post(path(doc) + '/accept', json={
                'baseVersionId': doc['versionId'], 'recommendationId': choices[i % 2]['id']})

        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(accept, range(4)))
        assert sorted(r.status_code for r in responses) == [200, 201, 409, 409]
        assert real_db.documents.count_documents({}) == 2
        assert real_db.documents.count_documents({'status': 'active'}) == 1
        assert sum(op == 'note' for op, _ in log) == 1


def test_project_tool_roundtrip_on_real_worker_path(manual, monkeypatch):
    c, worker, log = manual
    past = c.post('/api/ingest', json={'content': '之前的迁移记录'}).json()['document']
    c.post('/api/copilot/projects', json={'versionId': past['versionId'], 'project': '家庭迁移'}).raise_for_status()
    [project] = c.get('/api/copilot').json()['projects']
    url = '/api/copilot/projects/' + project['id']
    c.patch(url, json={'revision': 0, 'description': '家庭资料迁移', 'details': '仅限家庭照片'}).raise_for_status()
    doc = create(c, '准备迁移相册')
    post = requests.post
    calls = []

    def respond(url, **kwargs):
        if not url.endswith('/responses'):
            return post(url, **kwargs)
        body = kwargs['json']
        calls.append(body)
        assert body['store'] is False
        if 'tools' in body:
            [tool] = body['tools']
            assert tool['name'] == 'read_project_details' and tool['strict']
            assert body['tool_choice'] == 'required' and not body['parallel_tool_calls']
            request = json.loads(body['input'])
            assert request['projects'][0]['description'] == '家庭资料迁移'
            assert '仅限家庭照片' not in body['input'] and past['content'] not in body['input']
            return response({'status': 'completed', 'output': [{'type': 'function_call', 'name': tool['name'],
                             'arguments': json.dumps({'projectIds': [project['id']]}), 'call_id': 'read-1'}]})
        user, call, result = body['input']
        assert call['type'] == 'function_call' and result['type'] == 'function_call_output'
        assert call['call_id'] == result['call_id'] == 'read-1'
        [detail] = json.loads(result['output'])['projectDetails']
        assert detail['details'] == '仅限家庭照片' and 'details' in detail['lockedFields']
        assert [n['text'] for n in detail['notes']] == [past['content']]
        packet = json.loads(user['content'][0]['text'])
        assert [n['id'] for n in packet['notes']] == [doc['versionId']]
        record = {'name': '家庭迁移', 'description': '家庭备份', 'aliases': ['移相册'], 'status': 'active',
                  'details': '模型不能覆盖的内容', 'summary': '迁移准备中', 'sourceIds': [doc['versionId']]}
        return generated(structured_result(packet) | {'projects': [record]})

    monkeypatch.setattr(requests, 'post', respond)
    run(worker)
    assert len(calls) == 2
    current = c.get(url).json()['project']
    assert current['details'] == '仅限家庭照片' and current['summary'] == '迁移准备中'
    assert current['aliases'] == ['移相册']
    assert {s['versionId'] for s in current['sources']} == {doc['versionId'], past['versionId']}


def test_image_retry_keeps_completed_pictures_and_ignores_other_files(manual, monkeypatch):
    c, worker, log = manual
    photos = [upload(c, png(), f'{i}.png', 'image/png') for i in range(2)]
    other = upload(c, b'private file data', 'private.txt', 'text/plain')
    doc = create(c, '手写补充', [p['id'] for p in [photos[0], other, photos[1]]])
    describe = Mock(side_effect=['左侧图表', RemoteError('稍后再试'), '右侧图表'])
    monkeypatch.setattr(worker.model, 'describe', describe)
    run(worker)
    assert c.get(path(doc)).json()['state'] == 'retrying'
    worker.jobs.update_one({'_id': doc['versionId']}, {'$set': {'dueAt': utcnow()}})
    assert worker.process_one() and describe.call_count == 3
    for call in describe.call_args_list:
        parts, text = call.args
        assert len(parts) == 1 and parts[0]['type'] == 'input_image' and text == '手写补充'
    note = next(packet['notes'][0] for name, packet in log if name == 'note')
    assert note['text'] == '手写补充' and note['imageText'] == '左侧图表\n右侧图表'
    assert 'private' not in str(note)
    assert worker.sync_one()
    assert any('右侧图表' in str(packet) for name, packet in log if name == 'aae-add')
    assert worker.db.llm_usage.find_one() is None
