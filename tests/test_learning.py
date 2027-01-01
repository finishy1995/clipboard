"""Owner-controlled private evidence and explicitly scoped historical aliases."""
from __future__ import annotations

import pytest

from conftest import upload
from test_analysis import ASSISTANT, analysis_path, create, put_analysis, secured  # noqa: F401
from test_feedback import PROFILE, apply, ask, respond

OWNER = '/api/profile'
TERM = {'kind': 'term', 'term': 'DM', 'alias': 'Discovery Meeting', 'scope': 'calendar',
        'context': '仅限组织内的业务日历', 'value': '临时课堂术语示例'}


def add(client, fields=TERM, key=None):
    response = client.post(OWNER, headers={'Idempotency-Key': key} if key else {}, json=fields)
    assert response.status_code == 200, response.text
    return response.json()['item']


def change(client, item, **fields):
    return client.patch(f"{OWNER}/{item['id']}", json={'revision': item['revision'], **fields})


def preview(client, item, **fields):
    return client.post(f"{OWNER}/{item['id']}/preview", json={'revision': item['revision'], **fields})


def publish(client, item, docs):
    return client.post(f"{OWNER}/{item['id']}/apply",
                       json={'revision': item['revision'], 'versionIds': [doc['versionId'] for doc in docs]})


def search(client, q, **fields):
    result = client.get('/api/documents', params={'q': q, 'section': 'all', **fields})
    assert result.status_code == 200, result.text
    return result.json()['documents']


def evidence(client):
    return client.get(PROFILE, headers=ASSISTANT).json()['evidence']


def calendar(client, title):
    doc, _ = client.app.state.ingest.ingest(title, [], kind='google_calendar')
    return client.app.state.documents.get(doc['_id'])


@pytest.mark.parametrize(('method', 'path'), [
    ('GET', ''), ('POST', ''), ('PATCH', '/test'), ('POST', '/test/preview'), ('POST', '/test/apply'),
])
def test_private_owner_controls_are_never_anonymous_or_assistant(client, secured, method, path):
    assert client.request(method, OWNER + path, json={}).status_code == 403
    assert secured.request(method, OWNER + path, json={}, headers=ASSISTANT).status_code == 403
    assert secured.request(method, OWNER + path, json={}, headers={'Authorization': ''}).status_code == 401


def test_owner_observations_are_private_and_active(secured):
    create(secured, '时间记录与整理')
    fields = {'kind': 'observation', 'context': '追问时间', 'value': '可能希望看到具体文字'}
    item = add(secured, fields, 'profile-123')
    assert add(secured, fields, 'profile-123') == item
    assert item['status'] == 'confirmed' and item['confirmedAt'] and item['protected']
    conflict = secured.post(OWNER, headers={'Idempotency-Key': 'profile-123'}, json=fields | {'value': '其他'})
    assert conflict.status_code == 409
    assert evidence(secured) and not search(secured, '具体文字')
    assert preview(secured, item).status_code == 409
    edit = change(secured, item, status='confirmed', kind='preference', value='希望附相关短句')
    assert edit.status_code == 200
    saved = edit.json()['item']
    assert saved['confirmedAt'] and saved['revision'] > item['revision']
    assert change(secured, item, value='迟到写入').status_code == 409
    assert evidence(secured)[0]['observations'][0]['value'] == '希望附相关短句'
    assert not search(secured, '相关短句')
    assert preview(secured, saved).status_code == 409
    assert change(secured, saved, status='disabled').status_code == 200
    assert not evidence(secured)
    response = secured.get(OWNER)
    assert response.headers['cache-control'] == 'no-store'
    assert response.json()['items'][0]['status'] == 'disabled'


