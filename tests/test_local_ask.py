"""Exercise the complete local ask route and provider transports without network access."""
from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
import requests

from app.config import model_config
from app.core import utcnow
from app.services.ask_budget import AskBudget, AskLimit, encoded_size
from app.services.recommendations import Recommendations
from test_analysis import create
from test_copilot import ASK, KEY, edit, plan, profile_row
from test_model_routing import ENV, TASK, chat, policy
from test_recommendations import CONFIG, OWNER, generated, response

EMPTY = {'read_notes': [], 'read_projects': [], 'read_tasks': False, 'read_schedule': False}


def choose(*searches, **tools):
    return {'tools': EMPTY | tools, 'searches': list(searches)}


def reply(packet, *sources, text='核对完毕', changes=None):
    result = {'answer': text, 'searches': [], 'profileChanges': changes or [], 'sourceIds': list(sources)}
    if not packet['extended']:
        result['tools'] = EMPTY
    return result


def more(*searches, **tools):
    return choose(*searches, **tools) | {'answer': '', 'profileChanges': [], 'sourceIds': []}


def ask(c, question='今天先做什么？', key=KEY, **body):
    return c.post(ASK, headers=key, json={'question': question, **body})


@pytest.fixture
def local(make_client, monkeypatch):
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **kw: pytest.fail('禁止外部请求'))
    c = make_client(**(CONFIG | model_config(ENV | {'LLM_EAST_API': 'chat_json'})))
    c.headers.update(OWNER)
    c.cp = c.app.state.copilot
    monkeypatch.setattr(c.cp.aae, 'recall', Mock(return_value=[]))
    c.sent = []
    c.respond = Mock()

    def post(url, **kw):
        body = kw['json']
        if 'input' in body:
            packet = json.loads(body['input'][0]['content'][0]['text'])
            assert body['store'] is False and 512 <= body['max_output_tokens'] <= 3072
        else:
            packet = json.loads(body['messages'][1]['content'])
            assert body['response_format'] == {'type': 'json_object'} and 'tools' not in body
            assert 512 <= body['max_tokens'] <= 3072
        c.sent.append((body, packet))
        result = c.respond(packet)
        if not isinstance(result, dict):
            return result
        return generated(result) if 'input' in body else chat(result)

    monkeypatch.setattr(requests, 'post', post)
    return c


def test_direct_lookup_skips_planner_even_with_projects_and_replays_receipt(local, monkeypatch):
    c = local
    doc = create(c, '型号 PR-875')
    c.post('/api/projects', headers=KEY, json={'name': '无关项目', 'keywords': ['无关']}).raise_for_status()
    c.respond.side_effect = lambda p: reply(p, doc['versionId'])
    with monkeypatch.context() as patch:
        for obj, key in [(c.cp.state, 'task_list'), (c.cp, '_schedule'), (c.cp.state.projects, 'detail')]:
            patch.setattr(obj, key, Mock(side_effect=AssertionError('没有选择的资料不应读取')))
        first = ask(c, 'PR-875 在哪里？')
    assert first.is_success, first.text
    msg = first.json()['message']
    assert msg['retrieval'] == {'calls': 1, 'searchRounds': 0, 'tools': []}
    assert ask(c, 'PR-875 在哪里？').json() == first.json()
    assert c.get('/api/copilot').json()['messages'] == [msg]
    assert ask(c, '其他问题').status_code == 409
    [(body, packet)] = c.sent
    assert body['text']['format']['name'] == 'ask'
    assert not packet['tasks'] and not packet['schedule'] and not packet['projectDetails']
    c.cp.aae.recall.assert_called_once()


