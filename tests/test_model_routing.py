"""Configuration boundaries, protocol translation and concurrent routing."""
from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
import requests

from app.config import Settings, model_config
from app.services.memory_providers import RemoteError
from scripts.check_assistant import assistant_config
from test_recommendations import CONFIG, OWNER, create, generated, response, structured_result

TASK = '/api/tasks/analysis'
ENV = {'OPENAI_API_KEY': 'fixture-openai', 'OPENAI_ADMIN_KEY': 'admin-test-only',
       'LLM_PROVIDERS': 'east,west',
       'LLM_EAST_BASE_URL': 'https://east.example.invalid/v1/', 'LLM_EAST_MODEL': 'chat-example',
       'LLM_EAST_API_KEY': 'east-credential',
       'LLM_WEST_BASE_URL': 'https://west.example.invalid/v2', 'LLM_WEST_API_KEY': 'west-credential',
       'LLM_WEST_MODEL': 'response-example', 'LLM_WEST_API': 'responses', 'LLM_WEST_VISION': 'false'}
ASK = {'kind': 'ask', 'question': '今天做什么', 'notes': [], 'projects': []}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr('app.services.recommendations.Recommendations.start', lambda self: None)
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **kw: pytest.fail('unexpected HTTP'))


@pytest.fixture
def client_pool(make_client):
    c = make_client(**(CONFIG | model_config(ENV)))
    c.headers.update(OWNER)
    return c


def policy(*levels, multi=True):
    return {'multiActive': multi, 'providers': [
        {'id': name, 'enabled': level is not None, 'priority': 10 if level is None else level}
        for name, level in zip(('openai', 'east', 'west'), levels, strict=True)]}


def chat(payload):
    return response({'choices': [{'message': {'content': json.dumps(payload)}, 'finish_reason': 'stop'}]})


def quota(c):
    return next((r for r in c.get('/api/status').json()['checks'] if r['key'] == 'quota'), None)


def test_server_and_trial_configuration_match_without_secret_disclosure(tmp_path, monkeypatch):
    env = ENV | {'API_TOKENS': 'test', 'OPENAI_USAGE_PROJECT_ID': 'org-project',
                 'OPENAI_USAGE_API_KEY_ID': 'key-id', 'MONGO_URI': 'ignored'}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    config = Settings.from_env()
    f = tmp_path / 'private.env'
    f.write_text(''.join(f'{k}="{v}"\n' for k, v in env.items()))
    assert assistant_config(f, usage=True) == model_config(env)
    assert not assistant_config(f)['openai_admin_key']
    assert config.providers[1].model == 'chat-example' and config.providers[1].api == 'chat'
    assert config.providers[2].api == 'responses' and not config.providers[2].vision
    for field in ('OPENAI_ADMIN_KEY', 'LLM_EAST_BASE_URL', 'LLM_WEST_API_KEY', 'OPENAI_API_KEY'):
        assert env[field] not in repr(config) + repr(config.providers)


@pytest.mark.parametrize('change', [
    {'LLM_PROVIDERS': 'east,EAST'}, {'LLM_PROVIDERS': 'openai'}, {'LLM_PROVIDERS': 'test.user'},
    {'LLM_EAST_API_KEY': ''}, {'LLM_EAST_API': 'other'}, {'LLM_EAST_VISION': 'invalid'},
    {'LLM_EAST_BASE_URL': 'http://external.invalid/v1'}, {'LLM_EAST_BASE_URL': 'https://host.invalid/?key=value'},
    {'LLM_EAST_BASE_URL': 'https://private:secret@host.invalid'}, {'LLM_EAST_MODEL': ''},
    {'LLM_EAST_API_KEY': ENV['OPENAI_ADMIN_KEY']},
])
def test_bad_private_config_fails_closed(change):
    with pytest.raises(ValueError) as exc:
        Settings(**(CONFIG | model_config(ENV | change)))
    assert not any(x in str(exc.value) for x in ['secret', 'admin-test-only', 'credential'])


