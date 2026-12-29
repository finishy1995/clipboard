from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.config import Settings, _token_hashes

from conftest import upload

OWNER = {'Authorization': 'Bearer test-owner'}
ASSISTANT = {'Authorization': 'Bearer test-assistant'}


@pytest.fixture
def secured(make_client):
    client = make_client(api_token_hashes=_token_hashes('test-owner'),
                         assistant_token_hashes=_token_hashes('test-assistant'))
    client.headers.update(OWNER)
    return client


def create(client, content='', file_ids=None, captured=None):
    body = {'content': content, 'fileIds': file_ids or []}
    if captured:
        body['capturedAt'] = captured
    response = client.post('/api/ingest', json=body)
    assert response.status_code == 201, response.text
    return response.json()['document']


def analysis_path(document):
    return f"/api/documents/{document['id']}/analysis"


def put_analysis(client, document, **fields):
    return client.put(analysis_path(document), headers=ASSISTANT, json={'versionId': document['versionId'], **fields})


def post_note(client, document, key='test-note-one', **fields):
    return client.post(f'{analysis_path(document)}/notes', headers=ASSISTANT | {'Idempotency-Key': key},
                       json={'versionId': document['versionId'], **fields})


def test_assistant_requires_distinct_owner_credentials():
    hashes = _token_hashes('test-key')
    with pytest.raises(ValueError, match='需要同时配置'):
        Settings(assistant_token_hashes=hashes)
    with pytest.raises(ValueError, match='不同的凭据'):
        Settings(api_token_hashes=hashes, assistant_token_hashes=hashes)


def test_assistant_can_read_current_records_and_files_but_not_edit(secured, db):
    attachment = upload(secured, b'example', 'test.png', 'image/png')
    orphan = upload(secured, b'orphan', 'other.png', 'image/png')
    document = create(secured, file_ids=[attachment['id']])
    path = f"/api/documents/{document['id']}"
    file_path = f"/api/files/{attachment['id']}/content"

    assert secured.get(f'{path}/analysis', headers=ASSISTANT).json() == {
        'versionId': document['versionId'], 'analysis': None}
    assert secured.get(path, headers=ASSISTANT).status_code == 200
    assert secured.get(file_path, headers=ASSISTANT | {'Range': 'bytes=0-2'}).content == b'exa'
    assert secured.get(f"/api/files/{orphan['id']}/content", headers=ASSISTANT).status_code == 404
    db.files.update_one({'_id': orphan['id']}, {'$set': {'docId': document['id']}})
    assert secured.get(f"/api/files/{orphan['id']}/content", headers=ASSISTANT).status_code == 404

    for method, endpoint in [('POST', '/api/ingest'), ('GET', f'{path}/versions'),
                             ('POST', f'{path}/versions'), ('PATCH', f'{path}/pin'),
                             ('POST', f"{path}/versions/{document['versionId']}/restore"),
                             ('POST', '/api/uploads'), ('GET', '/api/status')]:
        assert secured.request(method, endpoint, headers=ASSISTANT).status_code == 403
    assert secured.get(path, headers={'Authorization': ''}).status_code == 401


def test_analysis_requires_auth_even_when_legacy_reads_are_open(client):
    document = create(client, '文本')
    assert client.get('/api/documents').status_code == 200
    assert client.get(analysis_path(document)).status_code == 401
    assert put_analysis(client, document).status_code == 401


def test_all_feed_paginates_pinned_and_unpinned_by_revision_time(secured):
    old = create(secured, '旧', captured='2025-01-01T00:00:00Z')
    middle = create(secured, '中', captured='2025-01-02T00:00:00Z')
    recent = create(secured, '新', captured='2025-01-03T00:00:00Z')
    assert secured.patch(f"/api/documents/{old['id']}/pin", json={'pinned': True}).status_code == 200
    assert put_analysis(secured, middle, tags=['测试']).status_code == 200

    params = {'section': 'all', 'limit': 1}
    seen = []
    while True:
        response = secured.get('/api/documents', params=params, headers=ASSISTANT)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend((doc['id'], doc['analyzed'], doc['pinned']) for doc in page['documents'])
        if not page['nextCursor']:
            break
        assert len(seen) < 4
        params['before'] = page['nextCursor']
    assert seen == [(recent['id'], False, False), (middle['id'], True, False), (old['id'], False, True)]


