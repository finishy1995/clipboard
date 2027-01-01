"""Offline weekly handoff, learning boundaries and checkpoint recovery."""
from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import Mock

import pytest
from pymongo.errors import AutoReconnect

from app.core import ApiError
from app.services.daily_review import DailyReview
from app.services.review_reader import TOOL_RESERVE, review_size
from app.services.weekly_review import WeeklyReview
from test_analysis import ASSISTANT, analysis_path, create
from test_copilot import ANALYSIS, MONDAY, assistant, edit, plan
from test_reviews import event

WEEK = date(2026, 12, 28)
SUNDAY = MONDAY - timedelta(hours=4)


def review(a):
    return WeeklyReview(a.worker.copilot, WEEK, a.now())


def queue(a):
    a.now.return_value = MONDAY
    a.worker._enqueue('week:' + WEEK.isoformat(), 'week', WEEK.isoformat())


def lead(vid, text):
    return {'topic': 'work', 'observation': '个人项目取舍', 'quote': text, 'sourceIds': [vid]}


@pytest.mark.parametrize('reader_type, stage, key, limit', [
    (DailyReview, 'records', 'notes', 160_000),
    (WeeklyReview, 'progress', 'tasks', 200_000),
])
def test_review_byte_budget_includes_tools_and_splits_without_loss(assistant, reader_type, stage, key, limit):
    reader = reader_type(assistant.worker.copilot, WEEK, assistant.now())
    packet = reader.base(stage)
    assert reader.limit == limit
    rows = [{'id': str(i), 'text': '测' * 300} for i in range(300)]
    packet[key] = rows[:110]
    assert 96_000 < review_size(packet) <= limit - TOOL_RESERVE
    assert reader._pages(packet) == [packet]

    packet[key] = rows
    pages = reader._pages(packet)
    assert len(pages) > 1
    assert all(review_size(page) + TOOL_RESERVE <= limit for page in pages)
    assert [row for page in pages for row in page[key]] == rows


@pytest.mark.parametrize('web', [True, False])
def test_only_single_note_collects_private_verbatim_clues(assistant, db, web):
    a, c, worker = assistant, assistant.client, assistant.worker
    a.now.return_value = SUNDAY
    text = '我希望保留可复用的资产'
    doc = c.post('/api/ingest', json={'content': text}, headers={'X-Memory-Client': 'web'} if web else {}).json()['document']
    vid = doc['versionId']
    clue = lead(vid, text)
    a.run.return_value = plan(analysis=ANALYSIS, targetTime=None, recommendations=[],
                              profileClues=[clue, clue, lead('wrong', text), lead(vid, '图片里的字'), None])
    if web:
        worker.reconcile()
    else:
        worker._index_period(date(2027, 1, 3))
    assert worker.process_one()
    assert db.document_analysis.find_one({'_id': vid})['profileClues'] == [clue]
    assert '个人项目取舍' not in c.get(analysis_path(doc), headers=ASSISTANT).text
    assert not db.profile_items.find_one()
    daily = DailyReview(worker.copilot, date(2027, 1, 3), a.now()).packet()
    assert 'profileClues' not in daily and '个人项目取舍' not in str(daily)
    assert review(a).packet(stage='profile')['profileClues'] == [clue | {'date': '2027-01-03'}]
    edit(c, doc)
    assert not review(a).packet(stage='profile')['profileClues']