def test_selective_tools_and_two_searches_follow_new_evidence_outside_catalog(local, db, monkeypatch):
    c = local
    doc = create(c, '板栗合同的交接编号是 RD-875')
    found = create(c, 'RD-875 已在小组验收')
    linked = create(c, '项目已通过首轮审核')
    for i in range(9):
        create(c, f'其他记录 {i}')
    note = create(c, '待办要求确认交接事项。' + '示例' * 270 + '找板栗合同')
    c.cp.state.apply(plan(projects=[profile_row('样例服务', linked)],
                          tasks=[{'id': '', 'title': '办理交接', 'project': '样例服务', 'status': 'open',
                                  'sourceIds': [note['versionId']], 'reason': '答复客户'}]), 'day', utcnow())
    project = db.review_projects.find_one({'name': '样例服务'})['_id']
    monkeypatch.setattr(c.cp, '_schedule', Mock(return_value=[{'id': note['versionId'], 'text': '周五交接'}]))
    search = Mock(wraps=c.cp._search)
    monkeypatch.setattr(c.cp, '_search', search)

    def respond(packet):
        if len(c.sent) == 1:
            assert 'catalog' in packet and not any(k in packet for k in ('profileItems', 'schedule', 'tasks', 'notes'))
            assert '项目已通过' not in str(packet) and 'RD-875' not in str(packet)
            assert note['versionId'] in {n['id'] for n in packet['catalog']}
            c.cp._schedule.assert_not_called()
            return choose(read_notes=[note['versionId']], read_projects=[project])
        if len(c.sent) == 2:
            assert [n['id'] for n in packet['notes']] == [note['versionId']]
            assert not packet['schedule'] and not packet['tasks']
            assert packet['projectDetails'][0]['notes'][0]['text'] == linked['content']
            assert packet['projectLimit'] == 4
            return more('板栗合同', read_tasks=True, read_schedule=True)
        if len(c.sent) == 3:
            assert doc['content'] in [n['text'] for n in packet['notes']]
            assert packet['tasks'][0]['title'] == '办理交接' and packet['schedule'][0]['text'] == '周五交接'
            return more('RD-875', 'rd-875', '板栗合同', read_schedule=True)
        assert packet['searched'] == ['板栗合同', 'RD-875']
        assert found['content'] in [n['text'] for n in packet['notes']]
        return reply(packet, found['versionId'], doc['versionId'], linked['versionId'])

    c.respond.side_effect = respond
    result = ask(c, '结合最近的进展，下周先做什么？')
    assert result.is_success, result.text
    msg = result.json()['message']
    assert [s['excerpt'] for s in msg['sources']] == [found['content'], doc['content'], linked['content']]
    assert msg['retrieval'] == {'calls': 4, 'searchRounds': 2,
                                'tools': ['read_notes', 'read_projects', 'read_tasks', 'read_schedule']}
    assert [a.args[0] for a in search.call_args_list[1:]] == [['板栗合同'], ['RD-875']]
    c.cp._schedule.assert_called_once()
    c.cp.aae.recall.assert_called_once()
    assert not db.assistant_messages.count_documents({})


@pytest.mark.parametrize('invalid', [
    choose(read_notes=['made-up']), choose(read_projects=['outside']), choose(read_tasks=1),
    choose(read_schedule='yes'), choose(write_note=True), choose('a', 'b', 'c', 'd'), choose('a' * 31),
    choose('bad\x00value'), choose({'$ne': ''}), {'tools': [], 'searches': []},
    choose() | {'profileChanges': [{'action': 'set'}]},
])
def test_reject_tool_arguments_before_any_operation(local, monkeypatch, invalid):
    c = local
    monkeypatch.setattr(c.cp.state.projects, 'detail', Mock(side_effect=AssertionError))
    monkeypatch.setattr(c.cp, '_schedule', Mock(side_effect=AssertionError))
    c.respond.return_value = invalid
    assert ask(c).status_code == 502
    assert len(c.sent) == 1 and not c.cp.recent_messages()