def test_search_matches_metadata_and_original_fields_before_paginating(secured, db):
    image = upload(secured, b'screenshot', 'IMG_1234.jpg', 'image/jpeg')
    older = create(secured, '出差 1208', [image['id']], captured='2025-01-01T00:00:00Z')
    recent = create(secured, '新出差记录', captured='2025-01-02T00:00:00Z')
    fields = {'tags': ['住宿'], 'aliases': ['房间号'], 'description': '会议后的酒店截图', 'images': [
        {'fileId': image['id'], 'ocrText': 'Blue Harbor Café', 'description': '蓝色招牌'}]}
    response = put_analysis(secured, older, **fields)
    assert response.status_code == 200, response.text
    assert put_analysis(secured, older, **fields).json() == response.json()
    assert db.documents.find_one({'_id': older['versionId']})['content'] == '出差 1208'
    assert put_analysis(secured, recent, tags=['住宿']).status_code == 200

    for query in ('房间号', 'blue harbor', '蓝色招牌', '会议后的酒店截图', '住宿 1208 IMG_1234', '出差 招牌'):
        body = secured.get('/api/documents', params={'section': 'latest', 'limit': 1, 'q': query}).json()
        assert [doc['id'] for doc in body['documents']] == [older['id']], query
        assert body['nextCursor'] is None
    page = secured.get('/api/documents', params={'section': 'latest', 'limit': 1, 'q': '住宿'}).json()
    assert page['documents'][0]['id'] == recent['id']
    page2 = secured.get('/api/documents', params={'section': 'latest', 'limit': 1, 'q': '住宿',
                                                'before': page['nextCursor']}).json()
    assert page2['documents'][0]['id'] == older['id']
    assert secured.patch(f"/api/documents/{older['id']}/pin", json={'pinned': True}).status_code == 200
    pinned = secured.get('/api/documents', params={'section': 'pinned', 'q': 'Harbor 招牌'}).json()
    assert [doc['id'] for doc in pinned['documents']] == [older['id']]
    assert pinned['documents'][0]['searchMatches'] == ['Blue Harbor Café', '蓝色招牌']
    assert secured.get('/api/documents', params={'q': 'Harbor 无关词'}).json()['documents'] == []
    assert secured.get('/api/documents', params={'q': '.*'}).json()['documents'] == []


def test_notes_are_append_only_and_idempotent_with_version_scoped_parents(secured):
    document = create(secured, '1208')
    other = create(secured, '1309')
    first = post_note(secured, document, content='可能是设备编号')
    assert first.status_code == 201, first.text
    replay = post_note(secured, document, content='可能是设备编号')
    assert replay.status_code == 200 and replay.json() == first.json()
    assert post_note(secured, document, content='不同内容').status_code == 409
    parent = first.json()['note']['id']
    nested = post_note(secured, document, key='test-note-two', parentNoteId=parent, content='等待用户确认')
    assert nested.status_code == 201 and nested.json()['note']['parentNoteId'] == parent
    assert post_note(secured, other, key='test-note-three', parentNoteId=parent, content='无效').status_code == 400
    notes = secured.get(f'{analysis_path(document)}/notes', headers=ASSISTANT).json()['notes']
    assert {note['id'] for note in notes} == {parent, nested.json()['note']['id']}
    assert secured.get('/api/documents', params={'q': '设备编号'}).json()['documents'] == []


