from __future__ import annotations

import pytest
from pymongo.errors import AutoReconnect

from conftest import upload
from test_analysis import ASSISTANT, analysis_path, create, put_analysis, secured  # noqa: F401

QUESTIONS = '/api/questions'
CREATE = '/api/assistant/questions'
ANSWERS = '/api/assistant/answers'
PROFILE = '/api/assistant/profile'

OPTIONS = ['房间号', '订单号', '其他']
ANALYSIS = {'tags': ['住宿'], 'aliases': ['房间号'], 'description': '这条数字是房间号'}
OBSERVATION = {'key': 'standalone-number-purpose', 'value': '房间号', 'context': '单独记录的数字'}
RESULT = {'analysis': ANALYSIS, 'observations': [OBSERVATION]}


def ask(client, document, question='这个数字是什么意思？', **fields):
    response = client.post(CREATE, headers=ASSISTANT, json={
        'documentId': document['id'], 'versionId': document['versionId'],
        'question': question, 'options': OPTIONS, **fields})
    assert response.status_code == 200, response.text
    return response.json()['question']


def respond(client, question, **payload):
    return client.post(f"{QUESTIONS}/{question['id']}/response", json=payload)


def apply(client, question, result):
    return client.put(f"{ANSWERS}/{question['id']}/result", headers=ASSISTANT, json=result)


@pytest.mark.parametrize('prompt,expected', [
    ('两条记录属于同一个项目吗？', ['是', '否']),
    ('是否需要提前一天提醒？', ['需要', '不需要']),
    ('这里指的是「本地记忆库」，还是「云端记忆」？', ['本地记忆库', '云端记忆']),
    ('当前方案是保留、合并还是停用？', ['保留', '合并', '停用']),
    ('迁移进展如何？', ['还没开始', '进行中', '暂缓', '已完成']),
    ('准确的订单号是什么？', []),
    ('能否告诉我会议定在几号？', []),
])
def test_question_choices_when_assistant_returns_none(secured, prompt, expected):
    question = ask(secured, create(secured, '待核实'), prompt, options=[])
    assert question['options'] == expected
    assert secured.get(QUESTIONS).json()['questions'][0]['options'] == expected
    assert respond(secured, question, action='answer', text='用自己的话回答').is_success


def test_existing_pending_question_can_be_answered_by_choice_without_rewriting_on_read(secured, db):
    question = ask(secured, create(secured, '会议'), '需要提醒吗？', options=['提前一天', '提前一周'])
    assert question['options'] == ['提前一天', '提前一周']
    key = {'_id': question['id']}
    db.assistant_questions.update_one(key, {'$set': {'options': []}})
    [pending] = secured.get(QUESTIONS).json()['questions']
    assert pending['options'] == ['需要', '不需要']
    assert db.assistant_questions.find_one(key)['options'] == []
    assert respond(secured, pending, action='answer', option='未知').status_code == 400
    for _ in range(2):
        assert respond(secured, pending, action='answer', option='不需要').is_success
    [saved] = secured.get(ANSWERS, headers=ASSISTANT).json()['answers']
    assert saved['options'] == pending['options']
    assert saved['answer'] == {'option': '不需要', 'text': ''}