@pytest.mark.parametrize('reason', ['unselected', 'changed', 'protected'])
def test_only_visible_current_evidence_is_citable(local, db, reason):
    c = local
    selected = create(c, '任务代号')
    hidden = create(c, '隐藏资料')
    if reason == 'protected':
        db.profile_items.insert_one({'protected': True, 'updatedAt': utcnow(), 'priorSourceIds': [hidden['versionId']]})

    def respond(p):
        if reason == 'protected':
            assert hidden['versionId'] not in str(p)
        if len(c.sent) == 1:
            return choose('隐藏资料' if reason == 'protected' else '其他', read_notes=[selected['versionId']])
        if reason == 'changed':
            edit(c, selected)
            return reply(p, selected['versionId'])
        return reply(p, hidden['versionId'])

    c.respond.side_effect = respond
    assert ask(c).status_code == 502
    assert len(c.sent) == 2 and not c.cp.recent_messages()


def test_duplicate_search_forces_final_without_repeating_query(local, monkeypatch):
    c = local
    search = Mock(wraps=c.cp._search)
    monkeypatch.setattr(c.cp, '_search', search)
    c.respond.side_effect = lambda p: reply(p) if p['extended'] else more('ZX-33')
    result = ask(c, '编号在哪？')
    assert result.is_success, result.text
    assert result.json()['message']['retrieval']['searchRounds'] == 1
    assert [p['extended'] for _, p in c.sent] == [False, False, True]
    assert search.call_count == 2  # initial lookup plus one new query


def test_limits_saved_for_owner_not_overridable_by_question(local, db):
    c = local
    for key, invalid in [('askMaxCalls', [False, None, 0, 11, '2', 3.2]),
                         ('askTokenBudget', [True, 15999, 256001, '64000', 65536.1])]:
        for bad in invalid:
            assert c.patch(TASK, json={key: bad}).status_code == 400
    assert c.patch(TASK, json={'askMaxCalls': 1}, headers={'Authorization': 'Bearer test-helper'}).status_code == 403
    c.patch(TASK, json={'askMaxCalls': 1, 'askTokenBudget': 16000}).raise_for_status()
    c.patch(TASK, json={'schedule': '12:30'}).raise_for_status()
    assert c.get('/api/tasks').json()['analysis']['askMaxCalls'] == 1
    assert db.task_settings.find_one({'_id': 'analysis'})['askTokenBudget'] == 16000
    for i in range(8):
        create(c, '字' * 1800 + str(i))
    c.respond.side_effect = lambda p: reply(p)
    result = ask(c, askMaxCalls=8)
    assert result.is_success, result.text
    [(body, packet)] = c.sent
    assert packet['extended'] and packet['truncated'] and 'catalog' not in packet
    assert encoded_size(body) + body['max_output_tokens'] <= 16000


def test_last_call_rejects_continued_search_and_does_not_apply_profile(local, db):
    local.patch(TASK, json={'askMaxCalls': 2}).raise_for_status()
    local.respond.side_effect = [choose('代号'), {'searches': ['编号'], 'answer': '伪造',
                                 'sourceIds': [], 'profileChanges': [{'action': 'set'}]}]
    assert ask(local).status_code == 502
    assert len(local.sent) == 2 and local.sent[-1][1]['extended']
    assert not local.cp.recent_messages() and not db.profile_items.count_documents({})


def test_limits_include_failing_over_to_json_only_and_keep_turn_affinity(local):
    c = local
    c.patch(TASK, json=policy(1, 1, None) | {'askMaxCalls': 3}).raise_for_status()
    create(c, '工单 alpha')
    c.respond.side_effect = [response({}, 503), choose('alpha'), reply({'extended': True})]
    result = ask(c)
    assert result.is_success, result.text
    assert [b['model'] for b, p in c.sent] == ['gpt-6.2-sol', 'chat-example', 'chat-example']
    assert [p['extended'] for b, p in c.sent] == [False, False, True]
    assert 'read_tasks' in c.sent[1][0]['messages'][0]['content']
    assert result.json()['message']['retrieval']['calls'] == 3