def test_edits_hide_previous_analysis_and_reject_stale_writes(secured, db):
    document = create(secured, '1208')
    assert put_analysis(secured, document, aliases=['房间号']).status_code == 200
    assert post_note(secured, document, content='个人速记').status_code == 201
    revised = secured.post(f"/api/documents/{document['id']}/versions",
                           json={'content': '1309', 'baseVersionId': document['versionId']})
    assert revised.status_code == 201
    current = revised.json()['document']
    assert put_analysis(secured, document, tags=['旧标签']).status_code == 409
    assert post_note(secured, document, content='旧版本').status_code == 409
    assert secured.get(analysis_path(current), headers=ASSISTANT).json()['analysis'] is None
    assert secured.get(f'{analysis_path(current)}/notes', headers=ASSISTANT).json()['notes'] == []
    assert secured.get('/api/documents?q=房间号').json()['documents'] == []
    assert db.document_analysis.find_one({'_id': document['versionId']})['aliases'] == ['房间号']
    assert put_analysis(secured, current, aliases=['房间号']).status_code == 200
    assert secured.get('/api/documents?q=房间号').json()['documents'][0]['versionId'] == current['versionId']


def test_analysis_rejects_images_from_other_records_or_unsupported_types(secured):
    photo = upload(secured, b'photo', 'test.png', 'image/png')
    pdf = upload(secured, b'pdf', 'test.pdf', 'application/pdf')
    create(secured, file_ids=[photo['id']])
    document = create(secured, file_ids=[pdf['id']])
    assert put_analysis(secured, document, images=[{'fileId': photo['id']}]).status_code == 400
    assert put_analysis(secured, document, images=[{'fileId': pdf['id']}]).status_code == 400
    assert put_analysis(secured, document, tags=[{}]).status_code == 400
    assert post_note(secured, document, key='', content='需要幂等键').status_code == 400


def test_target_calendar_uses_local_today_and_covers_each_precision(secured, monkeypatch):
    monkeypatch.setattr('app.services.documents.utcnow', lambda: datetime(2025, 12, 31, 17, tzinfo=timezone.utc))
    fixtures = [('month', '2026-01'), ('week', '2026-W01'), ('day', '2026-01-01'),
                ('hour', '2026-01-01T08'), ('hour', '2026-01-01T15')]
    for precision, value in reversed(fixtures):
        doc = create(secured, value, captured='2025-12-02T18:00:00Z')
        assert doc['capturedLocalAt'] == '2025-12-03T02:00:00+08:00'
        response = secured.put(f"/api/documents/{doc['id']}/target-time", headers=ASSISTANT, json={
            'versionId': doc['versionId'], 'targetTime': {'precision': precision, 'value': value}})
        assert response.status_code == 200, response.text
    create(secured, '只有记录日期', captured='2026-01-01T04:00:00Z')

    def calendar(day=None):
        return secured.get('/api/target-timeline', params={'date': day} if day else {}).json()

    today = calendar()
    assert today['date'] == today['today'] == '2026-01-01'
    assert [(d['targetTime']['precision'], d['targetTime']['value']) for d in today['documents']] == fixtures
    assert [d['content'] for d in calendar('2025-12-31')['documents']] == ['2026-W01']
    assert [d['content'] for d in calendar('2026-01-04')['documents']] == ['2026-01', '2026-W01']
    assert [d['content'] for d in calendar('2026-01-05')['documents']] == ['2026-01']
    assert calendar('2026-02-01')['documents'] == []
    assert secured.get('/api/target-timeline?date=2026-W01-4').status_code == 400