def test_question_answer_permissions_and_private_learning(secured, db):
    image = upload(secured, b'abc', 'image.png', 'image/png')
    doc = create(secured, '1203', [image['id']])
    images = [{'fileId': image['id'], 'ocrText': '12 楼', 'description': '楼层指示'}]
    assert put_analysis(secured, doc, images=images).status_code == 200

    question = ask(secured, doc)
    assert ask(secured, doc, '这个数字是什么意思?') == question
    assert secured.get(QUESTIONS).json() == {'questions': [question], 'nextCursor': None}
    assert secured.get(QUESTIONS, headers=ASSISTANT).status_code == 403
    assert secured.get(ANSWERS).status_code == secured.get(PROFILE).status_code == 403
    assert secured.post(CREATE, json={}).status_code == 403
    assert respond(secured, question, action='answer', option='无效选项').status_code == 400
    assert respond(secured, question, action='answer', text='  ').status_code == 400
    assert apply(secured, question, RESULT).status_code == 409

    payload = {'action': 'answer', 'option': '房间号', 'text': '这是酒店的房号'}
    assert respond(secured, question, **payload).status_code == 200
    assert respond(secured, question, **payload).status_code == 200
    assert respond(secured, question, action='skip').status_code == 409
    assert secured.get(QUESTIONS).json()['questions'] == []
    [answer] = secured.get(ANSWERS, headers=ASSISTANT).json()['answers']
    assert answer['answer'] == {'option': '房间号', 'text': '这是酒店的房号'}
    assert answer['staged'] is False

    saved = apply(secured, question, RESULT)
    assert saved.status_code == 200, saved.text
    assert saved.json()['analysisApplied'] is True
    assert apply(secured, question, RESULT).json() == saved.json()
    assert secured.get(ANSWERS, headers=ASSISTANT).json()['answers'] == []
    profile = secured.get(PROFILE, headers=ASSISTANT)
    assert profile.headers['cache-control'] == 'no-store'
    [entry] = profile.json()['evidence']
    assert entry['questionId'] == question['id']
    assert entry['observations'] == [OBSERVATION]

    analysis = secured.get(analysis_path(doc)).json()['analysis']
    assert analysis['images'] == images
    assert all(analysis[key] == value for key, value in ANALYSIS.items())
    assert 'feedbackIds' not in analysis
    assert db.documents.find_one({'_id': doc['versionId']})['content'] == '1203'


def test_skip_is_terminal_and_new_version_can_ask_again(secured):
    doc = create(secured, '1502')
    question = ask(secured, doc, options=[])
    assert respond(secured, question, action='skip').json()['question']['status'] == 'skipped'
    assert respond(secured, question, action='skip').status_code == 200
    assert respond(secured, question, action='answer', text='住宿').status_code == 409
    assert ask(secured, doc)['status'] == 'skipped'
    assert secured.get(QUESTIONS).json()['questions'] == []
    assert secured.get(ANSWERS, headers=ASSISTANT).json()['answers'] == []

    revised = secured.post(f"/api/documents/{doc['id']}/versions", json={
        'content': '1503', 'baseVersionId': doc['versionId']}).json()['document']
    response = secured.post(CREATE, headers=ASSISTANT, json={
        'documentId': doc['id'], 'versionId': doc['versionId'], 'question': '旧版本？'})
    assert response.status_code == 409
    assert ask(secured, revised)['status'] == 'pending'


def test_answer_on_old_version_can_teach_without_rewriting_current_version(secured, db):
    doc = create(secured, '1501')
    question = ask(secured, doc)
    assert respond(secured, question, action='answer', text='房间号').status_code == 200
    secured.post(f"/api/documents/{doc['id']}/versions", json={
        'content': '新的数字', 'baseVersionId': doc['versionId']})

    assert apply(secured, question, RESULT).json()['analysisApplied'] is False
    assert db.document_analysis.count_documents({}) == 0
    assert secured.get(PROFILE, headers=ASSISTANT).json()['evidence'][0]['observations'] == [OBSERVATION]


@pytest.mark.parametrize('shared', [False, True])
def test_global_or_shared_answer_cannot_apply_search_fields_to_one_note(secured, db, shared):
    ids = [create(secured, s)['versionId'] for s in ('甲', '乙')] if shared else []
    question = secured.post(CREATE, headers=ASSISTANT, json={
        'question': '这里通常指什么？', 'sourceIds': ids}).json()['question']
    assert respond(secured, question, action='answer', text='房间号').is_success
    assert secured.get(ANSWERS, headers=ASSISTANT).json()['answers'][0]['sourceIds'] == ids
    assert not apply(secured, question, RESULT).json()['analysisApplied']
    assert db.document_analysis.count_documents({}) == 0