def test_historical_answer_correction_preserves_original_and_other_evidence(secured, db):
    doc = calendar(secured, 'DM - 示例客户')
    question = ask(secured, doc, 'DM 指什么？')
    respond(secured, question, action='answer', text='Discovery Meeting')
    observations = [{'key': 'sales-calendar-shorthand', 'context': '销售日历',
                     'value': '「DM」指 Discovery Meeting。'},
                    {'key': 'clarification-preference', 'context': '整理', 'value': '附上相关原文'}]
    apply(secured, question, {'analysis': None, 'observations': observations})
    saved = db.assistant_questions.find_one({'_id': question['id']})
    raw, pref = secured.get(OWNER).json()['items']
    assert raw['sourceAnswer'] == 'Discovery Meeting'
    assert raw['documentId'] == doc['id'] and raw['question'] == question['question']
    assert raw['kind'] == 'term' and raw['term'] == 'DM' and raw['alias'] == 'Discovery Meeting'
    assert raw['scope'] == 'calendar' and raw['revision'] == 0
    assert pref['kind'] == 'preference'
    assert preview(secured, raw).status_code == 409  # the owner must first review the inferred split
    revised = change(secured, raw, alias='Demo Meeting').json()['item']
    assert change(secured, raw, status='disabled').status_code == 409
    assert evidence(secured)[0]['observations'][0]['value'] == 'DM 指 Demo Meeting'
    assert change(secured, revised, status='disabled').status_code == 200
    assert evidence(secured)[0]['observations'] == [observations[1]]
    assert db.assistant_questions.find_one({'_id': question['id']}) == saved


def test_scoped_preview_replay_and_revoke_preserve_manual_search_data(secured, db):
    item = add(secured)
    chosen = calendar(secured, 'DM - 火星\n开始：2026-10-01')
    other = calendar(secured, 'DM / 金星')
    wrong_scope = create(secured, 'DM - 非日历')
    for title in ['ADM - 其他', '已取消：DM - 测试', 'DMZ 演示', '其他\n地点：DM', 'dm - 不匹配']:
        calendar(secured, title)
    already = calendar(secured, 'DM - 已有手工别名')
    put_analysis(secured, already, aliases=['Discovery Meeting'])
    put_analysis(secured, chosen, tags=['保留'], aliases=['会议'])
    before = db.document_analysis.find_one({'_id': chosen['versionId']})
    response = preview(secured, item)
    assert response.headers['cache-control'] == 'no-store'
    candidates = response.json()['candidates']
    assert {row['versionId'] for row in candidates} == {chosen['versionId'], other['versionId']}
    assert all('开始' not in row['excerpt'] for row in candidates)
    assert publish(secured, item, [chosen, wrong_scope]).status_code == 409
    assert not search(secured, '火星 Discovery')
    assert publish(secured, item, [chosen]).json()['applied'] == 1
    replay = publish(secured, item, [chosen]).json()
    assert replay['applied'] == 0 and replay['skipped'] == 1 and replay['item']['appliedCount'] == 1
    assert preview(secured, item).json()['candidates'][0]['versionId'] == other['versionId']
    assert search(secured, '火星 discovery meeting')[0]['id'] == chosen['id']
    assert not search(secured, '临时课堂') and not search(secured, '组织内')
    assert change(secured, item, status='disabled').status_code == 200
    assert publish(secured, item, [other]).status_code == 409
    assert [d['id'] for d in search(secured, 'Discovery')] == [already['id']]
    assert db.document_analysis.find_one({'_id': chosen['versionId']}) == before


def test_aliases_work_for_pending_analyzed_pinned_and_new_versions(secured, db):
    image = upload(secured, b'example', 'sample.jpg', 'image/jpeg')
    docs = [create(secured, 'DM 首次接触', [image['id']]), create(secured, 'DM 回访')]
    item = add(secured, TERM | {'scope': 'notes'})
    fields = {'tags': ['沟通'], 'aliases': ['首次'], 'images': [
        {'fileId': image['id'], 'ocrText': 'Harbor', 'description': '活动截图'}]}
    previous = put_analysis(secured, docs[0], **fields).json()
    secured.patch(f"/api/documents/{docs[0]['id']}/pin", json={'pinned': True})
    assert publish(secured, item, docs).json()['applied'] == 2
    assert secured.get(analysis_path(docs[0])).json()['analysis'] == previous['analysis']
    assert secured.get(analysis_path(docs[1])).json()['analysis'] is None
    [pending] = search(secured, '回访 Discovery')
    assert pending['analyzed'] is False
    assert pending['searchMatches'] == ['Discovery Meeting']
    [pinned] = search(secured, 'Harbor Discovery', section='pinned')
    assert pinned['searchMatches'] == ['Harbor', 'Discovery Meeting']
    changed = change(secured, item, alias='Demo Meeting').json()['item']
    assert changed['appliedCount'] == 0 and not search(secured, 'Discovery')
    assert publish(secured, changed, docs).json()['applied'] == 2
    assert len(search(secured, 'Demo Meeting')) == 2
    doc = docs[1]
    edit = secured.post(f"/api/documents/{doc['id']}/versions",
                        json={'content': 'DM 新版', 'baseVersionId': doc['versionId']}).json()['document']
    assert not search(secured, '新版 Demo')
    assert preview(secured, changed).json()['candidates'][0]['versionId'] == edit['versionId']
    assert db.document_analysis.find_one({'_id': docs[0]['versionId']})['images'] == fields['images']