def test_week_uses_only_dated_reports_and_next_calendar_even_on_catchup(assistant, db):
    a, c = assistant, assistant.client
    a.now.return_value = MONDAY + timedelta(days=25)
    vid = create(c, '保密正文', captured='2027-01-03T08:00:00Z')['versionId']
    db.document_analysis.insert_one({'_id': vid, 'description': '识别全文', 'images': [{'ocrText': '禁止回传'}]})
    for i in range(-1, 8):
        db.assistant_reviews.insert_one({'kind': 'day', 'date': (WEEK + timedelta(days=i)).isoformat(),
                                         'summary': str(i), 'suggestions': ['继续'], 'sourceIds': [vid]})
    for i in [1, 2]:
        db.assistant_reviews.insert_one({'kind': 'week', 'date': (WEEK - timedelta(weeks=i)).isoformat(),
                                         'summary': '周' + str(i), 'sourceIds': []})
    for i in range(42):
        event(c, f'技术交流{i}', '2027-01-04T10:00')
    event(c, '本周的安排', '2027-01-03')
    event(c, '周日截止', '2027-01-10T23:59')
    event(c, '下下周安排', '2027-01-11')
    event(c, '已取消：下周讨论', '2027-01-09')
    goal = create(c, '周目标')['versionId']
    c.app.state.analysis.put_target_time(goal, {'versionId': goal, 'targetTime': {'precision': 'week', 'value': '2027-W01'}})
    db.health_daily.insert_one({'date': '2027-01-03', 'source': 'garmin', 'steps': 8136})
    db.assistant_tasks.insert_many([{'_id': status, 'identity': status, 'status': status, 'sourceIds': [vid],
                                     'title': '检查', 'project': '', 'reason': '', 'updatedAt': SUNDAY}
                                    for status in ('open', 'paused', 'waiting', 'done', 'cancelled')])
    a.run.return_value = plan(sourceIds=[vid])
    assert review(a).run(lambda: None)['sourceIds'] == [vid]
    packet, final = [call.args[0] for call in a.run.call_args_list]
    assert packet['stage'] == 'progress' and final['stage'] == 'brief'
    assert packet['period'] == '2026-12-28' and final['nextWeek'] == '2027-01-04'
    assert not packet['schedule'] and not final['tasks'] and 'reviews' not in final
    assert final['findings'][0]['sourceIds'] == [vid]
    assert [r['summary'] for r in packet['reviews']] == ['周1'] + list('0123456')
    assert not packet['missingDays'] and packet['reviews'][1]['suggestions'] == ['继续']
    assert {t['status'] for t in packet['tasks']} == {'open', 'waiting', 'paused', 'done'}
    assert len(final['schedule']) == 44 and goal in {r['id'] for r in final['schedule']}
    assert not packet['notes'] and not packet['context'] and 'health' not in packet
    for token in ['识别全文', '禁止回传', '保密正文', '下下周', '本周的安排', '已取消', 'imageText', 'garmin']:
        assert token not in str([packet, final])
    a.select.assert_not_called()
    a.recall.assert_not_called()


def test_active_five_expand_for_all_weekly_changes_and_deadlines_only(assistant, db):
    a, c = assistant, assistant.client
    a.now.return_value = SUNDAY
    for i in range(14):
        db.review_projects.insert_one({'_id': f'p{i}', 'name': f'名称{i}', 'details': f'档案{i}', 'idempotencyKey': str(i),
                                       'createdAt': MONDAY - timedelta(days=30 + i),
                                       'assistantAt': SUNDAY if i == 12 else MONDAY - timedelta(days=12)})
    assert [p['id'] for p in review(a).packet()['projectDetails']] == [f'p{i}' for i in range(5)]
    vid = create(c, '归属原文')['versionId']
    a.worker.copilot.state.classify({'versionId': vid, 'projects': [f'名称{i}' for i in range(1, 10)]})
    db.review_projects.update_one({'_id': 'p10'}, {'$set': {'profileEditedAt': SUNDAY}})
    due = create(c, '下周目标')['versionId']
    c.app.state.analysis.put_target_time(due, {'versionId': due, 'targetTime': {
        'precision': 'day', 'value': '2027-01-04'}})
    db.assistant_labels.insert_one({'_id': due, 'projects': ['名称11']})
    packet = review(a).packet()
    assert {p['id'] for p in packet['projects']} == {f'p{i}' for i in range(1, 12)}
    assert {p['details'] for p in packet['projectDetails']} == {f'档案{i}' for i in range(1, 12)}
    assert all(not p['notes'] for p in packet['projectDetails'])
    assert '归属原文' not in str(packet) and '名称12' not in str(packet)
    a.run.return_value = plan()
    review(a).run(lambda: None)
    a.select.assert_not_called()


