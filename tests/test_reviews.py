from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from pymongo.errors import AutoReconnect

from app.config import _token_hashes
from app.main import create_app
from conftest import upload
from test_analysis import ASSISTANT, OWNER, create, put_analysis, secured  # noqa: F401

PROJECTS = '/api/projects'
REPORT = '/api/reviews'
NOW = datetime(2026, 12, 31, 16, 0, tzinfo=timezone.utc)


def add_project(client, *words, key='test-project-key'):
    r = client.post(PROJECTS, json={'name': '工具验证', 'keywords': list(words)},
                    headers={'Idempotency-Key': key})
    assert r.status_code == 200, r.text
    return r.json()['project']


def mark(client, project, document, key='test-marker-key', **kwargs):
    payload = {'documentId': document['id'], 'versionId': document['versionId'],
               'kind': 'decision', 'reason': '先自用', 'nextStep': '试一次后收集反馈', **kwargs}
    return client.post(f"{PROJECTS}/{project['id']}/entries", json=payload, headers={'Idempotency-Key': key})


def event(client, title, start, captured='2027-02-01T00:00:00Z'):
    state = client.app.state
    content = title if not start else f'{title}\n开始：{start}'
    doc, _ = state.ingest.ingest(content, [], kind='google_calendar', captured_at=captured)
    target = None if not start else {'precision': 'minute' if 'T' in start else 'day', 'value': start}
    state.analysis.put_target_time(doc['_id'], {'versionId': doc['_id'], 'targetTime': target})
    return doc['_id']


@pytest.mark.parametrize('method,url', [
    ('GET', REPORT), ('GET', PROJECTS), ('POST', PROJECTS), ('GET', PROJECTS + '/a'),
    ('POST', PROJECTS + '/a/entries'),
])
def test_review_privacy(client, secured, method, url):
    assert client.request(method, url).status_code == 403
    assert secured.request(method, url, headers=ASSISTANT).status_code == 403
    assert secured.request(method, url, headers={'Authorization': ''}).status_code == 401


def test_period_report_uses_server_week_and_event_dates(secured, monkeypatch):
    monkeypatch.setattr('app.services.reviews.utcnow', lambda: NOW)
    create(secured, '上周', captured='2026-12-27T15:59:59Z')
    doc = create(secured, '出行', captured='2026-12-27T16:00:00Z')
    assert put_analysis(secured, doc, tags=['出行', '安排']).is_success
    state = secured.app.state
    state.ingest.ingest('旧笔记', [], kind='import', captured_at='2027-01-03T15:59:59Z')
    state.ingest.ingest('自记', [], kind='manual', captured_at='2026-12-31T23:45:30Z')
    state.ingest.ingest('下周', [], kind='manual', captured_at='2027-01-03T16:00:00Z')
    first = event(secured, '  Weekly    Focus', '2026-12-28T00:00')
    second = event(secured, 'weekly focus', '2027-01-03T23:59')
    event(secured, '讨论', '2027-01-04', captured='2026-12-31T00:00:00Z')
    event(secured, '已取消：讨论', None, captured='2026-12-31T00:00:00Z')
    response = secured.get(REPORT)
    assert response.headers['cache-control'] == 'no-store'
    report = response.json()
    assert report['period'] == 'week' and report['timezone'] == 'Asia/Shanghai'
    assert (report['start'], report['end'], report['today']) == ('2026-12-28', '2027-01-03', '2027-01-01')
    assert report['counts'] == {'api': 1, 'manual': 1, 'import': 1, 'calendar': 2}
    assert [r['excerpt'] for r in report['records']] == ['旧笔记', '自记', '出行']
    assert {r['tag'] for r in report['topics']} == {'出行', '安排'}
    [group] = report['calendar']
    assert group['count'] == 2
    assert [r['documentId'] for r in group['records']] == [first, second]
    assert '2 条同名日程' in report['summary'] and '上周' not in report['summary']
    assert not report['truncated']
    month = secured.get(REPORT, params={'period': 'month', 'date': '2027-01-31'}).json()
    assert (month['start'], month['end']) == ('2027-01-01', '2027-01-31')
    assert month['counts'] == {'api': 0, 'manual': 2, 'import': 1, 'calendar': 2}
    feb = secured.get(REPORT, params={'period': 'month', 'date': '2024-02-24'}).json()
    assert feb['end'] == '2024-02-29' and not feb['records']