def test_target_time_write_is_independent_and_version_scoped(secured, db):
    doc = create(secured, '下周三住酒店')
    path = f"/api/documents/{doc['id']}"
    target_path = f'{path}/target-time'
    before = db.documents.find_one({'_id': doc['versionId']})
    target = {'precision': 'day', 'value': '2026-12-16'}
    payload = {'versionId': doc['versionId'], 'targetTime': target}
    assert secured.get(target_path, headers=ASSISTANT).json()['targetTimeAnalyzed'] is False
    assert secured.put(target_path, headers={'Authorization': ''}, json=payload).status_code == 401
    assert secured.put(target_path, headers=ASSISTANT, json=payload).json()['targetTime'] == target
    assert db.documents.find_one({'_id': doc['versionId']}) == before
    assert secured.get(f'{path}/analysis', headers=ASSISTANT).json()['analysis'] is None
    assert secured.put(target_path, headers=ASSISTANT, json=dict(payload, targetTime=None, onlyIfPending=True)
                       ).json()['targetTime'] == target
    assert secured.put(target_path, headers=ASSISTANT, json=dict(payload, targetTime=None)).json() == {
        'versionId': doc['versionId'], 'targetTimeAnalyzed': True, 'targetTime': None}
    feed = secured.get('/api/documents?section=all', headers=ASSISTANT).json()['documents'][0]
    assert feed['targetTimeAnalyzed'] and not feed['analyzed'] and feed['targetTime'] is None
    assert secured.put(target_path, headers=ASSISTANT, json=payload).status_code == 200

    edit = secured.post(f'{path}/versions', json={'content': '计划改期', 'baseVersionId': doc['versionId']})
    assert edit.status_code == 201, edit.text
    assert secured.put(target_path, headers=ASSISTANT, json=payload).status_code == 409
    assert secured.get(target_path, headers=ASSISTANT).json()['targetTimeAnalyzed'] is False
    assert secured.get('/api/target-timeline?date=2026-12-16').json()['documents'] == []


@pytest.mark.parametrize('target', [
    {'precision': 'month', 'value': '2026-13'},
    {'precision': 'week', 'value': '2025-W53'},
    {'precision': 'day', 'value': '2025-02-29'},
    {'precision': 'hour', 'value': '2026-12-16T24'},
    {'precision': 'hour', 'value': '2026-12-16T08:30'},
])
def test_invalid_calendar_targets_are_rejected(secured, target):
    doc = create(secured, '备忘')
    result = secured.put(f"/api/documents/{doc['id']}/target-time", headers=ASSISTANT,
                         json={'versionId': doc['versionId'], 'targetTime': target})
    assert result.status_code == 400


def test_target_week_crosses_year_and_reads_only_active_targets(secured, monkeypatch):
    monkeypatch.setattr('app.services.documents.utcnow', lambda: datetime(2025, 12, 31, 17, tzinfo=timezone.utc))
    fixtures = [
        ('month', '2025-12'), ('month', '2026-01'), ('week', '2026-W01'),
        ('day', '2025-12-29'), ('day', '2026-01-04'),
        ('hour', '2025-12-29T00'), ('hour', '2026-01-04T08'), ('hour', '2026-01-04T23'),
    ]

    def record(precision, value):
        doc = create(secured, value)
        response = secured.put(f"/api/documents/{doc['id']}/target-time", headers=ASSISTANT, json={
            'versionId': doc['versionId'], 'targetTime': {'precision': precision, 'value': value}})
        assert response.status_code == 200, response.text
        return doc

    for precision, value in reversed(fixtures):
        record(precision, value)
    for precision, value in [('day', '2025-12-28'), ('hour', '2026-01-05T00'),
                              ('week', '2025-W52'), ('week', '2026-W02'), ('month', '2026-02')]:
        record(precision, value)
    old = record('day', '2026-01-02')
    edit = secured.post(f"/api/documents/{old['id']}/versions",
                        json={'content': '新版本没有目标', 'baseVersionId': old['versionId']})
    assert edit.status_code == 201, edit.text

    url = '/api/target-timeline/week'
    response = secured.get(url)
    assert response.status_code == 200, response.text
    week = response.json()
    assert {key: value for key, value in week.items() if key != 'documents'} == {
        'weekStart': '2025-12-29', 'weekEnd': '2026-01-04', 'today': '2026-01-01', 'timezone': 'Asia/Shanghai'}
    assert [(doc['targetTime']['precision'], doc['targetTime']['value']) for doc in week['documents']] == fixtures
    assert secured.get(url, params={'date': '2026-01-04'}, headers=ASSISTANT).json() == week
    day = secured.get('/api/target-timeline', params={'date': '2026-01-04'}).json()
    assert day == {'date': '2026-01-04', 'today': '2026-01-01',
                   'documents': [doc for doc in week['documents']
                                 if doc['targetTime']['value'] in
                                 ('2026-01', '2026-W01', '2026-01-04', '2026-01-04T08', '2026-01-04T23')]}
    assert secured.get(url, headers={'Authorization': ''}).status_code == 401
    for value in ('', '20260101', '2026-W01-4', '2026-02-30', '9999-12-31'):
        assert secured.get(url, params={'date': value}).status_code == 400


