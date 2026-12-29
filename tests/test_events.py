from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.config import _token_hashes
from app.services.events import PAGE_SIZE, events_for_versions
from conftest import upload

OWNER = {'Authorization': 'Bearer test-owner'}
ASSISTANT = {'Authorization': 'Bearer test-assistant'}
PREVIEW = '/api/events/preview'
APPLY = '/api/events/apply'
DIARY = '# 日记｜2026-12-31 周四\n## 1. 今日事实\n- 今天的事\n## 4. 明日计划\n- [ ] '
TICKET = '2026 年 12 月 10 日周四乘 G1234，11:43 从甲城东出发，12:35 到乙城南。'


@pytest.fixture
def owner(make_client):
    client = make_client(api_token_hashes=_token_hashes('test-owner'),
                         assistant_token_hashes=_token_hashes('test-assistant'))
    client.headers.update(OWNER)
    return client


def target(value):
    return {'precision': {10: 'day', 13: 'hour', 16: 'minute'}[len(value)], 'value': value} if value else None


def record(client, content, value, *, auto=True, summary='', captured='2026-12-08T00:00:00Z'):
    files = [upload(client, b'fixture', 'test.png', 'image/png')['id']] if not content else []
    doc = client.post('/api/ingest', json={'content': content, 'fileIds': files, 'capturedAt': captured}
                      ).json()['document']
    path = f"/api/documents/{doc['id']}"
    if summary:
        assert client.put(f'{path}/analysis', headers=ASSISTANT, json={
            'versionId': doc['versionId'], 'description': summary}).status_code == 200
    response = client.put(f'{path}/target-time', headers=ASSISTANT, json={
        'versionId': doc['versionId'], 'targetTime': target(value), 'onlyIfPending': auto})
    assert response.status_code == 200, response.text
    return doc


def agenda(client, day, week=False):
    path = '/api/target-timeline' + ('/week' if week else '')
    return client.get(path, params={'date': day}).json()['documents']


def test_diary_records_capture_day_separately_from_diary_and_plan(owner, db):
    doc = record(owner, DIARY + '寄包裹\n- [x] 已办\n- [ ] 订票\n## 5. 其他\n不要放进计划', '2026-12-31',
                 captured='2027-01-02T01:00:00Z')
    [diary] = agenda(owner, '2026-12-31')
    [plan] = agenda(owner, '2027-01-01')
    assert diary['id'] == plan['id'] == doc['id']
    assert diary['eventKind'] == 'diary'
    assert plan['eventKind'] == 'plan' and plan['eventText'] == '寄包裹\n订票'
    assert plan['targetTime'] == target('2027-01-01')
    assert diary['targetTime'] == target('2026-12-31')
    assert agenda(owner, '2026-12-31', week=True) == [diary, plan]
    assert agenda(owner, '2027-01-02') == []
    assert owner.get('/api/timeline?date=2027-01-02').json()['documents'] == [doc]
    assert events_for_versions(db, [doc['id']])[doc['id']]['planTime'] == plan['targetTime']
    assert owner.get(PREVIEW).json()['changes'] == []


def test_diary_on_sunday_plan_on_monday_and_no_empty_plans(owner):
    sunday = DIARY.replace('2026-12-31 周四', '2027-01-03 周日')
    record(owner, sunday + '工作安排', None)
    for empty in ('', '暂无', '\n- [x] 已完成'):
        record(owner, sunday + empty, '2027-01-03')
    assert [d['eventKind'] for d in agenda(owner, '2027-01-03', week=True)] == ['diary'] * 4
    [monday] = agenda(owner, '2027-01-04', week=True)
    assert monday['eventKind'] == 'plan' and monday['eventText'] == '工作安排'


def test_automatic_diary_uses_title_but_legacy_override_is_preserved(owner):
    record(owner, DIARY + '出行', '2027-01-03', auto=False)
    record(owner, DIARY + '汇报', '2027-01-03')
    assert [d['eventKind'] for d in agenda(owner, '2026-12-31')] == ['diary']
    assert [d['eventText'] for d in agenda(owner, '2027-01-01')] == ['汇报']
    assert [d['content'] for d in agenda(owner, '2027-01-03')] == [DIARY + '出行']
    assert owner.get(PREVIEW).json()['changes'] == []