def test_all_clues_across_pages_no_repeat_side_effects(assistant, db, monkeypatch):
    monkeypatch.setattr('app.services.weekly_review.WEEK_BYTES', 38000)
    ids = [f'v{i}' for i in range(279)]
    db.documents.insert_many([{'_id': v, 'rootId': v, 'source': {'kind': 'api'}, 'content': '选择' + v,
                               'status': 'active', 'revisedAt': SUNDAY, 'createdAt': SUNDAY} for v in ids])
    db.document_analysis.insert_many([{'_id': v, 'profileClues': [lead(v, '选择' + v)]} for v in ids])
    seen = []

    def reply(packet):
        if packet['stage'] == 'brief':
            assert 'profileClues' not in packet
            return plan(summary='合并结果')
        seen.extend(row['sourceIds'][0] for row in packet['profileClues'])
        return plan(summary='本批', sourceIds=packet['profileClues'][0]['sourceIds'],
                    questions=[{'question': '怎么处理' + packet['batch'], 'sourceIds': [], 'context': ''}])

    assistant.run.side_effect = reply
    queue(assistant)
    assert assistant.worker.process_one()
    assert sorted(seen) == sorted(ids)
    assert db.assistant_reviews.find_one()['summary'] == '合并结果'
    assert db.assistant_questions.count_documents({}) == 2
    assert not db.assistant_questions.find_one({'question': '不要写入'})


def evidence(a, db, *, same_week=False, backfill=False):
    texts = ['复用优先，选择组件', '复用优先，留下工具', '复用优先，整理成库']
    ids = []
    for index, text in enumerate(texts):
        a.now.return_value = SUNDAY - timedelta(days=(2 if same_week else 10, 1, 0)[index])
        captured = a.now().isoformat()
        if index == 0 and backfill:
            a.now.return_value = SUNDAY
        vid = create(a.client, text, captured=captured)['versionId']
        ids.append(vid)
        db.document_analysis.insert_one({'_id': vid, 'profileClues': [lead(vid, text)]})
    return {'id': '', 'key': 'reuse', 'context': '个人开发', 'value': '优先积累可复用组件', 'topic': 'preference',
            'basis': 'inferred', 'quotes': texts, 'sourceIds': ids}


def turns(obs):
    first, *others = obs['sourceIds']
    return [plan(tools={'search_records': ['复用'], 'read_records': [{'id': v, 'offset': 0} for v in others]}),
            plan(tools={'read_records': [{'id': first, 'offset': 0}]}),
            plan(observations=[obs], sourceIds=others), plan()]


def test_week_learns_from_read_cross_week_sources_only_and_replays_safely(assistant, db, monkeypatch):
    a, c = assistant, assistant.client
    obs = evidence(a, db)
    a.run.side_effect = turns(obs)
    queue(a)
    with monkeypatch.context() as patch:
        patch.setattr(db.assistant_reviews, 'update_one', Mock(side_effect=AutoReconnect()))
        with pytest.raises(AutoReconnect):
            a.worker.process_one()
    a.now.return_value += timedelta(minutes=7)
    assert a.worker.process_one()
    assert a.run.call_count == 4
    assert len(a.run.call_args_list[0].args[0]['profileClues']) == 2
    [item] = c.get('/api/profile').json()['items']
    assert item['basis'] == 'inferred' and item['evidenceCount'] == 3 and item['revision'] == 1
    assert item['firstObservedAt'] < item['lastObservedAt'] and not item['validUntil']
    [row] = c.get('/api/copilot').json()['reviews']
    assert len(row['profileChanges'][0]['sources']) == 3
    c.patch('/api/profile/' + item['id'], json={'revision': 1, 'status': 'disabled'}).raise_for_status()
    assert 'profileChanges' not in c.get('/api/copilot').json()['reviews'][0]
    assert not review(a).packet(stage='profile')['profileItems'][0]['value']