def test_week_last_minute_ties_and_target_changes(secured):
    path = '/api/target-timeline/week?date=2026-12-31'
    target = {'precision': 'minute', 'value': '2027-01-03T23:59'}
    docs = [create(secured, str(day), captured=f'2026-12-{day}T08:00:00Z') for day in (10, 12, 12)]

    def update(doc, value):
        response = secured.put(f"/api/documents/{doc['id']}/target-time", headers=ASSISTANT,
                               json={'versionId': doc['versionId'], 'targetTime': value})
        assert response.status_code == 200

    for doc in docs:
        update(doc, target)
    expected = sorted(docs, key=lambda doc: (doc['capturedAt'], doc['versionId']), reverse=True)
    assert [doc['id'] for doc in secured.get(path).json()['documents']] == [doc['id'] for doc in expected]
    update(docs[1], None)
    update(docs[2], {'precision': 'minute', 'value': '2027-01-04T00:00'})
    assert [doc['id'] for doc in secured.get(path).json()['documents']] == [docs[0]['id']]


def test_target_week_uses_configured_timezone_and_starts_on_monday(make_client, monkeypatch):
    monkeypatch.setattr('app.services.documents.utcnow', lambda: datetime(2026, 1, 5, 2, tzinfo=timezone.utc))
    western = make_client(timezone='America/Los_Angeles')
    assert western.get('/api/target-timeline/week').json() == {
        'weekStart': '2025-12-29', 'weekEnd': '2026-01-04', 'today': '2026-01-04',
        'timezone': 'America/Los_Angeles', 'documents': []}
    tokyo = make_client(timezone='Asia/Tokyo')
    assert tokyo.get('/api/target-timeline/week').json() == {
        'weekStart': '2026-01-05', 'weekEnd': '2026-01-11', 'today': '2026-01-05',
        'timezone': 'Asia/Tokyo', 'documents': []}


def test_target_week_includes_both_months_in_the_same_year(secured):
    for month in ('2026-03', '2026-04'):
        doc = create(secured, month)
        assert secured.put(f"/api/documents/{doc['id']}/target-time", headers=ASSISTANT, json={
            'versionId': doc['versionId'], 'targetTime': {'precision': 'month', 'value': month},
        }).status_code == 200
    result = secured.get('/api/target-timeline/week?date=2026-04-01').json()
    assert (result['weekStart'], result['weekEnd']) == ('2026-03-30', '2026-04-05')
    assert [doc['targetTime']['value'] for doc in result['documents']] == ['2026-03', '2026-04']


def test_postpone_preserves_record_and_moves_only_current_target(secured, db, monkeypatch):
    monkeypatch.setattr('app.services.target_time.utcnow', lambda: datetime(2025, 12, 28, 14, tzinfo=timezone.utc))
    doc = create(secured, '原始日程')
    path = f"/api/documents/{doc['id']}"
    doc = secured.post(f'{path}/versions', json={'content': '更新日程', 'baseVersionId': doc['versionId']}
                       ).json()['document']
    assert secured.patch(f'{path}/pin', json={'pinned': True}).status_code == 200
    before = list(db.documents.find({'rootId': doc['id']}))
    url = f'{path}/target-time'
    base = {'precision': 'minute', 'value': '2025-12-28T22:45'}
    pending = {'versionId': doc['versionId'], 'targetTime': base, 'onlyIfPending': True}
    assert secured.put(url, headers=ASSISTANT, json=pending).status_code == 200
    for precision, value, day in [
        ('hour', '2025-12-28T23', '2025-12-28'),
        ('week', '2026-W01', '2025-12-29'),
        ('day', '2026-01-04', '2026-01-04'),
        ('month', '2026-02', '2026-02-28'),
    ]:
        target = {'precision': precision, 'value': value}
        payload = {'versionId': doc['versionId'], 'baseTargetTime': base, 'targetTime': target}
        response = secured.patch(url, json=payload)
        assert response.status_code == 200, response.text
        assert response.json() == {'versionId': doc['versionId'], 'targetTimeAnalyzed': True, 'targetTime': target}
        assert secured.put(url, headers=ASSISTANT, json=pending).json()['targetTime'] == target
        [shown] = secured.get('/api/target-timeline', params={'date': day}).json()['documents']
        assert shown['targetTime'] == target and shown['versionId'] == doc['versionId']
        assert shown['pinned'] and shown['content'] == '更新日程'
        base = target
    assert secured.get('/api/target-timeline/week?date=2026-01-04').json()['documents'] == []
    assert list(db.documents.find({'rootId': doc['id']})) == before