def test_rebooked_train_uses_departure_minutes_and_requires_active_original(owner, db):
    original = record(owner, '', '2026-12-10T11', summary=TICKET)
    new = record(owner, '已改签', '2026-12-10T10:42', captured='2026-12-09T05:00:00Z',
                 summary='2026-12-10 G2333 10:42 从甲城东站出发，11:45 到达乙城南站。')
    after, before = agenda(owner, '2026-12-10')
    assert after['eventKind'] == 'rebooked' and after['eventRelatedId'] == original['id']
    assert before['eventKind'] == 'original' and before['eventRelatedId'] == new['id']
    assert before['targetTime'] == target('2026-12-10T11:43')
    assert after['targetTime'] == target('2026-12-10T10:42')
    assert '甲城东 → 乙城南' in after['eventText']
    # The report can include just the original. Resolve the other leg by travel day.
    assert events_for_versions(db, [original['id']])[original['id']]['eventKind'] == 'original'
    assert owner.post(f"/api/documents/{new['id']}/versions", json={
        'baseVersionId': new['versionId'], 'content': '修订后需要重整'}).status_code == 201
    [remaining] = agenda(owner, '2026-12-10')
    assert remaining['eventKind'] == 'ticket' and 'eventRelatedId' not in remaining
    assert events_for_versions(db, [new['id']]) == {}


@pytest.mark.parametrize('remark', ['同路线', '计划改签', '改签失败', '尚未改签', '改签中'])
def test_same_route_is_not_proof_of_rebooking(owner, remark):
    record(owner, TICKET, '2026-12-10T11')
    record(owner, remark, '2026-12-10T11', summary=TICKET.replace('G1234', 'G888').replace('11:43', '11:25'),
           captured='2026-12-09T05:00:00Z')
    rows = agenda(owner, '2026-12-10')
    assert len(rows) == 2 and all('eventRelatedId' not in item for item in rows)


def test_several_possible_originals_are_not_collapsed(owner):
    for i, number in enumerate(('G1222', 'G1333', 'G1444')):
        record(owner, ('已改签' if i == 2 else '') + TICKET.replace('G1234', number).replace('11:43', f'11:4{i}'),
               '2026-12-10T11', captured=f'2026-12-0{i + 1}T05:00:00Z')
    assert [d['eventKind'] for d in agenda(owner, '2026-12-10')] == ['ticket'] * 3


def test_legacy_preview_compares_version_time_and_owner_confirmation(owner, db):
    old_ticket = record(owner, '', '2026-12-10T11', auto=False, summary=TICKET)
    diary = record(owner, DIARY + '次日安排', '2027-01-01T08', auto=False)
    original = list(db.documents.find({}))
    snap = list(db.document_target_times.find({}))
    page = owner.get(PREVIEW)
    assert page.headers['cache-control'] == 'no-store'
    changes = page.json()['changes']
    assert len(changes) == 2
    assert snap == list(db.document_target_times.find({}))
    item = next(x for x in changes if x['documentId'] == old_ticket['id'])
    assert item['baseTargetTime'] == target('2026-12-10T11')
    assert item['targetTime'] == target('2026-12-10T11:43')
    tampered = dict(item, targetTime=target('2027-01-02'))
    assert owner.post(APPLY, json={'changes': [tampered]}).json() == {'applied': 0, 'skipped': 1}
    assert owner.post(APPLY, json={'changes': [item]}).json() == {'applied': 1, 'skipped': 0}
    assert owner.post(APPLY, json={'changes': changes}).json() == {'applied': 1, 'skipped': 1}
    assert owner.get(PREVIEW).json()['changes'] == []
    [plan] = agenda(owner, '2027-01-01')
    assert plan['id'] == diary['id'] and plan['targetTime'] == target('2027-01-01T08')
    assert agenda(owner, '2026-12-31')[0]['targetTime'] == target('2026-12-31')
    assert agenda(owner, '2026-12-10')[0]['targetTime'] == target('2026-12-10T11:43')
    assert list(db.documents.find({})) == original


def test_preview_skips_stale_mismatched_and_ambiguous_data(owner):
    stale = record(owner, TICKET, '2026-12-10T11', auto=False)
    other = record(owner, '', '2026-12-10T11', auto=False, summary=TICKET)
    # Different day/hour might be a manual postponement in an older installation.
    record(owner, TICKET, '2026-12-10T12', auto=False)
    record(owner, TICKET, '2026-12-11T11', auto=False)
    record(owner, TICKET + '另一车次 G999', '2026-12-10T11', auto=False)
    record(owner, TICKET + '另有 11:45 开车', '2026-12-10T11', auto=False)
    record(owner, DIARY + '外出', '2027-01-05', auto=False)
    changes = owner.get(PREVIEW).json()['changes']
    assert len(changes) == 2
    assert owner.post(f"/api/documents/{stale['id']}/versions", json={
        'baseVersionId': stale['versionId'], 'content': '编辑'}).status_code == 201
    assert owner.put(f"/api/documents/{other['id']}/analysis", headers=ASSISTANT, json={
        'versionId': other['versionId'], 'description': TICKET.replace('11:43', '11:46')}).status_code == 200
    assert owner.post(APPLY, json={'changes': changes}).json() == {'applied': 0, 'skipped': 2}