@pytest.mark.parametrize('reason', ['same_week', 'two', 'unread', 'invented', 'no_search', 'duplicate', 'protected'])
def test_reject_unverified_weekly_preferences(assistant, db, reason):
    a = assistant
    obs = evidence(a, db, same_week=reason == 'same_week', backfill=reason == 'no_search')
    steps = turns(obs)
    if reason == 'two':
        obs['quotes'], obs['sourceIds'] = obs['quotes'][1:], obs['sourceIds'][1:]
    elif reason == 'unread':
        steps = steps[-2:]
    elif reason == 'invented':
        obs['quotes'][1] = '未出现的原话'
    elif reason == 'no_search':
        assert len(review(a).packet(stage='profile')['profileClues']) == 3
        steps[0]['tools'].pop('search_records')
    elif reason == 'duplicate':
        obs['quotes'] = ['复用优先'] * 3
    elif reason == 'protected':
        item = a.worker.copilot.state.feedback.learning.create({
            'kind': 'preference', 'context': obs['context'], 'value': '人工更正'})['item']
        obs.update(id=item['id'], key=item['key'])
    a.run.side_effect = steps
    queue(a)
    assert a.worker.process_one()
    assert db.assistant_reviews.count_documents({}) == 1
    assert not db.profile_items.find_one({'origin': 'week'})


def test_recent_focus_expires_without_erasing_sources(assistant, db, monkeypatch):
    a = assistant
    obs = evidence(a, db)
    obs.update(basis='recent', topic='focus', quotes=obs['quotes'][1:], sourceIds=obs['sourceIds'][1:])
    a.run.side_effect = turns(obs)
    queue(a)
    assert a.worker.process_one()
    learning = a.worker.copilot.state.feedback.learning
    assert learning.context()[0]['value'] == obs['value']
    monkeypatch.setattr('app.services.learning.utcnow', lambda: MONDAY + timedelta(days=31))
    assert not learning.context() and not learning.evidence(None)['evidence']
    assert learning.context(review=True)[0]['validUntil']
    assert len(learning.list()['items'][0]['sources']) == 2


def test_weekly_scoped_tools_and_stale_report(assistant, db):
    a = assistant
    week = review(a)
    vid = create(a.client, '旧记录')['versionId']
    db.assistant_reviews.insert_one({'kind': 'week', 'date': '2026-12-14', 'summary': '更早', 'sourceIds': [vid]})
    packet = week.packet()
    assert not packet['reviews']
    request = {'read_reviews': [{'kind': 'week', 'date': '2026-12-14'}]}
    assert week._tools(packet, request)['reviews'][0]['summary'] == '更早'
    for invalid in [{'read_reviews': [{'kind': 'day', 'date': '2027-01-04'}]},
                    {'read_records': [{'id': vid, 'offset': 0}]}, {'read_projects': ['not-selected']}]:
        with pytest.raises(ApiError):
            week._tools(packet, invalid)
    edit(a.client, {'id': vid, 'versionId': vid})
    assert not week._tools(packet, request)['reviews']