def test_equal_priority_turns_rotate_but_one_turn_stays_on_one_model(local):
    c = local
    c.patch(TASK, json=policy(1, 1, None)).raise_for_status()
    c.respond.side_effect = lambda p: reply(p) if 'notes' in p else choose('样本')
    for i in range(2):
        result = ask(c, key={'Idempotency-Key': f'local-turn-{i}'})
        assert result.is_success, result.text
    assert [b['model'] for b, p in c.sent] == ['gpt-6.2-sol'] * 2 + ['chat-example'] * 2


def test_exhausting_call_limit_does_not_contact_standby_or_cool_it_down(local):
    local.patch(TASK, json=policy(1, 2, 3) | {'askMaxCalls': 1}).raise_for_status()
    local.respond.return_value = response({}, 503)
    result = ask(local)
    assert result.status_code == 502 and '上限' in result.text
    assert len(local.sent) == 1 and list(local.cp.model.router.retry_after) == ['openai']


def test_missing_usage_charges_full_reservation_and_can_end_search_early(local):
    c = local
    c.patch(TASK, json={'askTokenBudget': 34000}).raise_for_status()
    c.respond.side_effect = lambda p: reply(p) if p['extended'] else more('词' + str(len(c.sent)))
    result = ask(c, '我的编号？')
    assert result.is_success, result.text
    assert 1 < len(c.sent) < 5 and c.sent[-1][1]['extended']
    assert sum(encoded_size(b) + b['max_output_tokens'] for b, _ in c.sent) <= 34000


@pytest.mark.parametrize(('api', 'field', 'usage'), [
    ('chat', 'max_completion_tokens', {'prompt_tokens': 120, 'completion_tokens': 30}),
    ('responses', 'max_output_tokens', {'input_tokens': 120, 'output_tokens': 30}),
    ('chat_json', 'max_tokens', {'total_tokens': 150}),
])
def test_token_accounting_reserves_before_dispatch_and_settles_reported_totals(api, field, usage):
    budget = AskBudget({'askTokenBudget': 16000})
    body = {'messages': ['测试']}
    reserved = budget.start(body, api, False)
    assert body[field] == 3072 and budget.tokens == 16000 - reserved
    budget.settle(reserved, {'usage': usage})
    assert budget.tokens == 16000 - 150
    with pytest.raises(AskLimit):
        budget.start({'content': '问' * 6000}, api, False)
    assert budget.calls == 1 and budget.tokens == 15850


def test_mandatory_context_over_budget_makes_no_request_or_cooldown(local, monkeypatch):
    local.patch(TASK, json={'askTokenBudget': 16000}).raise_for_status()
    monkeypatch.setattr(local.cp.state.feedback.learning, 'context', lambda: [{'value': '事实' * 4000}])
    res = ask(local)
    assert res.status_code == 502 and '预算' in res.text
    assert not local.sent and not local.cp.model.router.retry_after and not local.cp.recent_messages()


def test_lookup_in_chinese_finds_an_old_record_without_unrelated_recent_text(local):
    c = local
    hit = create(c, '备用钥匙放在书房抽屉。')
    for i in range(10):
        create(c, '无关的新笔记 ' + str(i))
    c.respond.side_effect = lambda packet: reply(packet, hit['versionId'])
    result = ask(c, '帮我找一下备用钥匙放在哪里？')
    assert result.is_success, result.text
    [(body, packet)] = c.sent
    assert '无关的新笔记' not in str(body)
    assert [row['text'] for row in packet['notes']] == [hit['content']]


def test_long_document_preserves_matched_excerpt_when_original_will_not_fit(local, db):
    c = local
    c.patch(TASK, json={'askTokenBudget': 16000}).raise_for_status()
    doc = create(c, '开头' * 1000 + 'ZX-121 是班次编号' + '结尾' * 1000)
    db.document_analysis.insert_one({'_id': doc['versionId'], 'images': [{'ocrText': '长图片' * 1000}]})
    c.respond.side_effect = lambda packet: reply(packet, doc['versionId'])
    result = ask(c, 'ZX-121 是什么？')
    assert result.is_success, result.text
    [(body, packet)] = c.sent
    assert packet['truncated'] and len(packet['notes'][0]['text']) < 300
    assert 'ZX-121 是班次编号' in packet['notes'][0]['text']
    assert encoded_size(body) + body['max_output_tokens'] <= 16000


