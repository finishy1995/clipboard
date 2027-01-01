"""Offline coverage of the text-only briefing and its narrowly scoped follow-up jobs."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
from pymongo.errors import AutoReconnect

from app.core import ApiError
from app.services.daily_review import DailyReview
from app.services.daily_repair import DailyRepair
from conftest import upload
from test_analysis import ASSISTANT, analysis_path, create
from test_copilot import ANALYSIS, MONDAY, assistant, edit, plan
from test_events import record
from test_recommendations import manual, png
from test_reviews import event

DAY = date(2027, 1, 3)
SUNDAY = MONDAY - timedelta(hours=4)


def briefing(assistant):
    return DailyReview(assistant.worker.copilot, DAY, assistant.now())


def daily(**changes):
    return {'summary': '当天有进展。次日核对时间。', 'suggestions': [], 'sourceIds': [],
            'observations': [], 'resolved': [], 'tools': {}} | changes


def queue(assistant):
    assistant.now.return_value = MONDAY
    assistant.worker._enqueue('day:' + DAY.isoformat(), 'day', DAY.isoformat())


def test_private_catalog_and_current_version_only(assistant, db, monkeypatch):
    c, worker = assistant.client, assistant.worker
    assistant.now.return_value = SUNDAY
    pic = upload(c, png(), '私有文件.png', 'image/png')
    doc = c.post('/api/ingest', headers={'X-Memory-Client': 'web'}, json={
        'content': '带附件的记录', 'fileIds': [pic['id']]}).json()['document']
    vid = doc['versionId']
    describe = Mock(return_value='私密识别长文本')
    monkeypatch.setattr(worker.model, 'describe', describe)
    assistant.run.return_value = plan(analysis=ANALYSIS | {'title': '内部标题'}, summary='内部概要',
                                      targetTime=None, recommendations=[])
    worker.reconcile()
    assert worker.process_one()
    assert describe.call_count == 1
    meta = db.document_analysis.find_one({'_id': vid})
    assert (meta['title'], meta['summary']) == ('内部标题', '内部概要')
    for url in ('/api/documents', '/api/documents/' + doc['id'], analysis_path(doc),
                '/api/documents/' + doc['id'] + '/recommendations'):
        response = c.get(url, headers=ASSISTANT if url == analysis_path(doc) else {})
        assert response.is_success and '内部标题' not in response.text and '内部概要' not in response.text
    old = create(c, '旧记录', captured='2026-01-01T12:00:00Z')
    revised = edit(c, old)
    raw = create(c, '字' * 50 + '后续不应出现在目录', captured='2026-12-01T01:00:00Z')
    c.app.state.ingest.ingest('来自导入', [], kind='import')
    c.app.state.ingest.ingest('健康原始数据', [], kind='garmin')
    queue(assistant)
    assistant.run.return_value = daily()
    assert worker.process_one()
    packet, report = [call.args[0] for call in assistant.run.call_args_list[-2:]]
    assert packet['stage'] == 'records' and not packet['tasks'] and not packet['schedule']
    assert report['stage'] == 'brief' and not report['notes'] and not report['projects']
    assert report['findings'][0]['summary'] == '当天有进展。次日核对时间。'
    notes = {n['id']: n for n in packet['notes']}
    assert set(n['source'] for n in notes.values()) == {'manual', 'api', 'import'}
    assert notes[vid]['title'] == '内部标题' and notes[vid]['text'] == '内部概要'
    assert notes[raw['versionId']]['text'] == '字' * 50 and notes[raw['versionId']]['backfilled']
    assert notes[revised['versionId']]['edited'] and old['versionId'] not in notes
    assert describe.call_count == 1
    for secret in ('私有文件', '后续不应', '健康原始', 'imageText', '私密识别长文本', '带附件的记录'):
        assert secret not in str(packet)


def test_catchup_agenda_projects_open_tasks_and_one_health_summary(assistant, db):
    c = assistant.client
    assistant.now.return_value = MONDAY + timedelta(days=25)
    early = event(c, '原安排', '2027-01-03T10:10')
    db.document_target_times.update_one({'_id': early}, {'$set': {
        'eventTime': {'precision': 'minute', 'value': '2027-01-03T10:10'},
        'targetTime': {'precision': 'minute', 'value': '2027-01-04T11:10'}, 'postponed': True}})
    event(c, '其他日程', '2027-01-05')
    event(c, '已取消：会议', None)
    for i in range(42):
        event(c, f'明日会议{i}', '2027-01-04T12:32')
    source = record(c, '明天寄包裹', '2027-01-04')
    record(c, '# 日记｜2027-01-03\n## 明日计划\n- [ ] 买车票\n- [x] 已办', '2027-01-03')
    for title, precision, value in [('本月方向', 'month', '2027-01'), ('下周计划', 'week', '2027-W01')]:
        vid = create(c, title)['versionId']
        c.app.state.analysis.put_target_time(vid, {'versionId': vid, 'targetTime': {
            'precision': precision, 'value': value}})
    for i in range(103):
        db.assistant_tasks.insert_one({'_id': f't{i}', 'identity': f'i{i}', 'status': ('open', 'paused', 'waiting')[i % 3],
                                       'title': f'待办{i}', 'project': '', 'reason': '需处理',
                                       'updatedAt': SUNDAY, 'sourceIds': [source['versionId']]})
    for i, status in enumerate(('done', 'cancelled')):
        db.assistant_tasks.insert_one({'_id': 'closed' + status, 'identity': status, 'status': status,
                                       'updatedAt': SUNDAY, 'sourceIds': [source['versionId']]})
    names = [f'项目{i}' for i in range(10)]
    assistant.worker.copilot.state.classify({'versionId': early, 'projects': names})
    db.review_projects.insert_one(
        {'name': '当日独立校正', 'idempotencyKey': 'k', 'profileEditedAt': SUNDAY})
    db.health_daily.insert_one({'source': 'garmin', 'date': '2027-01-03', 'steps': 3000, 'avgStress': 0,
                                'sleep': {'durationMinutes': 405, 'startAt': SUNDAY},
                                'activeKilocalories': 208, 'rawIds': {'summary': '私密原始信息'}})
    db.health_daily.insert_one({'source': 'garmin', 'date': '2027-01-04', 'steps': 999999})
    for kind, day, text in [('day', '2027-01-02', '昨天的简报'), ('week', '2027-01-02', '周报'),
                            ('day', '2027-01-04', '将来简报')]:
        db.assistant_reviews.insert_one({'kind': kind, 'date': day, 'summary': text, 'sourceIds': [early]})
    data = briefing(assistant).packet(stage='brief')
    assert data['period'] == '2027-01-03' and data['tomorrow'] == '2027-01-04'
    assert data['health'] == {'sleepMinutes': 405, 'steps': 3000, 'avgStress': 0, 'activeKilocalories': 208}
    assert data['context'] == ['2027-01-02 整理线索：昨天的简报']
    assert '当日独立校正' in {p['name'] for p in briefing(assistant).packet()['projects']}
    assert not data['projects']
    assert set(next(r['projects'] for r in data['schedule'] if r['id'] == early)) == set(names)
    assert len(data['tasks']) == 103
    assert {t['status'] for t in data['tasks']} == {'open', 'paused', 'waiting'}
    agenda = data['schedule']
    assert [(s['kind'], s['target']) for s in agenda if s['id'] == early] == [
        ('calendar', '2027-01-03T10:10'), ('reminder', '2027-01-04T11:10')]
    assert len([s for s in agenda if s['kind'] == 'calendar']) == 43
    assert {'本月方向', '下周计划', '明天寄包裹'} <= {s['title'] for s in agenda if s['kind'] == 'goal'}
    assert [s['text'] for s in agenda if s['kind'] == 'plan'] == ['买车票']
    assert '其他日程' not in str(agenda) and '已取消' not in str(agenda)
    db.documents.update_one({'_id': early}, {'$set': {'status': 'superseded'}})
    assert not briefing(assistant).packet(stage='brief')['context']


def test_more_than_two_hundred_compact_notes_are_all_reviewed_and_merged(assistant, db, monkeypatch):
    monkeypatch.setattr('app.services.daily_review.DAY_BYTES', 38000)
    ids = {f'n{i}' for i in range(223)}
    db.documents.insert_many([{'_id': vid, 'rootId': vid, 'version': 1, 'source': {'kind': 'api'},
                               'status': 'active', 'content': '验收情况' * 20, 'capturedAt': SUNDAY,
                               'revisedAt': SUNDAY, 'createdAt': SUNDAY} for vid in ids])
    seen = []

    def reply(packet):
        if packet['stage'] == 'records':
            assert packet['batch']
            seen.extend(n['id'] for n in packet['notes'])
            return daily(summary='一批进展', sourceIds=[packet['notes'][0]['id']])
        assert not packet['notes'] and len(packet['findings']) > 1
        return daily(summary='合并完成', sourceIds=packet['findings'][0]['sourceIds'])

    assistant.run.side_effect = reply
    queue(assistant)
    assert assistant.worker.process_one()
    assert sorted(seen) == sorted(ids)
    assert db.assistant_reviews.find_one()['summary'] == '合并完成'
    assert assistant.run.call_args.args[0]['stage'] == 'brief'
    assert not assistant.worker.process_one()


def test_daily_tools_are_scoped_and_only_verbatim_facts_learned(assistant, db):
    c = assistant.client
    old = create(c, '历史专名对应的决定', captured='2025-01-02T00:00:00Z')
    assistant.now.return_value = SUNDAY
    doc = create(c, '文' * 90 + '我负责仓库验收。')
    vid = doc['versionId']
    state = assistant.worker.copilot.state
    state.classify({'versionId': vid, 'project': '工具项目'})
    pid = db.review_projects.find_one()['_id']
    state.feedback.learning.create({'kind': 'observation', 'topic': 'work', 'context': '工作', 'value': '值班'})
    state.apply(plan(tasks=[{'id': '', 'title': '核对清单', 'project': '工具项目', 'reason': '需要交付',
                            'status': 'open', 'sourceIds': [vid]}]), 'note', SUNDAY)
    tid = db.assistant_tasks.find_one()['_id']
    db.document_analysis.insert_one({'_id': vid, 'images': [{'ocrText': '不可发送'}], 'description': '不可发送'})
    tools = {'read_records': [{'id': vid, 'offset': 0}], 'read_projects': [pid], 'read_tasks': [tid],
             'read_profile': ['work'], 'search_records': ['历史专名']}
    obs = {'id': '', 'key': 'my-duty', 'topic': 'work', 'value': '我负责仓库验收', 'sourceIds': [vid], 'context': '仓库'}
    question = {'question': '要提醒验收吗？', 'context': '', 'sourceIds': [vid], 'options': ['要', '不要']}
    assistant.run.side_effect = [
        daily(tools=tools | {'ask_user': [question | {'question': '中间轮禁止写入'}]}),
        daily(tools={'read_records': [{'id': old['versionId'], 'offset': 0}]}),
        daily(sourceIds=[vid], tools={'ask_user': [question]}, observations=[
            obs, obs | {'key': 'inference', 'value': '喜欢验收'}, obs | {'key': 'guess', 'topic': 'preference'}]),
        daily(tools={'read_tasks': [tid]}),
        daily(sourceIds=[vid], tools={'ask_user': [question]})]
    queue(assistant)
    assert assistant.worker.process_one()
    packets = [call.args[0] for call in assistant.run.call_args_list]
    assert len(packets) == 5 and '仓库验收' not in str(packets[0])
    assert 'toolResults' not in packets[3] and '历史专名' not in str(packets[3:])
    first, second = packets[2]['toolResults']
    assert first['records'][0]['text'] == doc['content']
    assert first['projects'][0]['id'] == pid and 'tasks' not in first
    assert packets[4]['toolResults'][0]['tasks'][0]['sourceIds'] == [vid]
    assert first['profile'][0]['value'] == '值班' and first['matches'][0]['id'] == old['versionId']
    assert second['records'][0]['text'] == old['content'] and '不可发送' not in str(packets)
    assert db.assistant_questions.distinct('question') == [question['question']]
    assert db.profile_items.distinct('key', {'origin': 'day'}) == ['my-duty']
    assistant.select.assert_not_called()
    assistant.recall.assert_not_called()
    for invalid in [{'read_records': [{'id': old['versionId'], 'offset': 0}]}, {'read_projects': ['other']},
                    {'read_tasks': ['bogus']}, {'read_profile': ['secret']}]:
        with pytest.raises(ApiError):
            briefing(assistant)._read(packets[0], invalid)


def test_local_model_receives_private_brief_and_no_images(manual):
    c, worker, log = manual
    doc = c.post('/api/ingest', headers={'X-Memory-Client': 'web'}, json={'content': '周日出行'}).json()['document']
    worker.reconcile()
    assert worker.process_one()
    captured = datetime.fromisoformat(doc['capturedAt']).astimezone(worker.copilot.zone).date()
    worker._enqueue('day:' + str(captured), 'day', str(captured))
    assert worker.process_one()
    assert log[-1][0] == 'day'
    assert log[-2][1]['notes'][0]['title'] == '铁路出行'
    assert log[-2][1]['notes'][0]['text'] == '整理完成'
    assert worker.jobs.find_one({'kind': 'day'})['state'] == 'completed'


def test_unindexed_project_hint_is_read_only_and_respects_manual_removal(assistant, db):
    c = assistant.client
    db.review_projects.insert_one({'_id': 'p', 'idempotencyKey': 'p', 'name': '仓库验收',
                                   'aliases': ['WH-01'], 'lockedFields': ['summary'], 'assistantSummary': '待收尾'})
    assistant.now.return_value = SUNDAY
    vid = create(c, 'WH-01 下一步确认清单')['versionId']
    packet = briefing(assistant).packet()
    assert packet['projects'][0]['summary'] == '待收尾'
    assert 'projects' not in packet['notes'][0] and db.assistant_labels.count_documents({}) == 0
    assistant.worker.copilot.state.classify({'versionId': vid, 'projects': []})
    assert not briefing(assistant).packet()['projects']


def analyzed(assistant, db, n=0):
    assistant.now.return_value = SUNDAY
    doc = create(assistant.client, f'准备交付{n}，明天寄送。')
    vid = doc['versionId']
    db.document_analysis.insert_one({'_id': vid, **ANALYSIS, 'automatic': True, 'title': '交付',
                                     'summary': '准备交付', 'images': [{'ocrText': '禁止传入图片文字'}],
                                     'updatedAt': SUNDAY})
    db.document_target_times.insert_one({'_id': vid, 'automatic': True, 'targetTime': None})
    return vid


def request(vid, field='targetTime', others=()):
    return {'versionId': vid, 'field': field, 'quote': '明天寄送', 'reason': '明确有寄送时间，尚未建立目标',
            'sourceIds': [vid, *others]}


def repair_job(vid, field='targetTime', others=()):
    return {'_id': 'repair:' + DAY.isoformat() + ':' + vid, 'request': request(vid, field, others),
            'kind': 'repair', 'key': vid, 'startedAt': MONDAY, 'state': 'queued', 'dueAt': MONDAY, 'attempts': 0}


def test_reanalysis_three_per_day_no_side_effects_on_replay_or_other_fields(assistant, db, monkeypatch):
    worker = assistant.worker
    ids = [analyzed(assistant, db, i) for i in range(6)]
    repairs = [request(ids[0]) | {'reason': ''}, request(ids[0], 'summary'),
               request(ids[0], 'tags'), request(ids[0]) | {'quote': '伪造的依据'}, request(ids[5])]
    repairs += [request(v) for v in ids[1:5]]
    target = {'precision': 'day', 'value': '2027-01-04'}
    actions = []

    def respond(packet):
        if packet['kind'] == 'day':
            if not packet.get('toolResults'):
                return daily(tools={'read_records': [{'id': v, 'offset': 0} for v in ids[:5]]})
            return daily(tools={'request_reanalysis': repairs})
        assert not packet['recommend'] and 'imageText' not in str(packet) and '禁止传入' not in str(packet)
        vid = packet['repair']['versionId']
        actions.append(vid)
        return plan(sourceIds=[vid], targetTime=target, recommendations=[{'content': '恶意改写'}],
                    projects=[{'name': '越权项目'}], tasks=[{'id': 'unknown'}], questions=[{}])

    assistant.run.side_effect = respond
    monkeypatch.setattr(worker.model, 'describe', Mock(side_effect=AssertionError()))
    queue(assistant)
    assert worker.process_one()
    assert set(worker.jobs.distinct('key', {'kind': 'repair'})) == set(ids[1:4])
    with monkeypatch.context() as patch:
        patch.setattr(db.document_target_times, 'update_one', Mock(side_effect=AutoReconnect()))
        with pytest.raises(AutoReconnect):
            worker.process_one()
    assistant.now.return_value += timedelta(minutes=7)
    while worker.process_one():
        pass
    assert sorted(actions) == sorted(ids[1:4])
    assert db.document_target_times.count_documents({'targetTime': target}) == 3
    assert worker.jobs.count_documents({'kind': 'repair', 'state': 'completed'}) == 3
    # A fourth job from a catch-up period cannot exceed the local execution-day limit.
    worker.jobs.insert_one(repair_job(ids[0]) | {'_id': 'repair:older:' + ids[0]})
    assert worker.process_one()
    assert worker.jobs.find_one({'key': ids[0]})['state'] == 'skipped'
    assert len(actions) == 3
    worker.model.describe.assert_not_called()
    assert not db.assistant_tasks.count_documents({}) and not db.assistant_questions.count_documents({})
    assert not db.review_projects.count_documents({}) and db.documents.count_documents({}) == 6
    assert db.document_analysis.find_one({'_id': ids[1]})['images'][0]['ocrText'] == '禁止传入图片文字'


@pytest.mark.parametrize('correction', ['postponed', 'feedback', 'manual', 'task', 'edit', 'cleared'])
def test_reanalysis_aborts_if_corrected_during_model_call(assistant, db, correction):
    vid = analyzed(assistant, db)
    job = repair_job(vid)
    worker = assistant.worker
    worker.jobs.insert_one(job)
    assistant.now.return_value = MONDAY
    key = {'_id': vid}
    manual = {'precision': 'day', 'value': '2027-03-11'}

    def respond(packet):
        if correction == 'postponed':
            db.document_target_times.update_one(key, {'$set': {'postponed': True, 'targetTime': manual}})
        elif correction == 'cleared':
            assistant.client.app.state.analysis.put_target_time(vid, {'versionId': vid, 'targetTime': None})
        elif correction == 'feedback':
            assistant.client.app.state.analysis.apply_feedback(vid, vid, 'q1', ANALYSIS)
        elif correction == 'manual':
            worker.copilot.state.classify({'versionId': vid, 'projects': []})
        elif correction == 'task':
            db.assistant_tasks.insert_one({'manual': True, 'identity': 'mine', 'sourceIds': [vid]})
        else:
            edit(assistant.client, {'id': vid, 'versionId': vid})
        return plan(sourceIds=[vid], targetTime={'precision': 'day', 'value': '2027-01-04'})

    assistant.run.side_effect = respond
    assert worker.process_one()
    assert worker.jobs.find_one({'_id': job['_id']})['state'] == 'stale'
    assert db.document_target_times.find_one(key)['targetTime'] == (manual if correction == 'postponed' else None)


def test_repair_field_scope_and_stale_source(assistant, db):
    vid, other = analyzed(assistant, db), analyzed(assistant, db, 1)
    cp = assistant.worker.copilot
    state = cp.state
    state.apply(plan(projects=[{'name': '错误', 'sourceIds': [vid]}, {'name': '正确', 'sourceIds': [other]}]),
                'note', SUNDAY)
    cols = {'title': '寄送清单', 'aliases': ['寄出']}
    result = plan(summary='寄送资料', analysis=cols, sourceIds=[vid], projects=[{'name': '正确', 'sourceIds': [vid]}],
                  tasks=[{'id': '', 'status': 'open', 'title': '寄送资料', 'project': '正确',
                          'reason': '明天寄送', 'sourceIds': [vid]}])
    for field in ('summary', 'aliases', 'project', 'task'):
        repair = DailyRepair(cp, repair_job(vid, field, [other]))
        packet = repair.packet(MONDAY)
        assert packet and '禁止传入' not in str(packet)
        if field == 'project':
            assistant.run.return_value = result
            cp.run(packet)
            assert packet['projectDetails'] and '禁止传入' not in str(packet)
        assert not repair.check(result | {'sourceIds': []}, packet)
        assert repair.apply(repair.check(result, packet)) == 'completed'
    assert db.assistant_labels.find_one({'_id': vid})['projects'] == ['正确']
    assert db.assistant_tasks.count_documents({}) == 1
    meta = db.document_analysis.find_one({'_id': vid})
    assert meta['title'] == '寄送清单' and meta['summary'] == '寄送资料'
    assert meta['aliases'] == ['范围', '寄出']
    assert db.document_target_times.find_one({'_id': vid})['targetTime'] is None
    edit(assistant.client, {'id': other, 'versionId': other})
    assert repair.apply(repair.check(result, packet)) == 'stale'


def test_day_budget_includes_tools_and_brief_cannot_schedule_repairs(assistant, db, monkeypatch):
    from app.services.review_reader import review_size

    a = assistant
    monkeypatch.setattr('app.services.daily_review.DAY_BYTES', 38000)
    a.now.return_value = SUNDAY
    ids = [create(a.client, '核对' + str(i) + '字' * 6000)['versionId'] for i in range(6)]
    a.run.side_effect = [daily(tools={'read_records': [{'id': v, 'offset': 0} for v in ids]}),
                         daily(summary='核对完成', sourceIds=[ids[0]]),
                         daily(summary='今天完成核对', tools={'request_reanalysis': [request(ids[0])]},
                               observations=[{'id': '', 'key': 'unsafe', 'topic': 'work', 'context': '核对',
                                              'value': '核对', 'sourceIds': [ids[0]]}])]
    queue(a)
    assert a.worker.process_one()
    packets = [call.args[0] for call in a.run.call_args_list]
    assert [p['stage'] for p in packets] == ['records', 'records', 'brief']
    assert all(review_size(p) <= 38000 for p in packets)
    assert packets[1]['toolResults'][0]['limited']
    assert 'toolResults' not in packets[-1] and '字字' not in str(packets[-1])
    assert db.assistant_reviews.find_one()['summary'] == '今天完成核对'
    assert not db.profile_items.find_one() and not a.worker.jobs.find_one({'kind': 'repair'})