def test_three_scoped_steps_recover_without_reloading_private_evidence(assistant, db):
    a = assistant
    obs = evidence(a, db)
    vid = obs['sourceIds'][-1]
    db.assistant_reviews.insert_one({'kind': 'day', 'date': '2027-01-03', 'summary': '私有日报内容',
                                     'sourceIds': [vid], 'suggestions': []})
    event(a.client, '下周安排', '2027-01-04')
    progress = plan(summary='项目已通过验证', sourceIds=[vid])
    a.run.side_effect = [progress, *turns(obs)[:-1], AutoReconnect(), plan(summary='本周回顾', sourceIds=[vid])]
    queue(a)
    with pytest.raises(AutoReconnect):
        a.worker.process_one()
    job = a.worker.jobs.find_one({'kind': 'week'})
    assert set(job['reviewStages']) == {'progress', 'profile'}
    assert 'toolResults' not in str(job) and 'profileClues' not in str(job)
    assert not db.profile_items.find_one()
    a.now.return_value += timedelta(minutes=7)
    assert a.worker.process_one()
    packets = [call.args[0] for call in a.run.call_args_list]
    assert [p['stage'] for p in packets] == ['progress', 'profile', 'profile', 'profile', 'brief', 'brief']
    assert 'profileClues' not in packets[0] and '下周安排' not in str(packets[:-2])
    assert '私有日报内容' not in str(packets[1:]) and '项目已通过验证' not in str(packets[1:4])
    assert '复用优先' not in str(packets[-2:]) and 'toolResults' not in str(packets[-2:])
    assert '项目已通过验证' in str(packets[-1]) and '下周安排' in str(packets[-1])
    assert db.profile_items.count_documents({}) == 1
    assert 'reviewStages' not in a.worker.jobs.find_one({'kind': 'week'})


def test_project_and_status_changes_need_linked_direct_text_and_do_not_relabel(assistant, db):
    a = assistant
    a.now.return_value = SUNDAY
    vid = create(a.client, '演练测试已通过，完成交付')['versionId']
    state = a.worker.copilot.state
    state.classify({'versionId': vid, 'projects': ['演练', '交付']})
    db.review_projects.update_one({'name': '演练'}, {'$set': {'description': '我的简介', 'lockedFields': ['description']}})
    task = {'id': '', 'title': '完成演练', 'reason': '演练中', 'project': '演练', 'status': 'open', 'sourceIds': [vid]}
    state.apply(plan(tasks=[task]), 'note', SUNDAY)
    tid = db.assistant_tasks.find_one()['_id']
    update = plan(sourceIds=[vid], projects=[{'name': '演练', 'sourceIds': [vid], 'description': '新简介',
                                              'summary': '完成交付'}, {'name': '假项目', 'sourceIds': [vid]}],
                  tasks=[task | {'id': tid, 'status': 'done', 'reason': '测试通过'}])
    a.run.side_effect = [update, plan()]
    result = review(a).run(lambda: None)
    assert not result['projects'] and not result['tasks']
    a.run.side_effect = [plan(tools={'read_records': [{'id': vid, 'offset': 0}]}), update, plan()]
    queue(a)
    assert a.worker.process_one()
    assert db.assistant_labels.find_one({'_id': vid})['projects'] == ['演练', '交付']
    assert db.review_projects.count_documents({}) == 2
    row = db.review_projects.find_one({'name': '演练'})
    assert row['description'] == '我的简介' and row['assistantSummary'] == '完成交付'
    assert db.assistant_tasks.find_one()['status'] == 'done'


def test_only_current_scope_and_no_changes_on_final_merge(assistant, db, monkeypatch):
    a = assistant
    monkeypatch.setattr('app.services.weekly_review.WEEK_BYTES', 37000)
    for i in range(144):
        event(a.client, '约定' + '会' * 45 + str(i), '2027-01-05T10:00')
    seen = []

    def reply(packet):
        assert review_size(packet) <= 37000
        if packet['stage'] == 'merge':
            assert not packet['schedule'] and not packet['tasks'] and not packet['notes']
            return plan(summary='最终合并', questions=[{'question': '合并不可发问'}], projects=[{}], tasks=[{}])
        assert packet['stage'] == 'brief'
        seen.extend(r['id'] for r in packet['schedule'])
        return plan(summary='下周日历')

    a.run.side_effect = reply
    queue(a)
    assert a.worker.process_one()
    assert len(seen) == len(set(seen)) == 144
    assert db.assistant_reviews.find_one()['summary'] == '最终合并'
    assert not db.assistant_questions.find_one()
