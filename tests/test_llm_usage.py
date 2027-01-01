"""Usage derives only from provider metadata, independently of chat and note storage."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

from app.services.memory_providers import RemoteError
from test_recommendations import CONFIG, OWNER, response

PATH = '/api/copilot/usage'
TASK = '/api/tasks/analysis'
NOW = datetime(2027, 1, 1, 16, 12, tzinfo=timezone.utc)  # Shanghai 01-02 00:12


@pytest.fixture
def metered(make_client, monkeypatch):
    monkeypatch.setattr('app.services.llm_usage.utcnow', lambda: NOW)
    monkeypatch.setattr('app.services.tasks.utcnow', lambda: NOW)
    monkeypatch.setattr('app.services.recommendations.Recommendations.start', lambda self: None)
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **kw: pytest.fail('unexpected HTTP'))
    c = make_client(**CONFIG)
    c.headers.update(OWNER)
    return c


def receipt(total=10000, output=2000):
    return {'model': 'gpt-6.2-sol', 'usage': {
        'input_tokens': total, 'output_tokens': output, 'input_tokens_details': {
            'cached_tokens': 2000, 'cache_write_tokens': 3000,
            'cache_write_tokens_details': {'ttl_30m_tokens': 2000, 'ttl_12h_tokens': 1000}}}}


def check(c):
    return next((row for row in c.get('/api/status').json()['checks'] if row['key'] == 'balance'), None)


def test_usage_only_for_owner_and_empty_window(client, metered):
    assert client.get(PATH).status_code == 403
    assert metered.get(PATH, headers={'Authorization': 'Bearer test-helper'}).status_code == 403
    result = metered.get(PATH)
    assert result.headers['cache-control'] == 'no-store'
    data = result.json()
    assert len(data['days']) == 30 and len(data['hours']) == 24
    assert not data['total']['calls'] and data['balance']['estimatedUsd'] is None
    assert data['days'][0]['label'] == '2026-12-04' and data['days'][-1]['label'] == '2027-01-02'
    assert data['hours'][-1]['label'] == '01-02 00:00'


def test_provider_usage_before_parsing_and_hour_boundaries(metered, db, monkeypatch):
    model = metered.app.state.copilot.model
    requests_made = []

    def post(url, **kwargs):
        requests_made.append(kwargs['json'])
        return response(receipt() | {'status': 'completed', 'output': []})

    monkeypatch.setattr(requests, 'post', post)
    with pytest.raises(RemoteError):
        model.select_projects({'projectLimit': 1, 'notes': ['私人项目名']})
    with pytest.raises(RemoteError):
        model.describe([{'type': 'input_image', 'image_url': '图片不会落库'}], '仅正文上下文')
    parts = requests_made[-1]['input'][0]['content']
    assert [p['type'] for p in parts] == ['input_text', 'input_image'] and parts[0]['text'] == '仅正文上下文'
    data = metered.get(PATH).json()
    assert data['total']['calls'] == 2 and data['total']['tokens'] == 24000
    assert data['categories']['input'] == {'tokens': 10000, 'costUsd': .02}
    assert data['categories']['output'] == {'tokens': 4000, 'costUsd': .04}
    assert data['categories']['cacheRead'] == {'tokens': 4000, 'costUsd': .0004}
    assert data['categories']['cacheWrite'] == {'tokens': 6000, 'costUsd': .02}
    assert data['total']['costUsd'] == .0804
    assert data['total']['costUsd'] == data['days'][-1]['costUsd'] == data['hours'][-1]['costUsd']
    stored = str(list(db.llm_usage.find()))
    for value in ('私人项目名', '图片不会落库', '仅正文上下文', CONFIG['openai_api_key']):
        assert value not in stored
    for age in (timedelta(minutes=13), timedelta(days=29), timedelta(days=30)):
        monkeypatch.setattr('app.services.llm_usage.utcnow', lambda: NOW - age)
        model.usage.record(receipt())
    monkeypatch.setattr('app.services.llm_usage.utcnow', lambda: NOW)
    data = metered.get(PATH).json()
    assert data['total']['calls'] == 4
    assert data['days'][0]['calls'] == 1 and data['days'][-2]['calls'] == 1 and data['hours'][-2]['calls'] == 1


def test_long_context_and_incomplete_data(metered):
    usage = metered.app.state.copilot.usage
    usage.record(receipt(272001))
    usage.record(receipt() | {'model': 'unknown'})
    usage.record({'usage': {'input_tokens': 1, 'output_tokens': 1, 'input_tokens_details': {'cached_tokens': 2}}})
    usage.record({})
    data = metered.get(PATH).json()['total']
    assert data['calls'] == 4 and data['missing'] == 2 and data['unpriced'] == 1
    assert data['costUsd'] == pytest.approx(267001 * .000004 + .03 + .0004 + .02)


def test_balance_calibration_survives_window_rollover_and_can_be_reset(metered, monkeypatch):
    usage = metered.app.state.copilot.usage
    assert check(metered) is None
    for bad in ({'balanceUsd': True}, {'balanceUsd': -1}, {'lowBalanceUsd': '0'}, {'lowBalanceUsd': None}):
        assert metered.patch(TASK, json=bad).status_code == 400
    assert metered.patch('/api/tasks/backup', json={'balanceUsd': 12}).status_code == 400
    usage.record(receipt())
    metered.patch(TASK, json={'balanceUsd': .08, 'lowBalanceUsd': .04}).raise_for_status()
    assert check(metered)['level'] == 'ok'
    usage.record(receipt())
    assert check(metered)['level'] == 'warning'
    assert metered.get(PATH).json()['balance']['estimatedUsd'] == .0398
    monkeypatch.setattr('app.services.llm_usage.utcnow', lambda: NOW + timedelta(days=31))
    usage.record(receipt())
    assert check(metered)['level'] == 'error'
    assert metered.get(PATH).json()['total']['calls'] == 1
    metered.patch(TASK, json={'balanceUsd': 2}).raise_for_status()
    assert metered.get(PATH).json()['balance']['estimatedUsd'] == 2
    metered.patch(TASK, json={'balanceUsd': None}).raise_for_status()
    assert check(metered) is None


def test_provider_quota_failure_distinct_from_rate_limit_and_clears_after_success(metered, monkeypatch):
    model = metered.app.state.copilot.model
    for code, blocked in [('rate_limit_exceeded', False), ('credit_balance_exhausted', True)]:
        monkeypatch.setattr(requests, 'post', lambda *a, **kw: response({'error': {'code': code}}, 429))
        with pytest.raises(RemoteError):
            model.describe([])
        assert bool(check(metered)) == blocked
    assert check(metered)['level'] == 'error'
    assert metered.get(PATH).json()['balance']['quotaBlocked']
    monkeypatch.setattr(requests, 'post', lambda *a, **kw: response(receipt() | {'status': 'completed', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps({'description': 'ok'})}]}]}))
    assert model.describe([]) == 'ok'
    assert check(metered) is None
    assert metered.get(PATH).json()['total']['failed'] == 2


def test_agent_usage_receipts_do_not_enter_business_payload(metered, monkeypatch):
    cp = metered.app.state.copilot

    def invoke(packet):
        assert packet['includeUsage']
        return {'answer': 'ok', '_usage': [receipt(), receipt()]}

    monkeypatch.setattr(cp.aae, 'invoke', invoke)
    assert cp._invoke({}) == {'answer': 'ok'}
    assert metered.get(PATH).json()['total']['costUsd'] == .0804


@pytest.mark.integration
def test_real_mongo_metering_and_multi_project_indexes(settings, real_db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_app
    from test_recommendations import create

    monkeypatch.setattr('app.services.recommendations.Recommendations.start', lambda self: None)
    with TestClient(create_app(replace(settings, **CONFIG), real_db), headers=OWNER) as c:
        cp = c.app.state.copilot
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda _: cp.usage.record(receipt()), range(12)))
        assert c.get(PATH).json()['total']['calls'] == 12
        c.patch(TASK, json={'balanceUsd': 5}).raise_for_status()
        cp.usage.record(receipt())
        assert c.get(PATH).json()['balance']['estimatedUsd'] == 4.9598
        doc = create(c)
        c.post('/api/copilot/projects', json={'versionId': doc['versionId'], 'projects': ['甲组', '乙组']}).raise_for_status()
        assert c.get('/api/documents', params={'q': '乙组'}).json()['documents'][0]['projects'] == ['甲组', '乙组']
        assert all(p['sources'][0]['versionId'] == doc['versionId'] for p in cp.state.project_list())