def test_complete_period_comparison_is_manually_written_only(secured, monkeypatch):
    monkeypatch.setattr('app.services.reviews.utcnow', lambda: NOW)
    for day in ['2026-10-31', '2026-11-12', '2026-11-18']:
        secured.app.state.ingest.ingest('随手记', [], kind='manual', captured_at=day + 'T04:00:00Z')
    create(secured, '自动导入', captured='2026-10-15T02:00:00Z')
    month = secured.get(REPORT, params={'period': 'month', 'date': '2026-11-28'}).json()
    assert '2 天手动记录' in month['summary'] and '比上月多 1 条' in month['summary']


@pytest.mark.parametrize('params', [
    {'date': '2027-02-29'}, {'period': 'year'}, {'date': '20261230'}, {'date': '9999-12-31'},
    {'date': '0001-01-01'}, {'date': '2026-W51-1'},
])
def test_report_validates_dates(secured, params):
    assert secured.get(REPORT, params=params).status_code == 400


def test_complete_title_grouping_and_private_calendar_fields(secured):
    prefix = '跨部门协作' * 30
    first = event(secured, prefix + '甲\n日历：隐藏日历名称', '2026-12-30')
    second = event(secured, prefix + '乙', '2026-12-31')
    project = add_project(secured, '跨部门')
    url = f"{PROJECTS}/{project['id']}"
    records = secured.get(url).json()['records']
    assert len(records) == 2 and all(row['excerpt'].startswith('跨部门') for row in records)
    assert all('隐藏' not in row['excerpt'] for row in records)
    data = secured.get(REPORT, params={'date': '2026-12-31'})
    groups = data.json()['calendar']
    assert len(groups) == 2 and '隐藏' not in data.text
    assert [group['records'][0]['versionId'] for group in groups] == [first, second]


@pytest.mark.parametrize('start,precision', [('2026-12-31T15:26', 'minute'), ('2026-12-31', 'day')])
def test_personal_postponement_does_not_move_calendar_history(secured, monkeypatch, start, precision):
    monkeypatch.setattr('app.services.target_time.utcnow', lambda: NOW)
    prefix = '会议\n日历：隐藏来源'
    root = event(secured, prefix, start)
    path = f'/api/documents/{root}/target-time'
    original = {'precision': precision, 'value': start}
    project = add_project(secured, '会议')
    # Simulate a pre-upgrade postponement with no separate eventTime.
    base = {'precision': 'day', 'value': '2027-01-10'}
    assert secured.put(path, json={'versionId': root, 'targetTime': base}).is_success
    for delay in [{'precision': 'day', 'value': '2027-02-21'}, {'precision': 'month', 'value': '2027-03'}]:
        payload = {'versionId': root, 'baseTargetTime': base, 'targetTime': delay}
        assert secured.patch(path, json=payload).is_success
        report = secured.get(REPORT, params={'period': 'month', 'date': '2026-12-01'}).json()
        assert report['counts']['calendar'] == 1
        row = report['calendar'][0]['records'][0]
        assert row['eventTime'] == original and row['targetTime'] == delay
        page = secured.get(f"{PROJECTS}/{project['id']}").json()
        assert page['records'][0] == row
        assert not secured.get(REPORT, params={'period': 'month', 'date': '2027-02-01'}).json()['calendar']
        base = delay


def test_concurrent_postponement_keeps_each_invitation_once(secured, monkeypatch):
    reviews = secured.app.state.reviews
    read = reviews._scheduled
    monkeypatch.setattr('app.services.target_time.utcnow', lambda: NOW)
    event(secured, '同名会议', '2026-12-29')
    root = event(secured, '同名会议', '2026-12-29')

    def postpone_after_first_read(field, bounds):
        results = read(field, bounds)
        if field == 'targetTime':
            secured.app.state.analysis.postpone_target_time(root, {
                'versionId': root, 'baseTargetTime': {'precision': 'day', 'value': '2026-12-29'},
                'targetTime': {'precision': 'day', 'value': '2027-01-10'}}, 'Asia/Shanghai')
        return results

    monkeypatch.setattr(reviews, '_scheduled', postpone_after_first_read)
    report = secured.get(REPORT, params={'date': '2026-12-29'}).json()
    assert report['counts']['calendar'] == 2
    assert len({r['versionId'] for r in report['calendar'][0]['records']}) == 2


def test_diary_event_is_linked_without_moving_its_capture_date(secured):
    doc = create(secured, '# 日记｜2026-12-27\n## 4. 明日计划\n- 去公园', captured='2026-12-28T00:00:00Z')
    secured.app.state.analysis.put_target_time(doc['id'], {
        'versionId': doc['versionId'], 'targetTime': None, 'onlyIfPending': True})
    assert not secured.get(REPORT, params={'date': '2026-12-27'}).json()['records']
    [item] = secured.get(REPORT, params={'date': '2026-12-28'}).json()['records']
    assert item['eventKind'] == 'diary'
    assert item['targetTime']['value'] == '2026-12-27' and item['planTime']['value'] == '2026-12-28'


