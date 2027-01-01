"""Automatic profile maintenance, explicit corrections and private semantic projection."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pymongo.errors import AutoReconnect

from app.services.assistant_state import checked_updates
from app.services.memory_providers import RemoteError, profile_label
from test_analysis import create
from test_copilot import ASK, KEY, assistant, plan  # noqa: F401

PATH = '/api/profile'
BASE = {'id': '', 'key': 'cover-color', 'topic': 'preference', 'context': '读书笔记封面', 'value': '蓝色'}
CHANGE = '以后我的读书笔记封面改为绿色，请记住。'


@pytest.fixture
def person(assistant, monkeypatch):
    monkeypatch.setattr('app.services.learning.utcnow', assistant.now)
    assistant.cp = assistant.client.app.state.copilot
    return assistant


def observe(person, doc, *, kind='note', **fields):
    packet = person.cp.packet(kind, person.cp._notes([doc['versionId']]), [])
    if kind == 'week':
        # This helper exercises the storage/identity layer after a verified read.
        packet['notes'] = person.cp._notes([doc['versionId']])
        packet['profileItems'] = person.cp.state.feedback.learning.context()
    obs = BASE | {'sourceIds': [doc['versionId']]} | fields
    checked = checked_updates(plan(observations=[obs]), packet)
    person.cp.state.apply(checked, kind, person.now())
    return checked


def items(person):
    return person.client.get(PATH).json()['items']


def chat(person, question=CHANGE, *, item=None, action='set', value='绿色', key='test-turn-01', **overrides):
    proposal = BASE | {'action': action, 'value': value, 'quote': question, 'id': item['id'] if item else ''}
    person.run.return_value = {'answer': '收到', 'searches': [], 'sourceIds': [], 'profileChanges': [proposal | overrides]}
    r = person.client.post(ASK, headers={'Idempotency-Key': key}, json={'question': question})
    assert r.status_code == 200, r.text
    return r.json()['message']


def test_note_review_chat_replay_and_protected_correction(person, db):
    source = create(person.client, '我一直用蓝色封面')
    observe(person, source)
    [first] = items(person)
    assert first['origin'] == 'note' and first['status'] == 'confirmed' and not first['protected']
    assert first['sources'][0]['excerpt'] == source['content']
    person.now.return_value += timedelta(seconds=2)
    other = create(person.client, '我每次写读书笔记都选浅蓝色封面')
    observe(person, other, kind='week', id=first['id'], value='浅蓝色')
    [second] = items(person)
    assert second['origin'] == 'week' and second['id'] == first['id'] and second['revision'] == 2
    assert second['history'][0]['value'] == '蓝色'
    person.now.return_value += timedelta(seconds=1)
    reply = chat(person, item=second)
    assert reply['profileChanges'] == [{'id': second['id'], 'context': BASE['context'], 'value': '绿色', 'action': 'set'}]
    assert chat(person, item=second) == reply
    person.run.assert_called_once()
    [updated] = items(person)
    assert not updated['statement'] and updated['protected'] and updated['origin'] == 'chat'
    assert updated['value'] == '绿色' and updated['revision'] == 3
    assert updated['sources'][0]['versionId'] == other['versionId']
    assert not observe(person, source, kind='day', id=first['id'])['observations']
    observe(person, other, kind='week', key='alternate-key', value='浅蓝色')
    assert items(person) == [updated]
    assert db.documents.find_one({'_id': source['versionId']})['content'] == source['content']


@pytest.mark.parametrize('question,quote', [
    ('我喜欢绿色吗？', '我喜欢绿色'),
    ('请找出那条写着“以后我只用绿色”的笔记', '以后我只用绿色'),
    ('如果我喜欢绿色，你会怎么办？', '我喜欢绿色'),
    ('这次用绿色', '这次用绿色'),
    ('你认识我吗？', '请记住，我爱绿色'),
    ('客户说以后我都用绿色', '以后我都用绿色'),
])
def test_only_direct_current_turn_can_change_understanding(person, question, quote):
    msg = chat(person, question, quote=quote)
    assert msg['profileChanges'] == [] and not items(person)


def test_correction_in_settings_retired_cloud_hints_and_disabled_topics(person, db):
    c = person.client
    doc = create(c, '我一直用蓝色封面')
    assert not observe(person, doc, sourceIds=['unseen'])['observations']
    observe(person, doc)
    [old] = items(person)
    item_path = PATH + '/' + old['id']
    new = c.patch(item_path, json={'revision': old['revision'], 'value': '绿色'}).json()['item']
    assert new['protected'] and new['origin'] == 'owner'
    label = profile_label(person.cp.settings.memory_user_id, old['id'])
    person.recall.return_value = [
        {'content': '以前喜欢蓝色', 'source': 'semantic', 'metadata': {'label': label}},
        {'content': '此前喜欢蓝色', 'source': 'semantic'},
        {'content': '蓝色封面', 'source': 'episodic', 'metadata': {'version_id': doc['versionId']}}]
    person.run.return_value = {'answer': '绿色', 'sourceIds': [], 'searches': []}
    assert c.post(ASK, headers=KEY, json={'question': '我用什么颜色的读书笔记封面？'}).status_code == 200
    sent = person.run.call_args.args[0]
    assert '蓝色' not in str(sent) and sent['profileItems'][0]['value'] == '绿色'
    assert old['id'] in str(sent['context'])
    reply = chat(person, '请停用这条读书笔记封面偏好', item=new, action='disable', value='')
    assert reply['profileChanges'][0]['action'] == 'disable'
    assert person.cp.recall('笔记封面') == ([], [])
    [disabled] = items(person)
    assert disabled['status'] == 'disabled'
    assert person.cp.state.feedback.learning.context()[0]['value'] == ''
    assert not observe(person, doc, id=new['id'])['observations']
    assert db.profile_items.count_documents({}) == 1
    chat(person, '请恢复读书笔记封面用紫色的偏好', item=disabled, key='test-restore-01', value='紫色')
    [restored] = items(person)
    assert restored['status'] == 'confirmed' and restored['value'] == '紫色'


def test_stale_answer_cannot_overwrite_concurrent_settings_edit(person, db):
    chat(person)
    [original] = items(person)
    proposal = BASE | {'id': original['id'], 'action': 'set', 'quote': CHANGE}

    def simultaneous(packet):
        c = person.client
        c.patch(PATH + '/' + original['id'], json={'revision': 1, 'value': '紫色'}).raise_for_status()
        return {'answer': '明白', 'searches': [], 'sourceIds': [], 'profileChanges': [proposal]}

    person.run.side_effect = simultaneous
    msg = person.client.post(ASK, headers=KEY, json={'question': CHANGE}).json()['message']
    assert '未覆盖' in msg['answer'] and not msg['profileChanges']
    assert items(person)[0]['value'] == '紫色'


def test_recover_chat_after_profile_write_before_receipt(person, db, monkeypatch):
    with monkeypatch.context() as patch:
        learning = person.cp.state.feedback.learning
        apply_chat = learning.apply_chat

        def lost_receipt(row):
            apply_chat(row)
            raise AutoReconnect()

        patch.setattr(learning, 'apply_chat', lost_receipt)
        person.run.return_value = {'answer': '明白', 'searches': [], 'sourceIds': [],
                                   'profileChanges': [BASE | {'action': 'set', 'quote': CHANGE, 'value': '绿色'}]}
        response = person.client.post(ASK, headers=KEY, json={'question': CHANGE})
        assert response.status_code == 503
    assert not db.assistant_messages.count_documents({})
    msg = person.client.post(ASK, headers=KEY, json={'question': CHANGE}).json()['message']
    assert msg['profileChanges'][0]['value'] == '绿色'
    assert len(items(person)) == 1 and items(person)[0]['revision'] == 1
    person.run.assert_called_once()


def test_semantic_outbox_checks_version_and_identity_and_withdraws_only_own_item(person, db, monkeypatch):
    chat(person)
    [item] = items(person)
    api = person.cp.aae
    label = profile_label(api.settings.memory_user_id, item['id'])
    stored = {}
    writes = []
    monkeypatch.setattr(api, '_token', lambda: 'mock')
    record = {'id': 'private1', 'label': label, 'user_id': api.settings.memory_user_id, 'visibility': 'private'}

    def get(url, **kw):
        assert url.endswith('/memory/semantic') and not kw['allow_redirects']
        assert kw['params']['visibility'] == 'private' and kw['params']['label'] == label
        return SimpleNamespace(status_code=200, json=lambda: {'entries': [stored.copy()] if stored else []})

    def post(url, **kw):
        body = kw['json']
        assert body['visibility'] == 'private' and body['user_id'] == api.settings.memory_user_id
        if url.endswith('/memory/semantic'):
            assert body['upsert'] and body['label'] == label
            writes.append(body)
            return SimpleNamespace(status_code=202, json=lambda: {'acknowledged': True, 'label': label})
        assert '/memory/semantic/private1/withdraw?' in url and 'if_visibility=private' in url
        stored.clear()
        return SimpleNamespace(status_code=200, json=lambda: {'withdrawn': True})

    monkeypatch.setattr('requests.get', get)
    monkeypatch.setattr('requests.post', post)

    def step():
        person.now.return_value += timedelta(minutes=5)
        assert person.worker.sync_profile_one()
        return db.profile_items.find_one({'_id': item['id']})

    assert 'cloudRevision' not in step() and writes[0]['metadata']['revision'] == '1'
    assert item['context'] in writes[0]['text'] and item['value'] not in writes[0]['text']
    assert writes[0]['metadata']['value'] == item['value']
    assert step()['syncCheck'] == 2  # queued without a stored version
    stored.update(record, metadata=writes[0]['metadata'] | {'value': '旧结论'}, content=writes[0]['text'])
    assert 'cloudRevision' not in step()  # even a matching label and revision require exact values
    stored.update(metadata=writes[0]['metadata'])
    assert step()['cloudRevision'] == 1
    path = PATH + '/' + item['id']
    person.client.patch(path, json={'revision': 1, 'value': '紫色'}).raise_for_status()
    assert step()['cloudRevision'] == 1
    assert writes[0]['idempotency_key'] != writes[1]['idempotency_key']
    assert step()['cloudRevision'] == 1  # old remote value cannot acknowledge this update
    stored.update(metadata=writes[1]['metadata'], content=writes[1]['text'])
    assert step()['cloudRevision'] == 2
    person.client.patch(path, json={'revision': 2, 'status': 'disabled'}).raise_for_status()
    stored['user_id'] = 'another-owner'
    assert step()['syncError'] and stored
    stored.update(record)
    assert step()['cloudRevision'] == 2 and not stored
    step()
    saved = step()
    assert saved['cloudRevision'] == 3 and 'syncAt' not in saved and 'syncError' not in saved
    assert len(writes) == 2


def test_cloud_outage_and_concurrent_owner_edit_preserve_newer_revision(person, db, monkeypatch):
    chat(person)
    [item] = items(person)
    path = PATH + '/' + item['id']
    worker = person.worker

    def edit_in_flight(row):
        person.client.patch(path, json={'revision': 1, 'value': '紫色'}).raise_for_status()
        return True

    monkeypatch.setattr(worker.aae, 'sync_profile', edit_in_flight)
    assert worker.sync_profile_one()
    saved = db.profile_items.find_one({'_id': item['id']})
    assert saved['revision'] == 2 and 'syncAt' in saved and 'cloudRevision' not in saved
    monkeypatch.setattr(worker.aae, 'sync_profile', Mock(side_effect=RemoteError('fixture')))
    assert worker.sync_profile_one() and not worker.sync_profile_one()
    assert items(person)[0]['value'] == '紫色'
    assert '重试' in person.client.get('/api/copilot').json()['message']


def test_pre_upgrade_auto_observation_has_no_false_owner_or_source_and_preserves_edits(person, db):
    learning = person.cp.state.feedback.learning
    now = person.now()
    legacy = {'_id': 'ask_legacy', 'key': 'owner-observation', 'manual': True, 'requestId': 'observed:test',
              'revision': 1, 'kind': 'observation', 'context': '工作方式', 'value': '每周会复盘', 'status': 'pending',
              'updatedAt': now, 'learnedAt': now, 'confirmedAt': None, 'term': '', 'alias': '',
              'scope': 'notes', 'versionIds': []}
    db.profile_items.insert_one(legacy)
    db.profile_items.insert_one(legacy | {'_id': 'ask_corrected', 'requestId': 'observed:old',
                                          'status': 'disabled', 'revision': 2})
    learning.upgrade()
    learning.upgrade()
    old, corrected = items(person)
    assert old['status'] == 'confirmed' and not old['protected'] and old['origin'] == 'legacy'
    assert not old['sources'] and not old['statement']
    assert corrected['protected'] and corrected['status'] == 'disabled'
    assert old['key'] != corrected['key']


def test_chat_does_not_include_obsolete_source_even_when_subject_mentions_notes(person):
    c = person.client
    old = create(c, '我用蓝色封面')
    observe(person, old)
    [first] = items(person)
    latest = create(c, '我用浅蓝色封面')
    person.now.return_value += timedelta(seconds=1)
    observe(person, latest, kind='week', id=first['id'], value='浅蓝色')
    person.now.return_value += timedelta(seconds=1)
    chat(person, item=items(person)[0])
    person.run.side_effect = [{'searches': ['蓝色']}, {'answer': '绿色', 'sourceIds': [], 'searches': []}]
    c.post(ASK, headers=KEY, json={'question': '我用什么颜色的读书笔记封面？'}).raise_for_status()
    assert all('蓝色' not in str(call.args[0]['notes']) for call in person.run.call_args_list[-2:])
    person.run.side_effect = None
    person.run.return_value = {'answer': '当时用蓝色', 'sourceIds': [old['versionId']], 'searches': []}
    evidence = c.post(ASK, headers={'Idempotency-Key': 'history-query'}, json={'question': '找那条原文'})
    assert evidence.json()['message']['sources'][0]['versionId'] == old['versionId']


@pytest.mark.integration
def test_mongo_profile_revision_history_and_chat_replay(settings, real_db, monkeypatch):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from app.config import _token_hashes
    from app.main import create_app
    from app.services.recommendations import Recommendations
    from test_analysis import OWNER

    config = replace(settings, api_token_hashes=_token_hashes('test-owner'), openai_api_key='fixture',
                     aae_project_id='fixture', aae_service_account_token='fixture')
    monkeypatch.setattr(Recommendations, 'start', lambda self: None)
    with TestClient(create_app(config, real_db), headers=OWNER) as c:
        cp = c.app.state.copilot
        monkeypatch.setattr(cp, 'recall', lambda query: ([], []))
        run = Mock(return_value={'answer': '明白', 'searches': [], 'sourceIds': [],
                                 'tools': {'read_projects': [], 'read_notes': [], 'read_tasks': False,
                                           'read_schedule': False},
                                 'profileChanges': [BASE | {'action': 'set', 'quote': CHANGE, 'value': '绿色'}]})
        monkeypatch.setattr(cp.model, 'ask', run)
        result = c.post(ASK, json={'question': CHANGE}, headers=KEY)
        [item] = result.json()['message']['profileChanges']
        assert c.post(ASK, json={'question': CHANGE}, headers=KEY).json() == result.json()
        run.assert_called_once()
        url = PATH + '/' + item['id']
        updated = c.patch(url, json={'revision': 1, 'value': '紫色'}).json()['item']
        assert updated['history'][0]['value'] == '绿色' and updated['revision'] == 2
        assert c.patch(url, json={'revision': 1, 'value': '红色'}).status_code == 409
        assert cp.state.feedback.learning.context()[0]['value'] == '紫色'
    with TestClient(create_app(config, real_db), headers=OWNER) as c:
        assert c.get(PATH).json()['items'] == [updated]
