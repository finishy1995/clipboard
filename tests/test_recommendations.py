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
from app.services.memory_providers import AtlasMemory, Mem0, RemoteError
from app.services.recommendation_model import RecommendationModel
from app.services.recommendations import Recommendations
from conftest import upload

CONFIG = dict(api_token_hashes=_token_hashes('test-owner'), assistant_token_hashes=_token_hashes('test-helper'),
              openai_api_key='fixture-openai', aae_project_id='project', aae_service_account_token='fixture-aae',
              memory_user_id='owner-1')
OWNER = {'Authorization': 'Bearer test-owner'}
WEB = {'X-Memory-Client': 'web'}
CHOICES = [{'template': 'note', 'content': '整理稿一'}, {'template': 'idea', 'content': '整理稿二'}]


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


def setup_providers(monkeypatch, log, *, local_mem0=False):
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
        assert data['model'] == 'gpt-6.2-sol' and data['reasoning'] == {'effort': 'high'}
        assert data['store'] is False and data['text']['format']['strict']
        parts = data['input'][0]['content']
        if data['text']['format']['name'] == 'image_description':
            assert all(p['image_url'].startswith('data:image/jpeg;base64,') for p in parts)
            log.append(('vision', len(parts)))
            return generated({'description': '车票 G1234'})
        log.append(('recommend', json.loads(parts[0]['text'])))
        assert data['text']['format']['schema']['properties']['recommendations']['maxItems'] == 3
        return generated({'recommendations': CHOICES})

    def recall(self, query):
        log.append(('mem0-recall', query))
        return [{'memory': '同一份记忆'}, {'memory': '本地参考'},
                {'memory': '别人的记忆', 'user_id': 'other'}]

    def add(self, doc, content):
        log.append(('mem0-add', content))

    monkeypatch.setattr(requests, 'post', post)
    if not local_mem0:
        monkeypatch.setattr(Mem0, 'recall', recall)
        monkeypatch.setattr(Mem0, 'add', add)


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
    assert [op for op, _ in log] == ['vision', 'aae-recall', 'mem0-recall', 'aae-add', 'mem0-add', 'recommend']
    assert log[0][1] == 1
    assert '车次' in log[1][1] and 'G1234' in log[1][1]
    assert log[3][1]['content'] == log[4][1] == log[1][1]
    assert log[3][1]['idempotency_key'] == root
    assert log[-1][1]['相关历史记忆'] == ['同一份记忆', '旧约定', '本地参考']
    assert all(v not in str(log) for v in ('private.pdf', '敏感图片名', 'unrelated contents', '整理稿一'))
    assert not worker.process_one()
    result = c.get(url)
    assert result.headers['cache-control'] == 'no-store'
    assert '本地参考' not in result.text
    items = result.json()['recommendations']
    assert [item['content'] for item in items] == ['整理稿一', '整理稿二']
    assert c.get('/api/documents', params={'q': '整理稿一'}).json()['documents'] == []
    assert worker.db.document_analysis.count_documents({}) == 0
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
    assert log[-1] == ('mem0-add', '整理稿二')
    assert sum(op == 'recommend' for op, _ in log) == 1
    assert c.get(url).json()['state'] == 'remembered'
    restored = c.post(f'/api/documents/{root}/versions/{root}/restore', json={'baseVersionId': new['versionId']})
    assert restored.json()['document']['content'] == '车次'
    assert c.post(accept, json=body).status_code == 409
    assert worker.db.documents.count_documents({}) == 3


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
    assert sum(op == 'recommend' for op, _ in log) == 3