def test_recheck_versions_scope_and_ambiguity_before_publication(secured):
    a = add(secured, TERM | {'scope': 'notes'})
    b = add(secured, TERM | {'scope': 'notes', 'alias': 'Direct Message'})
    old, other = create(secured, 'DM 旧版'), create(secured, 'DM 私信')
    assert len(preview(secured, a).json()['candidates']) == 2
    secured.post(f"/api/documents/{old['id']}/versions",
                 json={'content': '修订版', 'baseVersionId': old['versionId']})
    assert publish(secured, a, [old, other]).status_code == 409
    assert publish(secured, b, [other]).json()['applied'] == 1
    assert publish(secured, a, [other]).status_code == 409
    assert not preview(secured, a).json()['candidates']
    assert not search(secured, 'Discovery')


def test_owner_and_preview_pagination(secured):
    items = [add(secured, {'kind': 'preference', 'context': '示例', 'value': str(i)}) for i in range(21)]
    rule = add(secured, TERM | {'scope': 'notes'})
    page = secured.get(OWNER).json()
    assert len(page['items']) == 20
    rest = secured.get(OWNER, params={'before': page['nextCursor']}).json()
    assert not rest['nextCursor']
    assert {r['id'] for r in page['items'] + rest['items']} == {i['id'] for i in [rule, *items]}
    docs = [create(secured, f'DM 编号 {i}') for i in range(51)]
    first = preview(secured, rule).json()
    assert len(first['candidates']) == 50
    second = preview(secured, rule, before=first['nextCursor']).json()
    assert second['nextCursor'] is None and len(second['candidates']) == 1
    assert publish(secured, rule, docs).status_code == 400
    assert publish(secured, rule, first['candidates']).json()['applied'] == 50
    assert preview(secured, rule).json() == second


@pytest.mark.parametrize('fields', [{'term': '1113'}, {'term': 'a'}, {'term': 'D.*'}, {'alias': 'DM'},
                                    {'alias': 'a@example.com'}, {'scope': 'all'}, {'value': ''},
                                    {'kind': []}, {'status': 'confirmed'}])
def test_restrict_invalid_rules(secured, fields):
    assert secured.post(OWNER, json=TERM | fields).status_code == 400


def test_historical_calendar_series_keeps_previous_aliases_and_retries_are_safe(secured):
    docs = [calendar(secured, f'DM - 样例 {i}') for i in range(30)]
    for doc in docs[:9]:
        put_analysis(secured, doc, aliases=[TERM['alias']])
    assert len(search(secured, TERM['alias'], limit=100)) == 9
    item = add(secured)
    candidates = preview(secured, item).json()['candidates']
    assert len(candidates) == 21
    assert publish(secured, item, candidates).json()['applied'] == 21
    assert preview(secured, item).json()['candidates'] == []
    assert publish(secured, item, candidates).json()['applied'] == 0
    query = {'q': 'Discovery Meeting', 'section': 'all', 'limit': 20}
    first = secured.get('/api/documents', params=query).json()
    second = secured.get('/api/documents', params=query | {'before': first['nextCursor']}).json()
    assert not second['nextCursor']
    assert {row['id'] for row in first['documents'] + second['documents']} == {d['id'] for d in docs}
    disabled = change(secured, item, status='disabled').json()['item']
    assert len(search(secured, TERM['alias'], limit=100)) == 9
    active = change(secured, disabled, status='confirmed').json()['item']
    assert len(preview(secured, active).json()['candidates']) == 21