def test_answer_replays_staged_plan_after_database_error(secured, monkeypatch):
    doc = create(secured, '1500')
    question = ask(secured, doc)
    assert respond(secured, question, action='answer', option=OPTIONS[0]).status_code == 200
    analysis = secured.app.state.analysis
    original = analysis.apply_feedback

    def failed_after_write(*args, **kwargs):
        original(*args, **kwargs)
        raise AutoReconnect()

    monkeypatch.setattr(analysis, 'apply_feedback', failed_after_write)
    assert apply(secured, question, RESULT).status_code == 503
    [answer] = secured.get(ANSWERS, headers=ASSISTANT).json()['answers']
    assert answer['staged']
    assert secured.get(PROFILE, headers=ASSISTANT).json()['evidence'] == []

    later = {'tags': ['更新过'], 'aliases': ['房间资料']}
    assert put_analysis(secured, doc, **later).status_code == 200
    monkeypatch.setattr(analysis, 'apply_feedback', original)
    assert apply(secured, question, {}).json()['analysisApplied'] is True
    assert secured.get(analysis_path(doc)).json()['analysis']['tags'] == ['更新过']
    assert len(secured.get(PROFILE, headers=ASSISTANT).json()['evidence']) == 1


def test_pending_questions_have_cursor_pagination(secured):
    questions = [ask(secured, create(secured, str(i))) for i in range(23)]
    first = secured.get(QUESTIONS).json()
    second = secured.get(QUESTIONS, params={'before': first['nextCursor']}).json()
    assert len(first['questions']) == 20
    assert len(second['questions']) == 3
    assert second['nextCursor'] is None
    assert {row['id'] for row in first['questions'] + second['questions']} == {row['id'] for row in questions}


@pytest.mark.parametrize('with_image', [False, True])
def test_skill_consumes_answers_before_analyzing_new_records(secured, monkeypatch, with_image):
    from urllib.error import HTTPError
    from test_memory_analysis_skill import skill

    image = upload(secured, b'abc', 'sample.png', 'image/png') if with_image else None
    answered_doc = create(secured, '1203', [image['id']] if image else None)
    queued_doc = create(secured, '1602')
    question = ask(secured, answered_doc)
    assert respond(secured, question, action='answer', option='房间号').status_code == 200

    class LocalMemory(skill.Memory):
        def __init__(self):
            pass

        def request(self, path, method='GET', payload=None, *, key=None, image=False):
            headers = ASSISTANT | ({'Idempotency-Key': key} if key else {})
            response = secured.request(method, path, headers=headers, json=payload)
            if not response.is_success:
                raise HTTPError(path, response.status_code, '', None, None)
            return response.content if image else response.json()

    calls = []

    def run_model(codex, directory, prompt, schema, attachments=()):
        calls.append(prompt)
        if attachments:
            assert len(calls) == 1 and with_image
            return {'results': [{
                'versionId': answered_doc['versionId'], 'tags': ['数字'], 'aliases': [],
                'description': '数字和图片', 'images': [
                    {'fileId': image['id'], 'ocrText': '楼层指示', 'description': '门牌'}],
                'targetTime': None, 'note': None, 'question': None,
            }]}
        if 'canUpdateAnalysis' in prompt:
            assert len(calls) == (2 if with_image else 1)
            assert '1203' in prompt
            return RESULT
        assert '"sampleSize": 1' in prompt and '"value": "房间号"' in prompt
        assert '1602' in prompt
        assert ('1203' in prompt) is not with_image  # Only the image pass has already checked the target.
        results = [{
            'versionId': queued_doc['versionId'], 'tags': ['数字'], 'aliases': [],
            'description': '一条数字速记', 'images': [], 'targetTime': None, 'note': None,
            'question': {'question': '1602 也是房间号吗？', 'options': ['是', '否']},
        }]
        if not with_image:
            results.append({'versionId': answered_doc['versionId'], 'tags': [], 'aliases': [],
                            'description': '一条数字速记', 'images': [], 'targetTime': None,
                            'note': None, 'question': None})
        return {'results': results}

    monkeypatch.setattr(skill, 'run_model', run_model)
    monkeypatch.setattr(skill.shutil, 'which', lambda _: '/bin/codex')
    assert skill.run(LocalMemory(), dry_run=False, codex_bin='codex') == 0
    assert len(calls) == (3 if with_image else 2)
    final = secured.get(analysis_path(answered_doc)).json()['analysis']
    assert final['aliases'] == ['房间号']
    if with_image:
        assert final['images'][0]['ocrText'] == '楼层指示'
    [new_question] = secured.get(QUESTIONS).json()['questions']
    assert new_question['question'] == '1602 也是房间号吗？'
    assert secured.get(ANSWERS, headers=ASSISTANT).json()['answers'] == []