def test_recall_excludes_the_same_record_superseded_and_nonmanual_sources(manual, monkeypatch):
    c, worker, log = manual
    first = create(c)
    old = create(c, '准备修改', key='older-source')
    new = c.post(f"/api/documents/{old['id']}/versions", headers=WEB,
                 json={'content': '修正', 'baseVersionId': old['id']}).json()['document']
    external = c.post('/api/ingest', json={'content': '外部数据'}).json()['document']
    keep = create(c, '另一条记忆', key='newer-source')
    rows = [{'memory': doc['content'], 'metadata': {'version_id': doc['versionId'], 'document_id': doc['id']}}
            for doc in (first, old, external, new, keep)]
    monkeypatch.setattr(worker.mem0, 'recall', lambda query: rows)
    worker._enqueue(first['id'])
    assert worker.process_one()
    assert log[-1][1]['相关历史记忆'] == ['同一份记忆', '旧约定', '修正', '另一条记忆']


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
    for method, suffix in [('GET', ''), ('POST', '/retry'), ('POST', '/accept')]:
        assert c.request(method, url + suffix, headers={'Authorization': 'Bearer test-helper'}).status_code == 403
        assert c.request(method, url + suffix, headers={'Authorization': ''}).status_code == 401
    assert not post.called
    monkeypatch.setenv('OPENAI_API_KEY', '  fixture-openai  ')
    monkeypatch.setenv('AAE_SERVICE_ACCOUNT_TOKEN', 'fixture-aae')
    monkeypatch.setenv('API_TOKENS', 'test-owner')
    settings = Settings.from_env()
    assert settings.openai_api_key == 'fixture-openai'
    assert 'fixture-openai' not in repr(settings) and 'fixture-aae' not in repr(settings)


def test_retry_recovers_expired_lease_and_partial_import(manual, monkeypatch):
    c, worker, log = manual
    doc = create(c)
    worker.reconcile()
    job = {'_id': doc['id']}
    worker.jobs.update_one(job, {'$set': {'state': 'running', 'lease': 'lost', 'dueAt': utcnow() - timedelta(seconds=1)}})
    with monkeypatch.context() as patch:
        patch.setattr(worker.mem0, 'add', Mock(side_effect=OSError('private error')))
        assert worker.process_one()
        assert not worker.process_one()
        assert c.get(path(doc)).json()['state'] == 'retrying'
        assert 'private error' not in str(worker.jobs.find_one(job))
    worker.jobs.update_one(job, {'$set': {'dueAt': utcnow()}})
    assert worker.process_one()
    assert c.get(path(doc)).json()['state'] == 'ready'
    assert sum(op == 'aae-add' for op, _ in log) == sum(op == 'aae-recall' for op, _ in log) == 1
    assert 'context' not in worker.jobs.find_one(job)


def test_broken_recall_does_not_silently_generate_and_owner_can_retry(manual, monkeypatch):
    c, worker, log = manual
    doc = create(c)
    url = path(doc)
    with monkeypatch.context() as patch:
        patch.setattr(requests, 'post', lambda *a, **kw: response({'error': 'sensitive'}, 401))
        run(worker)
        failure = c.get(url)
        assert failure.json()['state'] == 'failed' and 'sensitive' not in failure.text
        assert not log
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
    assert sum(op == 'recommend' for op, _ in log) == 1


def test_real_worker_does_not_block_or_publish_after_edit(settings, db, monkeypatch):
    log, started, release = [], threading.Event(), threading.Event()
    setup_providers(monkeypatch, log)
    original = RecommendationModel.recommend

    def slow(self, text, *args):
        if text == '第一版':
            started.set()
            assert release.wait(5)
        return original(self, text, *args)

    monkeypatch.setattr(RecommendationModel, 'recommend', slow)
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
        result = c.get(path(doc)).json()
        assert result['versionId'] == new['versionId'] and result['state'] == 'ready'
        assert db.documents.count_documents({'rootId': doc['id']}) == 2


@pytest.mark.parametrize('items', [CHOICES * 2, [None], [{'template': 'bad', 'content': 'abc'}],
                                   [{'template': 'code', 'content': '  '}], [{'template': 'note', 'content': '字' * 15}]])