def test_postponement_retains_minutes_and_manual_override(owner, monkeypatch):
    monkeypatch.setattr('app.services.target_time.utcnow', lambda: datetime(2026, 12, 10, 3, 14, 5, tzinfo=timezone.utc))
    doc = record(owner, TICKET, '2026-12-10T11', auto=False)
    changes = owner.get(PREVIEW).json()['changes']
    url = f"/api/documents/{doc['id']}/target-time"
    base = {'versionId': doc['versionId'], 'baseTargetTime': target('2026-12-10T11')}
    assert owner.patch(url, json=base | {'targetTime': target('2026-12-10T11:14')}).status_code == 400
    postponed = target('2026-12-10T11:43')
    assert owner.patch(url, json=base | {'targetTime': postponed}).status_code == 200
    assert owner.post(APPLY, json={'changes': changes}).json() == {'applied': 0, 'skipped': 1}
    assert owner.get(PREVIEW).json()['changes'] == []
    assert owner.put(url, headers=ASSISTANT, json={'versionId': doc['versionId'], 'onlyIfPending': True,
                                                  'targetTime': None}).json()['targetTime'] == postponed
    [shown] = agenda(owner, '2026-12-10')
    assert shown['targetTime'] == postponed and 'eventKind' not in shown


def test_events_are_bounded_and_private(owner, client, db):
    assert client.get(PREVIEW).status_code == 403
    assert owner.get(PREVIEW, headers=ASSISTANT).status_code == 403
    assert owner.post(APPLY, headers=ASSISTANT, json={'changes': []}).status_code == 403
    assert owner.get(PREVIEW, headers={'Authorization': ''}).status_code == 401
    assert owner.get(PREVIEW + '?before=').status_code == 400
    for changes in [None, [], [{}], ['no'], [{'versionId': 'x'}] * 2, [{}] * (PAGE_SIZE + 1)]:
        assert owner.post(APPLY, json={'changes': changes}).status_code == 400
    doc = record(owner, TICKET, '2026-12-10T11', auto=False)
    db.document_target_times.insert_many([{'_id': 'zzz' + str(i), 'targetTime': None} for i in range(PAGE_SIZE)])
    first = owner.get(PREVIEW).json()
    assert first['scanned'] == PAGE_SIZE and first['changes'] == [] and first['nextCursor']
    last = owner.get(PREVIEW, params={'before': first['nextCursor']}).json()
    assert last['scanned'] == 1 and last['nextCursor'] is None and last['changes'][0]['documentId'] == doc['id']


@pytest.mark.parametrize('ocr, valid', [
    ('G1234\n甲城东 → 乙城南\n11:43　12:35\n检票时间 11:29', True),
    ('车次 G1234 11:43 12:35\n退票 改签', True),
    ('甲城东 11：43 开车，乙城南 12：35 到达', True),
    ('G1234 11:42 12:35', False),
    ('G1234 11:43 出发，另有 11:45 出发', False),
    ('G1234 与 G1235　11:43', False),
])
def test_ocr_conflicts_and_unrelated_clocks(owner, ocr, valid):
    doc = record(owner, '', '2026-12-10T11', auto=False)
    assert owner.put(f"/api/documents/{doc['id']}/analysis", headers=ASSISTANT, json={
        'versionId': doc['versionId'], 'description': TICKET,
        'images': [{'fileId': doc['files'][0]['id'], 'ocrText': ocr}]}).status_code == 200
    rows = owner.get(PREVIEW).json()['changes']
    assert bool(rows) == valid
    if valid:
        assert rows[0]['targetTime'] == target('2026-12-10T11:43')


def test_unverified_summary_does_not_collapse_original_ticket(owner):
    record(owner, TICKET, '2026-12-10T11')
    record(owner, '', '2026-12-10T10', captured='2026-12-09T05:00:00Z',
           summary='已改签。2026 年 12 月 10 日 G2333 次列车，10:42 从甲城东出发，11:45 到达乙城南。')
    assert [d['eventKind'] for d in agenda(owner, '2026-12-10')] == ['ticket', 'ticket']