def test_compatible_only_keeps_manual_ingestion_and_image_recognition(make_client, monkeypatch):
    c = make_client(**(CONFIG | model_config(ENV | {'OPENAI_API_KEY': ''})))
    c.headers.update(OWNER)
    assert c.get('/api/copilot').json()['enabled']
    assert create(c)['manualProcessing'] == 'recommend'
    post = Mock(return_value=chat({'description': '手写笔记'}))
    monkeypatch.setattr(requests, 'post', post)
    result = c.app.state.copilot.model.describe([{'type': 'input_image', 'detail': 'high', 'image_url': 'data:image/jpeg;base64,AA'}],
                                                '识别这张图')
    assert result == '手写笔记'
    assert post.call_args.args[0] == 'https://east.example.invalid/v1/chat/completions'
    kw = post.call_args.kwargs
    assert kw['headers']['Authorization'] == 'Bearer east-credential' and not kw['allow_redirects']
    assert kw['json']['model'] == 'chat-example'
    assert kw['json']['response_format']['json_schema']['name'] == 'image_description'
    assert kw['json']['messages'][1]['content'] == [{'type': 'text', 'text': '识别这张图'},
        {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,AA', 'detail': 'high'}}]


def test_owner_only_policy_rejects_server_fields_and_stale_or_empty_selections(client_pool, db):
    c = client_pool
    initial = c.get('/api/tasks').json()['analysis']
    assert not initial['multiActive'] and [p['enabled'] for p in initial['providers']] == [True, False, False]
    valid = policy(10, 20, 30)
    assert c.patch(TASK, headers={'Authorization': 'Bearer test-helper'}, json=valid).status_code == 403
    for bad in ({'multiActive': 'on'}, {'providers': []}, policy(None, None, None), policy(True, 2, 3),
                policy(1, 100, 3), policy(1, 0, 3), policy(1, 2.5, 3), {'providers': [None] * 3}):
        assert c.patch(TASK, json=bad).status_code == 400
    for change in ({'id': 'east'}, {'id': 'unregistered'}, {'enabled': 1}, {'model': 'arbitrary'},
                   {'baseUrl': 'https://other.invalid'}, {'apiKey': 'do-not-persist'}):
        bad = policy(10, 20, 30)
        bad['providers'][0].update(change)
        assert c.patch(TASK, json=bad).status_code == 400
    assert c.get('/api/tasks').json()['analysis'] == initial
    result = c.patch(TASK, json=valid | {'schedule': '07:30'})
    assert result.is_success and result.json()['multiActive']
    stored = db.task_settings.find_one({'_id': 'analysis'})
    assert stored['providers'] == valid['providers']
    for value in ('.invalid', 'credential', 'admin-test-only', 'fixture-openai', 'do-not-persist'):
        assert value not in result.text + str(stored)


def test_live_priority_changes_round_robin_parallelism_and_image_filtering(client_pool, monkeypatch):
    c = client_pool
    model = c.app.state.copilot.model

    def post(url, **kw):
        assert 'admin-test-only' not in str(kw) and not kw['allow_redirects']
        key = kw['headers']['Authorization']
        answer = structured_result(ASK) | {'answer': kw['json']['model']}
        if 'east.' in url:
            assert key == 'Bearer east-credential'
            return chat(answer)
        if 'west.' in url:
            assert url.endswith('/v2/responses') and key == 'Bearer west-credential'
            assert 'reasoning' not in kw['json']
            return generated(answer)
        assert key == 'Bearer fixture-openai'
        return generated(answer)

    monkeypatch.setattr(requests, 'post', post)
    assert model.run(ASK)['answer'] == 'gpt-6.2-sol'
    c.patch(TASK, json=policy(20, 1, 1)).raise_for_status()
    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = list(pool.map(lambda _: model.run(ASK)['answer'], range(20)))
    assert Counter(runs) == {'chat-example': 10, 'response-example': 10}
    c.patch(TASK, json={'multiActive': False}).raise_for_status()
    assert [model.run(ASK)['answer'] for _ in range(3)] == ['chat-example'] * 3
    c.patch(TASK, json=policy(None, None, 1)).raise_for_status()
    assert model.run(ASK)['answer'] == 'response-example'
    with pytest.raises(RemoteError, match='识别图片'):
        model.describe([])


def test_chat_project_selection_and_followup_stay_together(client_pool, monkeypatch):
    c = client_pool
    c.patch(TASK, json=policy(None, 1, 1)).raise_for_status()
    cp = c.app.state.copilot
    seen = []

    def post(url, **kw):
        assert 'east.' in url
        body = kw['json']
        seen.append(body)
        if 'tools' in body:
            name = body['tools'][0]['function']['name']
            assert name == 'read_project_details'
            return response({'choices': [{'message': {'tool_calls': [{'id': 'selection', 'function': {
                'name': name, 'arguments': '{"projectIds":[]}'}}]}, 'finish_reason': 'tool_calls'}]})
        _, _, tool, output = body['messages']
        assert tool['tool_calls'][0]['id'] == output['tool_call_id'] == 'selection'
        assert '_provider' not in str(body)
        assert json.loads(output['content']) == {'projectDetails': []}
        return chat(structured_result(ASK))

    monkeypatch.setattr(requests, 'post', post)
    packet = ASK | {'projects': [{'id': 'example'}], 'history': [], 'tasks': [], 'context': []}
    assert cp.run(packet) == structured_result(ASK) and len(seen) == 2


@pytest.mark.parametrize('first', [requests.Timeout(), response({}, 503), response({}, 401),
                                   response({}, 302), response({'error': {'code': 'rate_limit_exceeded'}}, 429),
                                   response({'error': {'type': 'payment_error'}}, 402),
                                   response({'choices': []})])
def test_failover_does_not_raise_false_quota_alert(client_pool, first, monkeypatch):
    c = client_pool
    c.patch(TASK, json=policy(2, 1, None)).raise_for_status()
    success = generated(structured_result(ASK))
    post = Mock(side_effect=[first, success, success])
    monkeypatch.setattr(requests, 'post', post)
    model = c.app.state.copilot.model
    assert model.run(ASK) == model.run(ASK) == structured_result(ASK)
    assert ['east.' in call.args[0] for call in post.call_args_list] == [True, False, False]
    assert quota(c) is None


@pytest.mark.parametrize(('status', 'error'), [
    (429, {'code': 'credit_balance_exhausted'}),
    (402, {'type': 'insufficient_credits'}),
    (402, {'code': 'payment_required', 'type': 'insufficient_credits'}),
])
def test_quota_alert_survives_standby_success_clears_only_on_same_provider_recovery(
        client_pool, monkeypatch, status, error):
    c = client_pool
    clock = Mock(return_value=0)
    monkeypatch.setattr('app.services.model_routing.monotonic', clock)
    c.patch(TASK, json=policy(2, 1, None)).raise_for_status()
    post = Mock(side_effect=[
        response({'error': error | {'message': 'not-for-clients'}}, status),
        generated(structured_result(ASK)), generated(structured_result(ASK)), chat(structured_result(ASK))])
    monkeypatch.setattr(requests, 'post', post)
    model = c.app.state.copilot.model
    assert model.run(ASK) == structured_result(ASK)
    assert quota(c)['level'] == 'error' and 'east' in quota(c)['summary'] and 'not-for-clients' not in str(quota(c))
    clock.return_value = 299
    model.run(ASK)
    assert quota(c)
    clock.return_value = 301
    model.run(ASK)
    assert quota(c) is None
    assert ['east.' in call.args[0] for call in post.call_args_list] == [True, False, False, True]


def test_refusal_is_not_retried_elsewhere(client_pool, monkeypatch):
    c = client_pool
    c.patch(TASK, json=policy(1, 2, 3)).raise_for_status()
    refusal = response({'status': 'completed', 'output': [
        {'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'private'}]}]})
    post = Mock(return_value=refusal)
    monkeypatch.setattr(requests, 'post', post)
    with pytest.raises(RemoteError, match='模型未能'):
        c.app.state.copilot.model.run(ASK)
    assert post.call_count == 1


def test_json_only_chat_supports_projects_without_tools_or_strict_schema(make_client, monkeypatch):
    env = ENV | {'OPENAI_API_KEY': '', 'LLM_EAST_API': 'chat_json'}
    c = make_client(**(CONFIG | model_config(env)))
    post = Mock(side_effect=[chat({'projectIds': []}), chat(structured_result(ASK))])
    monkeypatch.setattr(requests, 'post', post)
    packet = ASK | {'projects': [{'id': 'example'}], 'history': [], 'tasks': [], 'context': []}
    assert c.app.state.copilot.run(packet) == structured_result(ASK)
    for call in post.call_args_list:
        body = call.kwargs['json']
        assert body['response_format'] == {'type': 'json_object'} and 'tools' not in body
        assert 'required' in body['messages'][0]['content']
        assert [msg['role'] for msg in body['messages']] == ['system', 'user']
    assert json.loads(body['messages'][-1]['content'])['projectDetails'] == []


def test_secret_in_usage_filter_is_rejected():
    for wrong in ('sk-example', ENV['OPENAI_API_KEY'], ENV['OPENAI_ADMIN_KEY'], ENV['LLM_EAST_API_KEY']):
        with pytest.raises(ValueError, match='密钥 ID'):
            Settings(**(CONFIG | model_config(ENV | {'OPENAI_USAGE_API_KEY_ID': wrong})))