def test_projects_match_public_fields_only_and_revoked_aliases_disappear(secured, db):
    project = add_project(secured, 'Travel API', 'C++', 'TRAVEL API', '公开释义')
    url = f"{PROJECTS}/{project['id']}"
    assert project['keywords'] == ['Travel API', 'C++', '公开释义']
    assert add_project(secured, 'Travel API', 'C++', '公开释义') == project
    changed = secured.post(PROJECTS, json={'name': '新名称', 'keywords': ['C++']},
                           headers={'Idempotency-Key': 'test-project-key'})
    assert changed.status_code == 409
    assert secured.get(PROJECTS).json()['projects'] == [project]
    first = create(secured, 'travel api 进展')
    second = create(secured, '无关键词')
    assert put_analysis(secured, second, aliases=['C++']).is_success
    f = upload(secured, b'image', 'screen.png', 'image/png')
    third = create(secured, file_ids=[f['id']])
    assert put_analysis(secured, third, description='截图', images=[{
        'fileId': f['id'], 'ocrText': 'C++', 'description': '文本'}]).is_success
    fourth = create(secured, '短称')
    create(secured, 'Travel 另外一个 API 和 C')
    event(secured, '周会\n日历：Travel API 私密名称', '2026-12-31')
    db.profile_items.insert_one({'_id': 'rule', 'kind': 'term', 'status': 'confirmed',
                                 'versionIds': [fourth['versionId']], 'value': '个人偏好', 'alias': '公开释义'})
    response = secured.get(url)
    assert response.headers['cache-control'] == 'no-store'
    by_id = {item['documentId']: item for item in response.json()['records']}
    assert set(by_id) == {first['id'], second['id'], third['id'], fourth['id']}
    assert by_id[third['id']]['excerpt'] == '截图'
    assert all(word not in response.text for word in ('个人偏好', '私密名称', 'fileId', 'ocrText', 'idempotencyKey'))
    db.profile_items.update_one({'_id': 'rule'}, {'$set': {'status': 'disabled'}})
    assert len(secured.get(url).json()['records']) == 3
    assert secured.get(url, params={'before': 'bad'}).status_code == 400


def test_append_only_decisions_reference_current_version_and_survive_edits(secured, db, monkeypatch):
    monkeypatch.setattr('app.services.reviews.utcnow', lambda: NOW)
    project = add_project(secured, '出差')
    url = f"{PROJECTS}/{project['id']}"
    doc = create(secured, '出差旧材料', captured='2026-10-02T00:00:00Z')
    assert mark(secured, project, doc, key='').status_code == 400
    entry = mark(secured, project, doc).json()['entry']
    assert entry['projectName'] == project['name'] and not entry['sourceChanged']
    assert entry['record']['excerpt'] == '出差旧材料'
    assert mark(secured, project, doc).json()['entry'] == entry
    assert mark(secured, project, doc, reason='改主意').status_code == 409
    assert secured.get(url).json()['records'] == []
    # Project entries use the date of the mark, not the capture date of a possibly old source.
    report = secured.get(REPORT).json()
    assert report['entries'] == [entry] and report['records'] == []
    assert '1 个项目新增 1 条决定' in report['summary']
    assert db.documents.count_documents({}) == 1 and db.project_entries.count_documents({}) == 1
    edited = secured.post(f"/api/documents/{doc['id']}/versions", json={
        'baseVersionId': doc['versionId'], 'content': '出差新方案'}).json()['document']
    assert mark(secured, project, doc, key='different-key').status_code == 409
    replay = mark(secured, project, doc).json()['entry']
    assert replay == entry | {'sourceChanged': True, 'record': None}
    response = secured.get(url)
    assert '出差旧材料' not in response.text and '出差旧材料' not in secured.get(REPORT).text
    assert response.json()['records'][0]['versionId'] == edited['versionId']
    for kind in ('progress', 'verification', 'paused'):
        assert mark(secured, project, edited, key='additional-' + kind, kind=kind).is_success
    assert len(secured.get(url).json()['entries']) == 4
    assert secured.get(url).json()['records'] == []


