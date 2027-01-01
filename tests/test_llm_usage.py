"""Official usage and cost responses. No provider keys or customer traffic in tests."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests

from test_recommendations import CONFIG, OWNER, response

PATH = '/api/copilot/usage'
TASK = '/api/tasks/analysis'
NOW = datetime(2027, 1, 1, 23, 12, tzinfo=timezone.utc)
MIDNIGHT = NOW.replace(hour=0, minute=0)


@pytest.fixture
def metered(make_client, monkeypatch):
    monkeypatch.setattr('app.services.llm_usage.utcnow', lambda: NOW)
    monkeypatch.setattr('app.services.recommendations.Recommendations.start', lambda self: None)
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **kw: pytest.fail('unexpected HTTP'))
    c = make_client(**CONFIG, openai_admin_key='admin-fixture', openai_usage_project_id='project1',
                    openai_usage_api_key_id='key-id')
    c.headers.update(OWNER)
    return c


def page(at, rows, cursor=None):
    return response({'object': 'page', 'data': [{'start_time': int(at.timestamp()), 'results': rows}],
                     'has_more': bool(cursor), 'next_page': cursor})


def cost(kind, value):
    return {'amount': {'value': value, 'currency': 'usd'}, 'list_amount': {'value': 1234, 'currency': 'usd'},
            'token_type': kind}


def usage(n):
    return {'input_tokens': n, 'input_cached_tokens': 30, 'input_cache_write_tokens': 20,
            'output_tokens': 40, 'num_model_requests': 2}


def test_unconfigured_does_not_report_false_zeros_and_retired_settings_are_inert(client, metered, make_client, db):
    assert client.get(PATH).status_code == 403
    assert metered.get(PATH, headers={'Authorization': 'Bearer test-helper'}).status_code == 403
    c = make_client(**CONFIG)
    c.headers.update(OWNER)
    db.llm_usage.insert_one({'calls': 123, 'cost': 45000000})
    db.task_settings.insert_one({'_id': 'analysis', 'balanceUsd': 0, 'lowBalanceUsd': 123})
    assert c.get(PATH).json() == {'configured': False}
    assert 'balance' not in c.get('/api/tasks').text.lower()
    assert '模型余额' not in c.get('/api/status').text
    for field in ('balanceUsd', 'lowBalanceUsd', 'openai_admin_key', 'baseUrl'):
        assert c.patch(TASK, json={field: 1}).status_code == 400


def test_official_stats_exact_filters_pagination_cache_and_billed_amount(metered, db, monkeypatch):
    requests_made = []
    first = MIDNIGHT - timedelta(days=29)

    def get(url, **kw):
        assert kw['allow_redirects'] is False and kw['timeout']
        assert kw['headers'] == {'Authorization': 'Bearer admin-fixture'}
        p = kw['params']
        requests_made.append((url, p))
        assert p['project_ids'] == 'project1' and p['api_key_ids'] == 'key-id'
        assert p['end_time'] == int(NOW.timestamp()) + 1
        if p['bucket_width'] == '1h':
            assert p['limit'] == 24 and p['start_time'] == int(MIDNIGHT.timestamp())
            return page(NOW.replace(minute=0), [usage(120)])
        assert p['limit'] == 30 and p['start_time'] == int(first.timestamp())
        if url == 'https://api.openai.com/v1/organization/costs':
            assert p['group_by'] == 'line_item'
            if 'page' in p:
                assert p['page'] == 'cost-2'
                return page(MIDNIGHT, [cost('input_cache_write_12h', .12), cost(None, -.09)])
            return page(first, [cost('input', .03), cost('input_cached', .01),
                                cost('input_cache_write_30m', .04), cost('output', .09)], 'cost-2')
        assert url == 'https://api.openai.com/v1/organization/usage/completions'
        if 'page' in p:
            assert p['page'] == 'usage-2'
            return page(MIDNIGHT, [usage(120)])
        return page(first, [usage(100), {'input_tokens': 10, 'output_tokens': 0, 'num_model_requests': 1,
                                        'input_cache_write_30m_tokens': 1, 'input_cache_write_12h_tokens': 2}],
                    'usage-2')

    monkeypatch.setattr(requests, 'get', get)
    db.llm_usage.insert_one({'calls': 9999, 'cost': 876500000})
    result = metered.get(PATH)
    assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
    assert not any(s in result.text for s in ('admin-fixture', 'project1', 'key-id', 'balance', 'estimated'))
    data = result.json()
    assert data['configured'] and data['scope'] == '指定密钥' and data['timezone'] == 'UTC'
    assert len(data['days']) == 30 and len(data['hours']) == 24
    assert data['days'][0]['label'] == '2026-12-03' and data['days'][-1]['label'] == '2027-01-01'
    assert data['hours'][-1] == {'label': '01-01 23:00', 'tokens': 160, 'calls': 2}
    assert data['total'] == {'calls': 5, 'tokens': 310, 'costUsd': .20}
    assert data['days'][1]['costUsd'] == 0 and data['otherCostUsd'] == -.09
    assert data['categories'] == {'input': {'tokens': 127, 'costUsd': .03},
                                  'output': {'tokens': 80, 'costUsd': .09},
                                  'cacheRead': {'tokens': 60, 'costUsd': .01},
                                  'cacheWrite': {'tokens': 43, 'costUsd': .16}}
    assert metered.get(PATH).json() == data and len(requests_made) == 5
    assert metered.get(PATH + '?refresh=true').is_success and len(requests_made) == 10
    assert db.llm_usage.count_documents({}) == 1


@pytest.mark.parametrize('bad', [
    response({'secret': 'admin-fixture'}, 403), response({}, 429), response({}, 302), response({}),
    page(MIDNIGHT, [usage(1)]), page(MIDNIGHT, [], 'repeated'), requests.Timeout('admin-fixture'),
])
def test_usage_failure_is_visible_without_secrets_or_estimates(metered, monkeypatch, bad):
    call = Mock(side_effect=bad) if isinstance(bad, Exception) else Mock(return_value=bad)
    monkeypatch.setattr(requests, 'get', call)
    result = metered.get(PATH)
    assert result.status_code == 502 and 'admin-fixture' not in result.text
    assert 'total' not in result.json() and 'OpenAI' in result.json()['error']
    assert call.call_count <= 2


def test_cost_failure_or_unknown_currency_never_becomes_zero(metered, monkeypatch):
    for bad in (response({}, 401), page(MIDNIGHT, [{'amount': {'currency': 'eur', 'value': 1}}]),
                page(MIDNIGHT, [cost('input', None)])):
        monkeypatch.setattr(requests, 'get', Mock(side_effect=[page(MIDNIGHT, [usage(120)]), bad]))
        assert metered.get(PATH).status_code == 502


def test_parallel_readers_share_one_fetch_hourly_failure_keeps_daily_data(metered, monkeypatch):
    get = Mock(side_effect=[page(MIDNIGHT, [usage(120)]), page(MIDNIGHT, [cost(None, .08)]), response({}, 500)])
    monkeypatch.setattr(requests, 'get', get)
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(lambda _: metered.app.state.copilot.usage.report(), range(8)))
    assert get.call_count == 3
    for data in reports:
        assert data['total']['costUsd'] == .08 and not data['hours']
        assert data['categories']['input']['costUsd'] is None


@pytest.mark.parametrize('rows, expected', [([], None), ([cost('input', 0)], 0.)])
def test_official_empty_cost_rows_are_distinct_from_a_zero_charge(metered, monkeypatch, rows, expected):
    get = Mock(side_effect=[page(MIDNIGHT, [usage(120)]), page(MIDNIGHT, rows), page(MIDNIGHT, [])])
    monkeypatch.setattr(requests, 'get', get)
    data = metered.get(PATH).json()
    assert data['total']['calls'] == 2
    assert data['total']['costUsd'] == data['days'][-1]['costUsd'] == expected
    assert data['categories']['input']['costUsd'] == expected


def test_agent_usage_receipts_ignored(metered, monkeypatch, db):
    cp = metered.app.state.copilot

    def invoke(packet):
        assert 'includeUsage' not in packet
        return {'answer': 'ok', '_usage': [{'model': 'irrelevant'}]}

    monkeypatch.setattr(cp.aae, 'invoke', invoke)
    assert cp._invoke({}) == {'answer': 'ok'}
    assert db.llm_usage.find_one() is None



def poe_row(uid, created=NOW, **fields):
    return {'query_id': uid, 'usage_type': 'API', 'creation_time': int(created.timestamp()) * 1_000_000,
            'cost_points': 34, 'cost_usd': '0.0035', 'api_key_name': 'private-key-name',
            'cost_breakdown_in_points': {'Input': '12 points (1,000 tokens)', 'Output': '1 point (1 token)',
                                         'Cache discount': '-5 points (200 tokens)',
                                         'Cache write': '10 points (600 tokens)', 'Total': '34 points'}} | fields


def poe_page(*rows, more=False):
    return response({'has_more': more, 'data': list(rows), 'length': len(rows)})


@pytest.fixture
def reporters(make_client, monkeypatch):
    from app.config import ModelProvider

    monkeypatch.setattr('app.services.llm_usage.utcnow', lambda: NOW)
    monkeypatch.setattr('app.services.recommendations.Recommendations.start', lambda self: None)
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **kw: pytest.fail('unexpected HTTP'))

    def create(*keys, official=False):
        others = (ModelProvider('poe', 'elsewhere', 'https://api.poe.com.invalid/v1', 'x', 'chat', True),)
        providers = tuple(ModelProvider('route' + str(i), key, 'https://api.poe.com/v1', 'model', 'chat_json', True)
                          for i, key in enumerate(keys))
        client = make_client(**CONFIG, model_providers=others + providers,
                             openai_admin_key='admin-fixture' if official else '')
        client.headers.update(OWNER)
        return client
    return create


def test_poe_history_filter_paging_boundaries_cache_and_dedup(reporters, monkeypatch):
    assert reporters().get(PATH).json() == {'configured': False}
    c = reporters('poe-secret', 'poe-secret', 'another-key')
    assert c.get(PATH, headers={'Authorization': 'Bearer test-helper'}).status_code == 403
    first = MIDNIGHT - timedelta(days=29)
    row = poe_row('first', first)
    calls = []

    def get(url, **kw):
        assert url == 'https://api.poe.com/usage/points_history'
        assert kw['allow_redirects'] is False and kw['timeout']
        p = kw['params']
        calls.append(kw['headers']['Authorization'])
        if 'starting_after' in p:
            assert p == {'limit': 100, 'starting_after': 'chat-id'}
            return poe_page(poe_row('recent'), row, poe_row('old', first - timedelta(seconds=1)), more=True)
        assert p == {'limit': 100}
        return poe_page(poe_row('future', NOW + timedelta(seconds=1)), poe_row('recent'),
                        poe_row('chat-id', usage_type='Chat', chat_name='private chat'), more=True)

    monkeypatch.setattr(requests, 'get', get)
    result = c.get(PATH)
    assert result.is_success and result.headers['cache-control'] == 'no-store'
    assert not any(value in result.text for value in ('poe-secret', 'chat-id', 'private', 'another-key', 'elsewhere'))
    body = result.json()
    assert body['total'] == {'calls': 2, 'costUsd': .007, 'tokens': 2002}
    assert body['providers']['poe']['points'] == 68
    assert body['days'][0]['tokens'] == body['days'][-1]['tokens'] == 1001
    assert sum(h['calls'] for h in body['hours']) == 1
    assert {k: v['tokens'] for k, v in body['categories'].items()} == {
        'input': 400, 'output': 2, 'cacheRead': 400, 'cacheWrite': 1200}
    assert not body['errors'] and not body['missingTokens'] and not body['missingCost']
    assert c.get(PATH).json() == body
    assert calls == ['Bearer poe-secret'] * 2 + ['Bearer another-key'] * 2


@pytest.mark.parametrize('billed', [True, False])
def test_summary_includes_only_official_amounts_and_stays_aligned(reporters, monkeypatch, billed):
    c = reporters('poe-secret', official=True)

    def get(url, **kw):
        if url.startswith('https://api.poe.com/'):
            assert kw['headers']['Authorization'] == 'Bearer poe-secret'
            return poe_page(poe_row('1', creation_time=int(NOW.timestamp())))
        assert kw['headers']['Authorization'] == 'Bearer admin-fixture'
        if url.endswith('/costs'):
            return page(MIDNIGHT, [cost('input', '0.105')] if billed else [])
        return page(MIDNIGHT, [usage(120)])

    monkeypatch.setattr(requests, 'get', get)
    body = c.get(PATH).json()
    assert body['total'] == {'calls': 3, 'tokens': 1161, 'costUsd': .1085 if billed else .0035}
    assert body['days'][-1] == {'label': '2027-01-01', **body['total']}
    assert body['hours'][0]['calls'] == 2 and body['hours'][-1]['calls'] == 1
    assert body['providers']['openai']['total']['costUsd'] == (.105 if billed else None)
    assert body['missingCost'] == (0 if billed else 2)
    assert body['categories']['input'] == {'tokens': 270, 'costUsd': None}
    assert sum(v['tokens'] for v in body['categories'].values()) == body['total']['tokens']


@pytest.mark.parametrize('bad', [response({'secret': 'poe-secret'}, 403), response({}, 302),
                                 poe_page(more=True), poe_page(poe_row('id'), more=True),
                                 poe_page(poe_row('bad-price', cost_usd='NaN')), requests.Timeout('poe-secret')])
def test_bad_poe_page_is_not_counted_as_a_complete_bill(reporters, monkeypatch, bad):
    c = reporters('poe-secret', official=True)

    def get(url, **kw):
        if url.endswith('points_history'):
            if not kw['params'].get('starting_after'):
                return poe_page(poe_row('id'), more=True)
            if isinstance(bad, Exception):
                raise bad
            return bad
        return page(MIDNIGHT, [cost('output', '.05')] if url.endswith('costs') else [usage(120)])

    monkeypatch.setattr(requests, 'get', get)
    result = c.get(PATH)
    assert result.is_success and 'poe-secret' not in result.text
    body = result.json()
    assert set(body['errors']) == {'poe'} and set(body['providers']) == {'openai'}
    assert body['total'] == {'calls': 2, 'tokens': 160, 'costUsd': .05}
    assert reporters('poe-secret').get(PATH).status_code == 502


def test_openai_failure_poe_missing_price_and_non_token_charges_are_visible(reporters, monkeypatch):
    c = reporters('poe-secret', official=True)

    def get(url, **kw):
        if url.endswith('points_history'):
            return poe_page(poe_row('a', cost_usd=None), poe_row('b', cost_breakdown_in_points={}),
                            poe_row('c', usage_type='Canvas App'))
        return response({}, 401)

    monkeypatch.setattr(requests, 'get', get)
    body = c.get(PATH).json()
    assert set(body['errors']) == {'openai'}
    assert body['total'] == {'calls': 2, 'tokens': 1001, 'costUsd': .0035}
    assert body['missingCost'] == body['missingTokens'] == 1


@pytest.mark.integration
def test_real_mongo_routing_quota_and_multi_project_indexes(settings, real_db, monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.services.memory_providers import RemoteError
    from test_recommendations import create, generated

    monkeypatch.setattr('app.services.recommendations.Recommendations.start', lambda self: None)
    with TestClient(create_app(replace(settings, **CONFIG), real_db), headers=OWNER) as c:
        cp = c.app.state.copilot
        policy = {'multiActive': True, 'providers': [{'id': 'openai', 'enabled': True, 'priority': 1}]}
        c.patch(TASK, json=policy).raise_for_status()
        assert real_db.task_settings.find_one({'_id': 'analysis'})['providers'] == policy['providers']
        monkeypatch.setattr(requests, 'post', Mock(side_effect=[
            response({'error': {'code': 'credit_balance_exhausted'}}, 429), generated({'description': '正常'})]))
        with pytest.raises(RemoteError):
            cp.model.describe([])
        assert '额度耗尽' in c.get('/api/status').text
        assert cp.model.describe([]) == '正常'
        assert '额度耗尽' not in c.get('/api/status').text
        doc = create(c)
        c.post('/api/copilot/projects', json={'versionId': doc['versionId'], 'projects': ['甲组', '乙组']}).raise_for_status()
        assert c.get('/api/documents', params={'q': '乙组'}).json()['documents'][0]['projects'] == ['甲组', '乙组']
        assert all(p['sources'][0]['versionId'] == doc['versionId'] for p in cp.state.project_list())