def test_model_selects_nothing_does_not_trigger_an_implicit_read(local, monkeypatch):
    c = local
    create(c, '不需要的笔记')
    for obj, key in [(c.cp.state, 'task_list'), (c.cp, '_schedule')]:
        monkeypatch.setattr(obj, key, Mock(side_effect=AssertionError))
    c.respond.side_effect = [choose(), reply({'extended': True}, text='没有依据')]
    result = ask(c)
    assert result.is_success, result.text
    assert not c.sent[-1][1]['notes'] and result.json()['message']['retrieval']['tools'] == []


def test_last_attempt_switches_from_planning_to_direct_answer_when_failover_is_needed(local):
    c = local
    c.patch(TASK, json=policy(1, 2, 3) | {'askMaxCalls': 2}).raise_for_status()
    c.respond.side_effect = [response({}, 503), reply({'extended': True})]
    assert ask(c).is_success
    assert [b['model'] for b, p in c.sent] == ['gpt-6.2-sol', 'chat-example']
    assert 'catalog' in c.sent[0][1] and c.sent[1][1]['extended']
    assert not c.cp.model.router.retry_after.get('east')


def test_simple_question_can_escalate_and_only_final_response_may_change_profile(local, db):
    c = local
    question = '今后我的笔记用绿色封面，请记住。'
    update = {'action': 'set', 'value': '绿色', 'context': '笔记封面', 'topic': 'preference',
              'key': 'cover-color', 'quote': question, 'id': ''}
    c.respond.side_effect = [more('封面') | {'profileChanges': [update]}]
    assert ask(c, question).status_code == 502
    assert not db.profile_items.count_documents({})
    c.respond.side_effect = [more('封面'), reply({'extended': False}, changes=[update])]
    result = ask(c, question)
    assert result.is_success, result.text
    assert result.json()['message']['profileChanges'][0]['value'] == '绿色'
    assert db.profile_items.count_documents({}) == 1


@pytest.mark.integration
def test_mongo_multiround_lookup_uses_active_versions_and_live_limits(settings, real_db, monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    monkeypatch.setattr(requests.Session, 'request', Mock(side_effect=AssertionError('禁止外部请求')))
    with TestClient(create_app(replace(settings, **CONFIG), real_db), headers=OWNER) as c:
        old = create(c, 'ZX-121 废弃合同')
        edit(c, old)
        active = create(c, 'ZX-121 有效合同')
        c.patch(TASK, json={'askMaxCalls': 3}).raise_for_status()
        monkeypatch.setattr(c.app.state.copilot.aae, 'recall', Mock(return_value=[]))
        post = Mock(side_effect=[generated(choose('查询无果')), generated(more('ZX-121')),
                                 generated(reply({'extended': True}, active['versionId']))])
        monkeypatch.setattr(requests, 'post', post)
        result = ask(c)
        assert result.is_success, result.text
        assert post.call_count == 3
        packet = json.loads(post.call_args.kwargs['json']['input'][0]['content'][0]['text'])
        assert packet['extended'] and [n['id'] for n in packet['notes']] == [active['versionId']]
        assert result.json()['message']['sources'][0]['excerpt'] == active['content']


def test_release_final_reserve_instead_of_discarding_second_hit(local):
    c = local
    c.patch(TASK, json={'askTokenBudget': 28500}).raise_for_status()
    ids = [create(c, f'CX31 的资料 {i} ' + '备忘' * 300)['versionId'] for i in range(3)]
    c.respond.side_effect = lambda p: reply(p, *ids)
    result = ask(c, 'CX31')
    assert result.is_success, result.text
    [(_, packet)] = c.sent
    assert packet['extended'] and {n['id'] for n in packet['notes']} == set(ids)
    assert len(result.json()['message']['sources']) == 3