def test_project_and_marker_validation(secured):
    for payload in ({}, {'name': '项目', 'keywords': []}, {'name': '项目', 'keywords': ['']},
                    {'name': '项目', 'keywords': ['a'] * 13}, {'name': '项目', 'keywords': ['a\x00b']},
                    {'name': '项目', 'keywords': [42]}, {'name': ' ', 'keywords': ['词']}):
        assert secured.post(PROJECTS, headers={'Idempotency-Key': 'bad-fields'}, json=payload).status_code == 400
    assert secured.post(PROJECTS, json={'name': '项目', 'keywords': ['有效词']}).status_code == 400
    assert secured.get(PROJECTS + '/missing').status_code == 404
    project = add_project(secured, '词')
    doc = create(secured, '条目')
    for fields in ({'kind': 'unknown'}, {'versionId': None}, {'nextStep': '长' * 1001}, {'kind': []}):
        assert mark(secured, project, doc, **fields).status_code == 400
    assert mark(secured, project, doc, documentId='missing').status_code == 404
    assert mark(secured, project, doc, versionId='wrong').status_code == 409


def test_report_totals_and_project_match_pages_are_bounded(secured, monkeypatch):
    monkeypatch.setattr('app.services.reviews.MAX_ITEMS', 2)
    monkeypatch.setattr('app.services.reviews.MATCH_PAGE', 2)
    project = add_project(secured, '出行')
    url = f"{PROJECTS}/{project['id']}"
    docs = [create(secured, f'出行 {i}', captured='2026-12-29T01:30:00Z') for i in range(5)]
    for i in range(3):
        event(secured, '周会', f'2026-12-{28+i}')
    data = secured.get(REPORT, params={'date': '2026-12-29'}).json()
    assert data['counts'] == {'manual': 0, 'api': 5, 'import': 0, 'calendar': 3}
    assert data['truncated'] and len(data['records']) == data['calendar'][0]['count'] == 2
    ids = []
    params = {}
    for expected in [2, 2, 1]:
        page = secured.get(url, params=params).json()
        assert len(page['records']) == expected
        ids.extend(item['documentId'] for item in page['records'])
        params = {'before': page['nextCursor']}
    assert params['before'] is None and sorted(ids) == sorted(doc['id'] for doc in docs)


def test_project_write_database_error_never_returns_success(secured, db, monkeypatch):
    def failed(*args, **kwargs):
        raise AutoReconnect()

    monkeypatch.setattr(db.review_projects, 'insert_one', failed)
    response = secured.post(PROJECTS, headers={'Idempotency-Key': 'offline-test'},
                            json={'name': '试验', 'keywords': ['接口']})
    assert response.status_code == 503


def check_project_joins(client, monkeypatch):
    project = add_project(client, '行程 OCR')
    url = f"{PROJECTS}/{project['id']}"
    image = upload(client, b'example', 'sample.webp', 'image/webp')
    doc = create(client, '旅行截图', [image['id']], captured='2026-12-31T03:00:00Z')
    assert put_analysis(client, doc, images=[{
        'fileId': image['id'], 'ocrText': '行程 OCR', 'description': '预订'}]).is_success
    event(client, '例会', '2026-12-29T16:45')
    event(client, '例会', '2026-12-30T09:30')
    report = client.get(REPORT, params={'period': 'month', 'date': '2026-12-31'}).json()
    assert report['calendar'][0]['count'] == 2
    assert report['counts']['api'] == 1
    [item] = client.get(url).json()['records']
    assert item['documentId'] == doc['id']
    # Force the frequent-term path, including the nested OCR lookup and marker exclusion.
    monkeypatch.setattr('app.services.reviews.MAX_ANALYSIS_IDS', 0)
    assert client.get(url).json()['records'] == [item]
    return project, doc


def test_project_ocr_lookup_paths(secured, monkeypatch):
    project, doc = check_project_joins(secured, monkeypatch)
    assert mark(secured, project, doc).is_success
    assert not secured.get(f"{PROJECTS}/{project['id']}").json()['records']


@pytest.mark.integration
def test_review_mongo_joins_and_concurrent_annotations(settings, real_db, monkeypatch):
    config = replace(settings, api_token_hashes=_token_hashes('test-owner'),
                     assistant_token_hashes=_token_hashes('test-assistant'))
    with TestClient(create_app(config, real_db)) as client:
        client.headers.update(OWNER)
        project, doc = check_project_joins(client, monkeypatch)
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: mark(client, project, doc), range(6)))
        assert all(r.status_code == 200 for r in replies)
        assert len({r.json()['entry']['id'] for r in replies}) == 1
        page = client.get(f"{PROJECTS}/{project['id']}").json()
        assert len(page['entries']) == 1 and not page['records']
