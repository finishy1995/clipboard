"""Offline contract and recovery tests for the owner's assistant and its worker."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pymongo.errors import AutoReconnect

from app.config import _token_hashes
from app.services.memory_providers import RemoteError
from app.services.recommendations import Recommendations
from test_analysis import ASSISTANT, OWNER, analysis_path, create, put_analysis

HOME = '/api/copilot'
ASK = HOME + '/ask'
PROJECTS = HOME + '/projects'
TASKS = HOME + '/tasks/'
KEY = {'Idempotency-Key': 'test-copilot-01'}
MONDAY = datetime(2027, 1, 3, 18, 30, tzinfo=timezone.utc)  # 02:30 Monday in Shanghai
OBSERVATION = {'key': 'delivery-habit', 'context': '交付前', 'value': '习惯先确认范围'}
ANALYSIS = {'tags': ['交付'], 'aliases': ['范围'], 'description': '确认交付范围'}


@pytest.fixture
def assistant(make_client, monkeypatch):
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    monkeypatch.setattr('requests.post', lambda *a, **kw: pytest.fail('不允许联网'))
    now = Mock(return_value=MONDAY - timedelta(minutes=1))
    for module in ('copilot', 'recommendations', 'assistant_state', 'ingest'):
        monkeypatch.setattr(f'app.services.{module}.utcnow', now)
    c = make_client(api_token_hashes=_token_hashes('test-owner'),
                    assistant_token_hashes=_token_hashes('test-assistant'),
                    openai_api_key='fixture', aae_service_account_token='fixture',
                    aae_project_id='fixture', aae_workspace_id='offline')
    c.headers.update(OWNER)
    state = c.app.state
    provider = state.copilot.aae
    run, recall, remember = Mock(), Mock(return_value=[]), Mock()
    select = Mock(side_effect=lambda data: {'projectIds': [p['id'] for p in data['projects'][:data['projectLimit']]]})
    monkeypatch.setattr(provider, 'invoke', lambda data: (select if data.get('selectProjects') else run)(deepcopy(data)))
    monkeypatch.setattr(provider, 'recall', recall)
    monkeypatch.setattr(provider, 'remember', remember)
    return SimpleNamespace(client=c, worker=state.recommendations, now=now, run=run, select=select,
                           recall=recall, remember=remember)


def plan(**overrides):
    return {'summary': '确认交付范围', 'suggestions': ['发出清单'], 'sourceIds': [], 'questions': [],
            'projects': [], 'tasks': [], 'observations': [], 'resolved': []} | overrides


def question(c, text, *docs):
    response = c.post('/api/assistant/questions', headers=ASSISTANT, json={
        'question': text, 'options': ['是', '否'], 'sourceIds': [d['versionId'] for d in docs],
        'context': '项目交付'})
    assert response.status_code == 200, response.text
    return response.json()['question']['id']


def edit(c, doc):
    response = c.post(f"/api/documents/{doc['id']}/versions", json={
        'baseVersionId': doc['versionId'], 'content': '更正后的内容'})
    assert response.status_code == 201, response.text
    return response.json()['document']


def test_owner_only_and_disabled_state(make_client):
    c = make_client(api_token_hashes=_token_hashes('test-owner'),
                    assistant_token_hashes=_token_hashes('test-assistant'))
    for method, path in [('GET', HOME), ('POST', ASK), ('POST', PROJECTS), ('POST', TASKS + 'any')]:
        assert c.request(method, path).status_code == 401
        assert c.request(method, path, headers=ASSISTANT).status_code == 403
    response = c.get(HOME, headers=OWNER)
    assert response.headers['cache-control'] == 'no-store'
    assert response.json()['enabled'] is False
    assert c.post(ASK, json={'question': '你好'}, headers=OWNER | KEY).status_code == 503


def test_followup_provenance_and_idempotent_retry(assistant):
    c = assistant.client
    doc = create(c, '项目代号 QZM，需要准备迁移报告', captured='2026-08-09T12:00:00+08:00')
    for i in range(9):
        create(c, f'其他记录 {i}')
    reply = {'answer': '准备迁移报告', 'searches': [], 'sourceIds': [doc['versionId']]}
    assistant.run.side_effect = [{'searches': ['QZM']}, reply, reply]
    body = {'question': '代号是什么？'}
    assert c.post(ASK, json=body).status_code == 400
    response = c.post(ASK, json=body, headers=KEY)
    assert response.status_code == 200, response.text
    assert response.headers['cache-control'] == 'no-store'
    msg = response.json()['message']
    assert msg['answer'] == reply['answer']
    assert msg['sources'] == [{'documentId': doc['id'], 'versionId': doc['versionId'],
                               'excerpt': doc['content'], 'capturedAt': doc['capturedAt']}]
    first, second = [call.args[0] for call in assistant.run.call_args_list]
    assert first['extended'] is False and second['extended'] is True
    assert doc['versionId'] not in {n['id'] for n in first['notes']}
    assert doc['versionId'] in {n['id'] for n in second['notes']}
    assert c.post(ASK, json=body, headers=KEY).json() == response.json()
    followup = {'question': '还要做什么？', 'threadId': msg['threadId']}
    assert c.post(ASK, json=followup, headers=KEY).status_code == 409
    another = {'Idempotency-Key': 'test-followup'}
    assert c.post(ASK, json=followup | {'threadId': 'missing'}, headers=another).status_code == 404
    assistant.now.return_value += timedelta(seconds=1)
    next_msg = c.post(ASK, json=followup, headers=another).json()['message']
    assert next_msg['threadId'] == msg['threadId']
    assert assistant.run.call_count == 3
    last = assistant.run.call_args.args[0]
    assert last['history'] == [body | {'answer': msg['answer']}]
    assert doc['versionId'] in {n['id'] for n in last['notes']}
    assert c.get(HOME).json()['messages'] == [msg, next_msg]
    edit(c, doc)
    assert all(not row['sources'] for row in c.get(HOME).json()['messages'])


@pytest.mark.parametrize('failure', ['fabricated', 'not-shown', 'superseded', 'repeat-search'])
def test_rejects_unverifiable_replies_without_creating_a_turn(assistant, failure):
    c = assistant.client
    doc = create(c, '候选来源', captured='2026-01-01T00:00:00Z')
    if failure == 'not-shown':
        for i in range(10):
            create(c, f'新记录 {i}')

    def reply(packet):
        if failure == 'superseded':
            edit(c, doc)
        return {'answer': '未核实的结果', 'sourceIds': ['missing' if failure == 'fabricated' else doc['versionId']],
                'searches': ['重复搜索'] if failure == 'repeat-search' else []}

    assistant.run.side_effect = reply
    response = c.post(ASK, headers=KEY, json={'question': '现在做什么？'})
    assert response.status_code == 502 and '未核实' not in response.text
    assert c.get(HOME).json()['messages'] == []
    assert assistant.run.call_count == (2 if failure == 'repeat-search' else 1)


def test_memory_outage_keeps_local_sources_and_schedule_available(assistant):
    c = assistant.client
    doc = create(c, '原定周五交付')
    target = {'precision': 'day', 'value': '2027-01-05'}
    assert c.put(f"/api/documents/{doc['id']}/target-time", headers=ASSISTANT, json={
        'versionId': doc['versionId'], 'targetTime': target}).status_code == 200
    assistant.recall.side_effect = RemoteError('模拟连接错误')
    assistant.run.return_value = {'answer': '核对交付时间', 'searches': [], 'sourceIds': [doc['versionId']]}
    for i in range(2):
        response = c.post(ASK, headers={'Idempotency-Key': f'outage-{i}'}, json={'question': '本周还有什么？'})
        assert response.status_code == 200 and response.json()['message']['sources'][0]['excerpt'] == doc['content']
    assistant.recall.assert_called_once()
    assert assistant.run.call_args.args[0]['schedule'][0]['target'] == target['value']
    assert c.get(HOME).json()['message']


def test_daily_weekly_windows_revisit_analyzed_notes_and_cancel_obsolete_questions(assistant, db):
    c, worker = assistant.client, assistant.worker
    first = create(c, '周一', captured='2026-12-27T16:00:00Z')
    last = create(c, '周日，我负责交付验收', captured='2027-01-03T15:59:59Z')
    create(c, '下周一', captured='2027-01-03T16:00:00Z')
    old = create(c, '旧笔记', captured='2025-01-01T12:00:00Z')
    assistant.now.return_value = MONDAY - timedelta(hours=4)
    revised = edit(c, old)
    assert put_analysis(c, last, **ANALYSIS).status_code == 200
    qid = question(c, '已经交付了吗？', last)
    fact = {'key': 'delivery-role', 'context': '交付', 'value': '我负责交付验收'}
    assistant.run.return_value = plan(sourceIds=[last['versionId']], resolved=[qid], observations=[
        fact | {'id': '', 'sourceIds': [last['versionId']], 'topic': 'work'}])
    assistant.now.return_value = MONDAY - timedelta(seconds=1)
    worker.schedule()
    assert not worker.process_one()
    assistant.now.return_value = MONDAY
    worker.schedule()
    worker.schedule()
    assert worker.process_one() and worker.process_one()
    worker.schedule()
    assert not worker.process_one()
    packets = {p.args[0]['kind']: p.args[0] for p in assistant.run.call_args_list if p.args[0]['stage'] != 'brief'}
    assert packets['day']['period'] == '2027-01-03'
    assert packets['week']['period'] == '2026-12-28'
    day_ids = {last['versionId'], revised['versionId']}
    assert {n['id'] for n in packets['day']['notes']} == day_ids
    assert not packets['week']['notes']
    assert packets['week']['reviews'] == [{'kind': 'day', 'date': '2027-01-03', 'summary': '确认交付范围',
                                            'suggestions': ['发出清单'], 'sourceIds': [last['versionId']]}]
    assert first['versionId'] not in str(packets['week'])
    reviews = c.get(HOME).json()['reviews']
    assert [r['kind'] for r in reviews] == ['day', 'week']
    assert all(r['sources'][0]['versionId'] == last['versionId'] and r['suggestions'] == ['发出清单'] for r in reviews)
    assert db.analysis_runs.count_documents({'ok': True}) == 2
    assert not c.get('/api/questions').json()['questions']
    assert question(c, '已经交付了吗?', last) == qid
    assert db.assistant_questions.find_one({'_id': qid})['status'] == 'resolved'
    assert db.profile_items.count_documents({'status': 'confirmed'}) == 1
    assert c.get('/api/assistant/profile', headers=ASSISTANT).json()['evidence'][0]['observations'] == [fact]
    [item] = c.get('/api/profile').json()['items']
    assert item['sources'][0]['versionId'] == last['versionId'] and item['origin'] == 'day'


def test_period_checkpoint_survives_interruption_without_repeating_the_model(assistant, db, monkeypatch):
    c, worker = assistant.client, assistant.worker
    doc = create(c, '安排回访', captured='2027-01-04T03:00:00+08:00')
    assistant.now.return_value = MONDAY + timedelta(days=1)
    assistant.run.return_value = plan(sourceIds=[doc['versionId']], tools={'ask_user': [
        {'question': '需要提醒吗？', 'context': '', 'options': [], 'sourceIds': [doc['versionId']]}]})
    worker.schedule()
    with monkeypatch.context() as patch:
        patch.setattr(db.assistant_reviews, 'update_one', Mock(side_effect=AutoReconnect()))
        with pytest.raises(AutoReconnect):
            worker.process_one()
    assert db.assistant_questions.count_documents({}) == 1
    assistant.now.return_value += timedelta(minutes=7)
    worker.schedule()
    assert worker.process_one() and not worker.process_one()
    assert [call.args[0]['stage'] for call in assistant.run.call_args_list] == ['records', 'brief']
    assert db.assistant_questions.count_documents({}) == 1
    assert c.get('/api/questions').json()['questions'][0]['options'] == ['需要', '不需要']
    assert len(c.get(HOME).json()['reviews']) == 1


def test_schedule_repairs_interrupted_week_and_backfills_missed_days(assistant, monkeypatch):
    worker = assistant.worker
    assistant.now.return_value = MONDAY
    enqueue = worker._enqueue

    def stop_at_week(version_id, kind, key):
        if kind == 'week':
            raise AutoReconnect()
        enqueue(version_id, kind, key)

    with monkeypatch.context() as patch:
        patch.setattr(worker, '_enqueue', stop_at_week)
        with pytest.raises(AutoReconnect):
            worker.schedule()
    assistant.now.return_value += timedelta(days=16)
    for _ in range(4):
        worker.schedule()
    assert worker.jobs.count_documents({'kind': 'day'}) == 17
    assert set(worker.jobs.distinct('key', {'kind': 'week'})) == {'2026-12-28', '2027-01-04', '2027-01-11'}


def test_unknown_question_reference_retries_review_without_partial_writes(assistant, db):
    c, worker = assistant.client, assistant.worker
    doc = create(c, '安排回访', captured='2027-01-04T10:00:00+08:00')
    assistant.now.return_value = MONDAY + timedelta(days=1)
    ids = [doc['versionId']]
    valid = plan(sourceIds=ids, projects=[{'name': '回访', 'summary': '计划中', 'sourceIds': ids}])
    bad_question = {'question': '确认时间吗？', 'context': '', 'options': [], 'sourceIds': ['unseen']}
    assistant.run.side_effect = [valid, valid | {'tools': {'ask_user': [bad_question]}},
                                 valid | {'tools': {'ask_user': [bad_question | {'sourceIds': ids}]}}]
    worker.schedule()
    assert worker.process_one() and not worker.process_one()
    assert db.analysis_runs.count_documents({'ok': False}) == 1
    for collection in (db.assistant_reviews, db.assistant_labels, db.assistant_questions):
        assert collection.count_documents({}) == 0
    assistant.now.return_value += timedelta(minutes=1)
    assert worker.process_one()
    home = c.get(HOME).json()
    assert len(home['reviews']) == db.assistant_questions.count_documents({}) == 1
    assert not home['projects']  # A daily result cannot directly reclassify notes.
    assert [x.args[0]['stage'] for x in assistant.run.call_args_list] == ['records', 'brief', 'brief']
    assert 'reviewStages' not in worker.jobs.find_one({'kind': 'day'})


def test_manual_corrections_survive_new_inference_and_reject_old_sources(assistant, db):
    c, worker = assistant.client, assistant.worker
    doc = create(c, '确认交付范围', captured='2027-01-03T12:00:00+08:00')
    ids = [doc['versionId']]
    task = {'id': '', 'title': '准备报告', 'reason': '客户需要', 'project': '测试', 'status': 'open', 'sourceIds': ids}
    result = plan(sourceIds=ids, projects=[{'name': '测试', 'summary': '讨论中', 'sourceIds': ids}], tasks=[task])
    worker.copilot.state.apply(result, 'note', assistant.now())
    assistant.run.return_value = result
    assistant.now.return_value = MONDAY
    worker.schedule()
    assert worker.process_one()
    home = c.get(HOME).json()
    [item] = home['tasks']
    assert item['sources'] == home['projects'][0]['sources']
    assert item['sources'][0]['versionId'] == ids[0]
    path = TASKS + item['id']
    assert c.post(path, json={'status': 'invalid'}).status_code == 400
    assert c.post(TASKS + 'missing', json={'status': 'open'}).status_code == 404
    assert c.post(path, json={'status': 'paused'}).json()['task']['status'] == 'paused'
    manual = {'versionId': ids[0], 'project': '上线准备'}
    assert c.post(PROJECTS, json=manual).json() == {'project': '上线准备'}
    assistant.now.return_value += timedelta(minutes=1)
    assistant.run.return_value = result | {'tasks': [task | {'id': item['id'], 'status': 'done'}]}
    assert worker.process_one() and not worker.process_one()
    home = c.get(HOME).json()
    assert len(home['reviews']) == 2
    [current] = home['tasks']
    assert current['status'] == 'paused'
    assert current['project'] == manual['project']
    by_name = {p['name']: p for p in home['projects']}
    assert by_name[manual['project']]['sources'] == current['sources']
    assert by_name['测试']['sources'] == [] and not by_name['测试']['summary']
    assert db.assistant_labels.find_one({'_id': ids[0]})['project'] == manual['project']
    assert c.post(PROJECTS, json=manual | {'project': ''}).json() == {'project': ''}
    edit(c, doc)
    assert c.post(PROJECTS, json=manual).status_code == 409
    assert not c.get(HOME).json()['tasks']
    assert db.documents.find_one({'_id': ids[0]})['content'] == doc['content']


@pytest.mark.parametrize('scope', ['none', 'single', 'multi', 'multi-edited', 'stale'])
def test_answer_jobs_run_before_daily_schedule_and_only_correct_unambiguous_sources(assistant, db, scope):
    c, worker = assistant.client, assistant.worker
    first, second = create(c, '测试甲'), create(c, '测试乙')
    primary = question(c, '需要提醒吗？', first)
    extra = question(c, '给谁交付？', first)
    shared = question(c, '两个任务有关联吗？', first, second)
    general = question(c, '通常会核对范围吗？')
    assert shared == question(c, '两个任务有关联吗?', second, first)
    questions = {q['id']: q for q in c.get('/api/questions').json()['questions']}
    assert len(questions) == 4
    assert questions[general]['documentId'] is None
    assert [s['versionId'] for s in questions[shared]['sources']] == [first['versionId'], second['versionId']]
    if scope in ('stale', 'multi-edited'):
        edit(c, first)
    qid = {'none': general, 'single': primary, 'stale': primary, 'multi': shared, 'multi-edited': shared}[scope]
    answer = {'action': 'answer', 'option': '是', 'text': '交付前先确认范围'}
    assert c.post(f'/api/questions/{qid}/response', json=answer).status_code == 200
    assert worker.inbox.get_nowait() == 'answer:' + qid
    assistant.run.return_value = plan(analysis=ANALYSIS, observations=[OBSERVATION])
    worker.schedule()  # Recover even if the immediate notification was lost.
    assert worker.process_one()
    worker.schedule()
    assert not worker.process_one()
    packet = assistant.run.call_args.args[0]
    assert packet['kind'] == 'answer' and packet['feedback']['answer'] == '是 · 交付前先确认范围'
    if scope in ('stale', 'multi-edited'):
        assert first['versionId'] not in {n['id'] for n in packet['notes']}
    assert db.document_analysis.count_documents({}) == (1 if scope == 'single' else 0)
    if scope == 'single':
        assert c.get(analysis_path(first)).json()['analysis']['tags'] == ANALYSIS['tags']
    assert db.assistant_questions.find_one({'_id': extra})['status'] == 'pending'
    assert c.get('/api/assistant/profile', headers=ASSISTANT).json()['evidence'][0]['observations'] == [OBSERVATION]
    assert worker.sync_one() and not worker.sync_one()
    assistant.remember.assert_called_once()
    assert packet['feedback']['answer'] in assistant.remember.call_args.args[2]


def test_nightly_indexes_api_and_restored_versions_without_memory_or_overwriting_targets(assistant, db):
    c, worker = assistant.client, assistant.worker
    assistant.now.return_value = MONDAY - timedelta(hours=4)
    original = create(c, '还原原始任务')
    newer = edit(c, original)
    restored = c.post(f"/api/documents/{original['id']}/versions/{original['versionId']}/restore",
                      json={'baseVersionId': newer['versionId']}).json()['document']
    api = create(c, '单独上传的任务', captured='2026-02-22T08:00:00+08:00')
    target = {'precision': 'day', 'value': '2027-01-08'}
    assert c.put(f"/api/documents/{api['id']}/target-time", headers=ASSISTANT, json={
        'versionId': api['versionId'], 'targetTime': target}).is_success
    assistant.now.return_value = MONDAY
    worker.schedule()
    worker.reconcile()
    worker.reconcile()
    assert set(worker.jobs.distinct('key', {'kind': 'index'})) == {api['versionId'], restored['versionId']}
    assistant.run.side_effect = lambda p: plan(analysis=ANALYSIS, recommendations=[], targetTime=None)
    for _ in range(4):
        assert worker.process_one()
    assert not worker.process_one() and not worker.sync_one()
    assert db.document_analysis.count_documents({}) == 2
    assert db.document_target_times.find_one({'_id': api['versionId']})['targetTime'] == target
    assert not db.document_analysis.find_one({'_id': original['versionId']})
    assistant.remember.assert_not_called()


def test_next_step_can_cite_old_task_and_keep_correct_project_case(assistant):
    c = assistant.client
    original = create(c, '只有十分钟也能完成的事情', captured='2026-01-01T09:00:00+08:00')
    ids = [original['versionId']]
    c.post('/api/projects', headers=KEY, json={'name': 'Atlas', 'keywords': ['测试']}).raise_for_status()
    state = c.app.state.copilot.state
    state.apply(plan(projects=[{'name': 'atlas', 'sourceIds': ids, 'summary': '准备中'}],
                     tasks=[{'id': '', 'title': '复核订单', 'reason': '要交付', 'sourceIds': ids,
                             'project': 'Atlas', 'status': 'open'}]), 'day', assistant.now())
    for i in range(10):
        create(c, f'新的记事 {i}')
    projects = c.get(HOME).json()['projects']
    assert len(projects) == 1 and projects[0]['name'] == 'Atlas' and projects[0]['summary'] == '准备中'
    assert c.get('/api/documents', params={'q': 'Atlas'}).json()['documents'][0]['versionId'] == ids[0]
    assistant.run.side_effect = [{'searches': ['找不到的内容']},
                                 {'answer': '先复核订单', 'sourceIds': ids, 'searches': []}]
    response = c.post(ASK, headers=KEY, json={'question': '现在做什么？'})
    assert response.json()['message']['sources'][0]['versionId'] == ids[0]


def test_project_decisions_and_review_hints_follow_active_versions(assistant, db):
    c = assistant.client
    original = create(c, '测试备忘')
    project = c.post('/api/projects', headers=KEY, json={'name': '归档', 'keywords': ['备忘']}).json()['project']
    row = {'documentId': original['id'], 'versionId': original['versionId'], 'kind': 'paused',
           'reason': '暂时缺货', 'nextStep': '等待库存'}
    c.post(f"/api/projects/{project['id']}/entries", headers=KEY, json=row).raise_for_status()
    db.assistant_reviews.insert_one({'kind': 'day', 'date': '2027-01-02', 'sourceIds': [original['versionId']],
                                      'summary': '复查物料', 'suggestions': []})
    assistant.run.return_value = {'answer': '待核实', 'sourceIds': [], 'searches': []}
    def ask(key):
        c.post(ASK, headers={'Idempotency-Key': key}, json={'question': '今天做什么？'}).raise_for_status()
        return ' '.join(assistant.run.call_args.args[0]['context'])

    before = ask('before-edit')
    assert '暂时缺货' in before and '复查物料' in before
    edit(c, original)
    after = ask('after-edit')
    assert '暂时缺货' not in after and '复查物料' not in after


@pytest.mark.integration
def test_real_mongo_migrates_questions_and_replays_concurrent_jobs(settings, real_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    conf = replace(settings, api_token_hashes=_token_hashes('test-owner'),
                   assistant_token_hashes=_token_hashes('test-assistant'))
    collection = real_db.assistant_questions
    collection.create_index('versionId', unique=True, name='question_version')
    with TestClient(create_app(conf, real_db), headers=OWNER) as c:
        doc = create(c, '老记录')
        first = question(c, '已经做好了吗？', doc)
        collection.update_one({'_id': first}, {'$unset': {'sourceIds': '', 'identity': ''}})
        assert c.post(f'/api/questions/{first}/response', json={'action': 'answer', 'text': '办好了'}).is_success
        collection.create_index('versionId', unique=True, name='question_version')
    with TestClient(create_app(conf, real_db), headers=OWNER) as c:
        assert 'question_version' not in collection.index_information()
        assert question(c, '已经做好了吗？', doc) == first
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: question(c, '需要跟进吗？', doc), range(8)))
        assert len(set(results)) == 1 and first not in results
        assert collection.count_documents({}) == 2
        assert collection.find_one({'_id': first})['answer']['text'] == '办好了'
        assert question(c, '以后怎么叫你？') != question(c, '还要补充什么？')
        state = c.app.state.copilot.state
        ids = [doc['versionId']]
        update = plan(projects=[{'name': 'Atlas', 'sourceIds': ids, 'summary': '完成'}],
                      tasks=[{'id': '', 'title': '检查结果', 'reason': '要交付', 'sourceIds': ids,
                              'project': 'Atlas', 'status': 'open'}])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: state.apply(update, 'day', MONDAY), range(8)))
        assert len(state.project_list()) == len(state.task_list()) == 1


def profile_row(name, *docs):
    return {'name': name, 'description': '为家人维护的笔记工具', 'aliases': ['手记'], 'status': 'active',
            'details': '只做家庭笔记，排除技术演示。', 'summary': '正在验证搜索',
            'sourceIds': [doc['versionId'] for doc in docs]}


def test_project_directory_is_complete_before_selective_tool_read_and_citation(assistant, db, monkeypatch):
    c = assistant.client
    home = c.app.state.copilot
    older = create(c, '已验收，编号 R-567', captured='2025-02-01T12:00:00Z')
    second = create(c, '另一个项目的原文', captured='2025-03-02T12:00:00Z')
    for i in range(10):
        create(c, f'最近记录 {i}')
    home.state.apply(plan(projects=[profile_row('私人手记', older),
                                    profile_row('手记演示', second) | {'details': '其他项目的详细信息'}]),
                     'day', assistant.now())
    target = db.review_projects.find_one({'name': '私人手记'})['_id']
    for i in range(85):
        home.state.reviews.create_project({'name': f'项目 {i}', 'keywords': [f'关键字 {i}']}, f'project-{i}')
    assert len(c.get(HOME).json()['projects']) == 87
    fetch = Mock(wraps=home.state.projects.detail)
    monkeypatch.setattr(home.state.projects, 'detail', fetch)

    def choose(request):
        fetch.assert_not_called()
        assert len(request['projects']) == 87
        assert all(set(p) == {'id', 'name', 'description', 'aliases', 'status'} and p['description']
                   for p in request['projects'])
        assert '其他项目的详细信息' not in str(request) and 'R-567' not in str(request)
        assert 'projectDetails' not in request
        return {'projectIds': [target, target]}

    assistant.select.side_effect = choose
    assistant.run.side_effect = [{'searches': ['补充资料']},
                                 {'answer': 'R-567', 'searches': [], 'sourceIds': [older['versionId']]}]
    reply = c.post(ASK, json={'question': '私人手记的验收编号？'}, headers=KEY)
    assert reply.status_code == 200, reply.text
    assert reply.json()['message']['sources'][0]['excerpt'] == older['content']
    assistant.select.assert_called_once()
    fetch.assert_called_once_with(target)
    for call in assistant.run.call_args_list:
        packet = call.args[0]
        assert '其他项目的详细信息' not in str(packet)
        assert older['versionId'] not in {note['id'] for note in packet['notes']}
        [profile] = packet['projectDetails']
        assert profile['id'] == target and profile['details'] == '只做家庭笔记，排除技术演示。'
        assert [n['id'] for n in profile['notes']] == [older['versionId']]


def test_unknown_and_oversized_project_requests_rejected_before_lookup(assistant, monkeypatch):
    cp = assistant.client.app.state.copilot
    projects = [cp.state.reviews.create_project({'name': str(i), 'keywords': [str(i)]}, f'project-{i}')['project']
                for i in range(5)]
    request = cp.packet('note', [{'text': '今天', 'id': 'v1', 'capturedAt': '2026-01-01'}], [])
    fetch = Mock(side_effect=AssertionError('不可读取无效请求'))
    monkeypatch.setattr(cp.state.projects, 'detail', fetch)
    for args in [{'projectIds': ['missing']}, {'projectIds': [p['id'] for p in projects]},
                 {'projectIds': [], 'filter': {}}, {'projectIds': [None]}, [], {}]:
        assistant.select.side_effect = None
        assistant.select.return_value = args
        with pytest.raises(RemoteError):
            cp.run(request)
    fetch.assert_not_called()
    assistant.run.assert_not_called()


def test_profile_field_corrections_unlock_and_revision_conflict(assistant, db, monkeypatch):
    monkeypatch.setattr('app.services.project_profiles.utcnow', assistant.now)
    c = assistant.client
    doc = create(c, '白桦项目')
    cp = c.app.state.copilot
    row = profile_row('白桦', doc)
    cp.state.apply(plan(projects=[row]), 'note', assistant.now())
    [item] = c.get(HOME).json()['projects']
    path = PROJECTS + '/' + item['id']
    for method in ('GET', 'PATCH'):
        assert c.request(method, path, headers=ASSISTANT).status_code == 403
        assert c.request(method, path, headers={'Authorization': ''}).status_code == 401
    response = c.get(path)
    assert response.headers['cache-control'] == 'no-store'
    current = response.json()['project']
    assert current['details'] == row['details'] and current['revision'] == 1
    correction = {'description': '只用于家庭相册检索', 'aliases': ['家用版', 'Home', 'home'], 'status': 'paused'}
    updated = c.patch(path, json=correction | {'revision': 1})
    assert updated.status_code == 200 and updated.headers['cache-control'] == 'no-store'
    assert updated.json()['project']['lockedFields'] == sorted(correction)
    assert c.patch(path, json={'revision': 1, 'summary': '过期编辑'}).status_code == 409
    for bad in [{'description': ''}, {'details': 'x' * 4001}, {'name': '不允许改名'}, {'aliases': ['']},
                {'description': '多行\n描述'}, {'aliases': ['词'] * 13}, {'aliases': ['a' * 81]}, {'status': 'bad'},
                {'unlock': ['other']}, {'unlock': ['summary'], 'summary': '冲突'}, {'revision': True}]:
        assert c.patch(path, json={'revision': 2} | bad).status_code == 400
    assistant.now.return_value += timedelta(minutes=1)
    cp.state.apply(plan(projects=[row | {'summary': '新的进度', 'details': '详细内容'}]), 'day', assistant.now())
    after = c.get(path).json()['project']
    assert after['revision'] == 3 and after['summary'] == '新的进度' and after['details'] == '详细内容'
    assert after['description'] == correction['description'] and after['aliases'] == ['家用版', 'Home']
    assert after['status'] == 'paused' and cp.state.projects.directory()[0]['description'] == correction['description']
    unlock = c.patch(path, json={'revision': 3, 'unlock': ['status'], 'summary': '我已确认'})
    assert unlock.json()['project']['lockedFields'] == ['aliases', 'description', 'summary']
    assistant.now.return_value += timedelta(minutes=1)
    cp.state.apply(plan(projects=[row]), 'week', assistant.now())
    current = c.get(path).json()['project']
    assert current['summary'] == '我已确认' and current['status'] == 'active'
    assert db.documents.find_one({'_id': doc['versionId']})['content'] == doc['content']
    assert c.get(PROJECTS + '/no-such-id').status_code == 404


def test_existing_profile_initializes_once_from_active_links_without_reclassifying(assistant, db):
    c, worker = assistant.client, assistant.worker
    doc = create(c, '只给家人用')
    old = create(c, '旧的材料')
    for entry in (doc, old):
        c.post(PROJECTS, json={'versionId': entry['versionId'], 'project': '家用版'}).raise_for_status()
    current = edit(c, old)
    [project] = c.get(HOME).json()['projects']
    path = PROJECTS + '/' + project['id']
    assert c.get(path).json()['project']['revision'] == 0
    before = list(db.assistant_labels.find())
    worker.reconcile()
    worker.reconcile()
    assistant.run.return_value = plan(projects=[profile_row(project['name'], doc)], observations=[OBSERVATION])
    assert worker.process_one()
    assert assistant.select.call_args.args[0]['kind'] == 'project' and not assistant.select.call_args.args[0]['notes']
    packet = assistant.run.call_args.args[0]
    assert {n['id'] for n in packet['notes']} == {doc['versionId'], current['versionId']}
    assert '旧的材料' not in str(packet)
    profile = c.get(path).json()['project']
    assert profile['details'] == '只做家庭笔记，排除技术演示。' and profile['revision'] == 1
    assert before == list(db.assistant_labels.find()) and not db.profile_items.count_documents({})
    worker.reconcile()
    assert not worker.process_one() and not worker.sync_one()
    assistant.remember.assert_not_called()


@pytest.mark.integration
def test_mongo_profile_bootstrap_and_simultaneous_owner_corrections(settings, real_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.core import utcnow
    from app.main import create_app

    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    config = replace(settings, api_token_hashes=_token_hashes('test-owner'))
    with TestClient(create_app(config, real_db), headers=OWNER) as c:
        doc = create(c, '准备给家庭相册补充存储')
        c.post(PROJECTS, json={'versionId': doc['versionId'], 'project': '备份'}).raise_for_status()
        cp = c.app.state.copilot
        [key] = cp.state.projects.missing()
        monkeypatch.setattr(cp.model, 'select_projects', lambda p: ({'projectIds': [key]}, {'call_id': 'test'}))
        monkeypatch.setattr(cp.model, 'run', lambda p, call: plan(projects=[profile_row('备份', doc)]))
        worker = c.app.state.recommendations
        worker.reconcile()
        assert worker.process_one()
        path = PROJECTS + '/' + key
        profile = c.get(path).json()['project']
        assert profile['revision'] == 1 and profile['description'] == profile_row('备份')['description']
        assert not cp.state.projects.missing()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda desc: c.patch(path, json={'description': desc, 'revision': 1}),
                                    ['相册本地存储', '照片管理']))
        assert sorted(res.status_code for res in results) == [200, 409]
        winner = next(res.json()['project'] for res in results if res.status_code == 200)
        cp.state.projects.maintain(key, {'description': '不可覆盖', 'summary': '进度完成'},
                                   [doc['versionId']], utcnow())
        current = c.get(path).json()['project']
        assert current['revision'] == 3 and current['summary'] == '进度完成'
        assert current['description'] == winner['description'] and current['lockedFields'] == ['description']


def test_conversation_expires_per_turn_and_never_reaches_mongo(assistant, db, make_client):
    c = assistant.client
    assistant.run.return_value = {'answer': '仅在内存', 'searches': [], 'sourceIds': []}
    first = c.post(ASK, headers=KEY, json={'question': '临时对话'}).json()['message']
    assistant.now.return_value += timedelta(hours=23)
    body = {'question': '第二轮', 'threadId': first['threadId']}
    second = c.post(ASK, headers={'Idempotency-Key': 'another-question'}, json=body).json()['message']
    assert c.get(HOME).json()['messages'] == [first, second]
    assert 'assistant_messages' not in db.list_collection_names()
    assistant.now.return_value += timedelta(hours=1)
    assert c.get(HOME).json()['messages'] == [second]
    assert c.post(ASK, headers=KEY, json=body).status_code == 200
    assert assistant.run.call_args.args[0]['history'] == [{'question': '第二轮', 'answer': '仅在内存'}]
    restarted = make_client(api_token_hashes=_token_hashes('test-owner'), openai_api_key='test',
                            aae_project_id='fixture', aae_service_account_token='fixture')
    assert restarted.get(HOME, headers=OWNER).json()['messages'] == []
    assistant.now.return_value += timedelta(days=1)
    assistant.worker.schedule()
    assert c.app.state.copilot.messages == {}
    assert c.post(ASK, headers=KEY, json=body).status_code == 404


def test_legacy_conversations_not_loaded_and_have_ttl(db, make_client):
    from app.core import utcnow

    db.assistant_messages.insert_one({'question': '旧消息', 'createdAt': utcnow()})
    c = make_client(api_token_hashes=_token_hashes('test-owner'))
    assert c.get(HOME, headers=OWNER).json()['messages'] == []
    assert db.assistant_messages.index_information()['expire_legacy_chats']['expireAfterSeconds'] == 86400


def test_multiple_projects_per_version_search_manual_override_and_history(assistant, db):
    from app.services.assistant_state import checked_updates

    c = assistant.client
    cp = c.app.state.copilot
    doc = create(c, '一项跨组工作')
    version = doc['versionId']
    url = '/api/documents/' + doc['id']
    packet = cp.packet('note', cp._notes([version]), [])
    proposed = checked_updates(plan(projects=[profile_row(n, doc) for n in ('Atlas', '项目乙')]), packet)
    cp.state.apply(proposed, 'note', assistant.now())
    assert c.get(url).json()['document']['projects'] == ['Atlas', '项目乙']
    assert cp._notes([version])[0]['projects'] == ['Atlas', '项目乙']
    assert len(c.get(HOME).json()['projects']) == 2
    for project in c.get(HOME).json()['projects']:
        assert project['sources'][0]['versionId'] == version
        assert c.get(PROJECTS + '/' + project['id']).json()['project']['sources'] == project['sources']
    assert c.get('/api/documents', params={'q': 'atlas 项目乙'}).json()['documents'][0]['versionId'] == version
    assert c.get('/api/documents', params={'q': '项目乙'}).json()['documents'][0]['project'] == 'Atlas'
    for bad in (None, 1, [''], ['ok', 'x' * 81], [False], ['A'] * 101):
        assert c.post(PROJECTS, json={'versionId': version, 'projects': bad}).status_code == 400
    manual = {'versionId': version, 'projects': ['项目乙', 'ATLAS', 'atlas', '项目丙']}
    expected = ['项目乙', 'Atlas', '项目丙']
    assert c.post(PROJECTS, json=manual).json() == {'project': '项目乙', 'projects': expected}
    cp.state.apply(proposed, 'week', assistant.now() + timedelta(hours=1))
    assert c.get(url).json()['document']['projects'] == expected
    new = edit(c, doc)
    assert new['projects'] == expected
    assert c.post(PROJECTS, json=manual).status_code == 409
    assert db.documents.find_one({'_id': version})['content'] == doc['content']
    assert all(p['sources'][0]['versionId'] == new['versionId'] for p in c.get(HOME).json()['projects'])
    cleared = {'versionId': new['versionId'], 'projects': []}
    assert c.post(PROJECTS, json=cleared).json()['projects'] == []
    assert not any(p['sources'] for p in c.get(HOME).json()['projects'])
    assert c.get('/api/documents', params={'q': '项目丙'}).json()['documents'] == []


def test_legacy_single_project_and_timeline_are_not_destroyed_by_reclassification(assistant, db):
    c = assistant.client
    doc = create(c, '发布窗口')
    v = doc['versionId']
    pid = c.post('/api/projects', headers=KEY, json={'name': '历史项目', 'keywords': ['发布窗口']}).json()['project']['id']
    db.assistant_labels.insert_one({'_id': v, 'project': '旧标签', 'rootId': doc['id'], 'updatedAt': assistant.now()})
    mark = {'documentId': doc['id'], 'versionId': v, 'kind': 'decision', 'reason': '开始试用'}
    c.post('/api/projects/' + pid + '/entries', headers=KEY, json=mark).raise_for_status()
    assert c.get('/api/documents/' + doc['id']).json()['document']['projects'] == ['旧标签', '历史项目']
    c.post(PROJECTS, json={'versionId': v, 'projects': ['新项目']}).raise_for_status()
    assert c.get(PROJECTS + '/' + pid).json()['project']['sources'] == []
    assert db.project_entries.count_documents({'versionId': v, 'projectId': pid}) == 1


def test_independent_weekly_time_day_and_catchup(assistant):
    c, worker = assistant.client, assistant.worker
    path = '/api/tasks/analysis'
    for patch in ({'weeklySchedule': '25:30'}, {'weeklyWeekday': True}, {'weeklyWeekday': -1}, {'weeklyWeekday': 7}):
        assert c.patch(path, json=patch).status_code == 400
    config = c.patch(path, json={'schedule': '06:00', 'weeklySchedule': '01:15', 'weeklyWeekday': 2}).json()
    assert config['weeklySchedule'] == '01:15' and config['weeklyWeekday'] == 2
    assistant.now.return_value = MONDAY + timedelta(hours=4)
    worker.schedule()
    assert worker.jobs.distinct('key', {'kind': 'day'}) == ['2027-01-03']
    assert not worker.jobs.distinct('key', {'kind': 'week'})
    assistant.now.return_value = MONDAY + timedelta(days=2, minutes=-76)
    worker.schedule()
    assert not worker.jobs.distinct('key', {'kind': 'week'})
    assistant.now.return_value += timedelta(minutes=1)
    worker.schedule()
    worker.schedule()
    assert worker.jobs.distinct('key', {'kind': 'week'}) == ['2026-12-28']
    assert '2027-01-05' not in worker.jobs.distinct('key', {'kind': 'day'})
    assistant.now.return_value += timedelta(days=15)
    worker.schedule()
    assert set(worker.jobs.distinct('key', {'kind': 'week'})) == {'2026-12-28', '2027-01-04', '2027-01-11'}


def test_day_and_week_never_wait_for_or_start_image_recognition(assistant, db, monkeypatch):
    from conftest import upload
    from test_recommendations import png

    c, worker = assistant.client, assistant.worker
    assistant.now.return_value = MONDAY - timedelta(hours=4)
    photo = upload(c, png(), '敏感图片名.png', 'image/png')
    doc = c.post('/api/ingest', json={'fileIds': [photo['id']]}).json()['document']
    monkeypatch.setattr(worker.model, 'describe', Mock(return_value='火车票 G331'))
    assistant.run.side_effect = lambda p: plan(analysis=ANALYSIS, recommendations=[], targetTime=None)
    assistant.now.return_value = MONDAY
    worker.schedule()
    assert worker.process_one() and worker.process_one() and not worker.process_one()
    assert db.analysis_runs.count_documents({'ok': True}) == 2
    day, handoff, week, report = [call.args[0] for call in assistant.run.call_args_list]
    assert handoff['stage'] == report['stage'] == 'brief'
    assert day['kind'] == 'day' and week['kind'] == 'week'
    assert day['notes'][0]['id'] == doc['versionId']
    assert 'imageText' not in day['notes'][0] and day['notes'][0]['text'] == '仅附件，暂无文字摘要'
    assert week['notes'] == [] and 'imageText' not in str(week) and '敏感图片名' not in str(week)
    worker.model.describe.assert_not_called()
    worker.reconcile()
    assert worker.process_one()
    assert assistant.run.call_args.args[0]['notes'][0]['imageText'] == '火车票 G331'
    assert c.get('/api/documents', params={'q': 'G331'}).json()['documents'][0]['versionId'] == doc['versionId']
    worker.model.describe.assert_called_once()