def test_postpone_rejects_missing_or_stale_targets_and_unauthorized_writes(secured, client, monkeypatch):
    monkeypatch.setattr('app.services.target_time.utcnow', lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
    doc = create(secured, '一个目标')
    path = f"/api/documents/{doc['id']}"
    url = f'{path}/target-time'
    base = {'precision': 'day', 'value': '2026-01-02'}
    payload = {'versionId': doc['versionId'], 'baseTargetTime': base,
               'targetTime': {'precision': 'day', 'value': '2026-01-03'}}
    assert secured.patch(url, json=payload).status_code == 409
    assert secured.get(url).json()['targetTimeAnalyzed'] is False
    assert secured.put(url, json={'versionId': doc['versionId'], 'targetTime': base}).status_code == 200
    assert client.patch(url, json=payload).status_code == 403
    assert secured.patch(url, headers=ASSISTANT, json=payload).status_code == 403
    assert secured.patch(url, headers={'Authorization': ''}, json=payload).status_code == 401
    assert secured.patch(url, json=payload).status_code == 200
    assert secured.patch(url, json=dict(payload, targetTime={'precision': 'month', 'value': '2026-03'})
                         ).status_code == 409
    assert secured.get(url).json()['targetTime'] == payload['targetTime']
    assert secured.post(f'{path}/versions', json={'baseVersionId': doc['versionId'], 'content': '新目标'}
                        ).status_code == 201
    assert secured.patch(url, json=payload).status_code == 409
    assert secured.get(url).json()['targetTimeAnalyzed'] is False


def test_postpone_requires_later_period_in_calendar_timezone(secured, monkeypatch):
    # 2026-01-01 00:30 in Shanghai. An overdue goal can still be moved to today.
    monkeypatch.setattr('app.services.target_time.utcnow', lambda: datetime(2025, 12, 31, 16, 30, tzinfo=timezone.utc))
    doc = create(secured, '待延期')
    url = f"/api/documents/{doc['id']}/target-time"
    base = {'precision': 'day', 'value': '2025-10-10'}
    payload = {'versionId': doc['versionId'], 'baseTargetTime': base}
    secured.put(url, json={'versionId': doc['versionId'], 'targetTime': base})
    for precision, value in [('month', '2025-12'), ('week', '2025-W52'), ('week', '2025-W53'),
                             ('day', '2025-12-31'), ('day', '2026-02-29'), ('hour', '2026-01-01T00'),
                             ('hour', '2026-01-01T24'), ('minute', '2026-01-01T09:60')]:
        target = {'precision': precision, 'value': value}
        assert secured.patch(url, json=dict(payload, targetTime=target)).status_code == 400
    assert secured.patch(url, json=dict(payload, targetTime=None)).status_code == 400
    assert secured.get(url).json()['targetTime'] == base
    today = {'precision': 'day', 'value': '2026-01-01'}
    assert secured.patch(url, json=dict(payload, targetTime=today)).status_code == 200
    for target in [today, {'precision': 'week', 'value': '2026-W01'}, {'precision': 'month', 'value': '2026-01'}]:
        assert secured.patch(url, json=dict(payload, baseTargetTime=today, targetTime=target)).status_code == 400
    assert secured.get(url).json()['targetTime'] == today