def test_invalid_output_is_not_published(monkeypatch, items):
    model = RecommendationModel('fixture', 20)
    monkeypatch.setattr(model, '_generate', lambda *args: {'recommendations': items})
    with pytest.raises(RemoteError):
        model.recommend('原文', '', [])


def test_duplicate_or_unchanged_outputs_omitted(monkeypatch):
    model = RecommendationModel('fixture', 128)
    monkeypatch.setattr(model, '_generate', lambda *args: {'recommendations': [
        *CHOICES, {'template': 'code', 'content': '整理稿二'}]})
    assert len(model.recommend('整理稿一', '', [])) == 1


def test_aae_oauth_refresh_does_not_send_secrets_to_model(settings, monkeypatch):
    atlas = AtlasMemory(replace(settings, aae_project_id='project', aae_client_id='id', aae_client_secret='value'))
    post = Mock(side_effect=[response({'access_token': 'access', 'expires_in': 1200}),
                             response({'selected_memories': []}), response({'acknowledged': True})])
    monkeypatch.setattr(requests, 'post', post)
    assert atlas.recall('记录') == []
    atlas.add({'_id': 'version', 'rootId': 'record', 'version': 1}, '这是原文')
    assert post.call_args_list[0].kwargs['auth'] == ('id', 'value')
    assert post.call_args_list[1].kwargs['headers']['Authorization'] == 'Bearer access'
    assert post.call_count == 3


@pytest.fixture
def local_directory(tmp_path, monkeypatch):
    directory = tmp_path / 'mem0'
    monkeypatch.setenv('MEM0_DIR', str(directory))
    monkeypatch.setenv('MEM0_TELEMETRY', 'false')
    from mem0.embeddings.openai import OpenAIEmbedding

    monkeypatch.setattr(OpenAIEmbedding, 'embed', lambda *args, **kwargs: [1.] + [0.] * 1535)
    return directory


def test_embedded_mem0_persists_and_replays_without_network(local_directory, settings):
    directory = local_directory
    cfg = replace(settings, mem0_dir=directory, **CONFIG)
    doc = {'_id': 'version', 'rootId': 'root', 'version': 1}
    for _ in range(2):
        local = Mem0(cfg)
        try:
            local.add(doc, '测试' * 1000)
            rows = local.recall('测试')
            assert len(rows) == 2 and {row['metadata']['part'] for row in rows} == {0, 1}
            assert all(row['metadata']['version_id'] == doc['_id'] for row in rows)
            local.user = 'another-owner'
            assert not local.recall('测试')
        finally:
            local.close()
    assert (directory / 'history.sqlite').is_file()


def test_restart_after_setup_recalls_only_the_accepted_version(local_directory, settings, db, monkeypatch):
    log = []
    setup_providers(monkeypatch, log, local_mem0=True)
    config = replace(settings, mem0_dir=local_directory, **CONFIG)
    with TestClient(create_app(replace(config, aae_project_id=''), db), headers=OWNER) as c:
        doc = create(c)
        assert c.get(path(doc)).json()['state'] == 'unconfigured' and not log

    def await_result(c, doc, state):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            result = c.get(path(doc)).json()
            if result['state'] == state:
                return result
            time.sleep(.03)
        pytest.fail(f'等待 {state} 超时，实际状态为 {result["state"]}')

    with TestClient(create_app(config, db), headers=OWNER) as c:
        first = await_result(c, doc, 'ready')
        selected = first['recommendations'][0]['id']
        assert c.post(path(doc) + '/accept', json={'baseVersionId': doc['id'],
                                                   'recommendationId': selected}).status_code == 201
        await_result(c, doc, 'remembered')
        next_doc = create(c, '相关的另一条记录', key='new-record-2')
        await_result(c, next_doc, 'ready')
        assert log[-1][1]['相关历史记忆'] == ['同一份记忆', '旧约定', '整理稿一']
        assert '整理稿二' not in str(log)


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
        assert sum(op == 'recommend' for op, _ in log) == 1
