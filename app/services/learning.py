"""Private owner corrections and explicitly published, version-scoped term aliases."""
from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from threading import Lock

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..core import ApiError, check_idempotency_key, iso, new_id, require, text_field, utcnow
from .evidence import identity, with_sources
from .google_calendar import document_content
from .profile_updates import TOPICS

CANDIDATE_LIMIT = 50
STALE = '学习记录已变化，请刷新后重试'
FIELDS = ('kind', 'status', 'context', 'value', 'term', 'alias', 'scope')
APPROVED = {'kind': 'term', 'status': 'confirmed', 'versionIds.0': {'$exists': True}}
ANSWERED = {'processedAt': {'$exists': True}, 'result.observations.0': {'$exists': True}}
TERM_TEXT = re.compile(r'[\w .+&/#（）()、·-]+')


def published_aliases(db: Database, words: list[str] | None = None) -> dict[str, list[str]]:
    """Read only the public overlay. No private text is joined into regular searches."""
    query = APPROVED
    if words:
        query = query | {'alias': {'$regex': '|'.join(re.escape(word) for word in words), '$options': 'i'}}
    aliases = {}
    for row in db.profile_items.find(query, {'_id': 0, 'alias': 1, 'versionIds': 1}):
        for version in row['versionIds']:
            aliases.setdefault(version, []).append(row['alias'])
    return aliases


def _term_text(value: str) -> bool:
    return len(value) >= 2 and bool(TERM_TEXT.fullmatch(value)) and any(c.isalpha() for c in value)


def _from_answer(question: dict, observation: dict) -> dict:
    """Historical answers are immutable. Suggest a split, never publish it without owner review."""
    key = observation['key']
    parts = set(key.split('-'))
    kind = ('preference' if parts & {'preference', 'habit'} else
            'term' if parts & {'shorthand', 'abbr', 'abbreviation', 'acronym', 'term', 'alias'} else 'observation')
    scope = 'calendar' if 'calendar' in key or re.search('日历|日程', observation['context']) else 'notes'
    match = re.search(r'「([A-Za-z][A-Za-z0-9.-]{1,39})」\s*(?:指|表示|是)\s*([^，。；（(\n]{2,100})',
                      observation['value']) if kind == 'term' else None
    term, alias = (match[1], match[2].strip()) if match else ('', '')
    if not _term_text(alias) or term.casefold() == alias.casefold():
        term = alias = ''
    return observation | {'_id': question['_id'] + '.' + key, 'revision': 0, 'kind': kind,
                          'status': 'confirmed', 'scope': scope, 'term': term,
                          'alias': alias, 'learnedAt': question['processedAt'],
                          'updatedAt': question['processedAt'], 'confirmedAt': question.get('respondedAt'),
                          'versionIds': []}


def _public(item: dict, question: dict) -> dict:
    answer = question.get('answer', {})
    return {k: item[k] for k in FIELDS} | {
        'id': item['_id'], 'revision': item['revision'], 'key': item['key'],
        'documentId': question.get('documentId'), 'versionId': question.get('versionId'),
        'question': question.get('question'),
        'sourceAnswer': ' · '.join(filter(None, (answer.get('option'), answer.get('text')))) or None,
        'learnedAt': iso(item['learnedAt']), 'updatedAt': iso(item['updatedAt']),
        'confirmedAt': iso(item.get('confirmedAt')), 'appliedCount': len(item['versionIds'])}


def _topic(row: dict) -> str:
    return row.get('topic') or {'preference': 'preference', 'term': 'term'}.get(row['kind'], 'other')


def _fields(payload: dict, current: dict) -> dict:
    data = {**current, **payload}
    kind = data.get('kind')
    require(kind in ('term', 'preference', 'observation'), '请选择术语、偏好或观察')
    topic = _topic(data)
    require(topic in TOPICS, '画像分类无效')
    status = data.get('status', 'confirmed')
    require(status in ('confirmed', 'disabled'), '学习状态无效')
    scope = data.get('scope', 'notes')
    require(scope in ('calendar', 'notes'), '请选择日历或非日历记录')
    term = alias = ''
    if kind == 'term':
        term = text_field(data.get('term', ''), '短称', 40)
        alias = text_field(data.get('alias', ''), '检索别名', 100)
        if term or alias or not current:
            for name, value in [('短称', term), ('检索别名', alias)]:
                require(_term_text(value), f'{name}须至少两个字符，包含字母或汉字')
            require(term.casefold() != alias.casefold(), '短称与别名不能相同')
    return {'kind': kind, 'topic': topic, 'status': status, 'scope': scope, 'term': term, 'alias': alias,
            'context': text_field(data.get('context'), '适用范围', 400, required=True),
            'value': text_field(data.get('value'), '内容', 400, required=True)}


class LearningService:
    def __init__(self, db: Database):
        self.db = db
        self.items = db.profile_items
        self.questions = db.assistant_questions
        self.publish_lock = Lock()
        self.write_lock = Lock()

    def upgrade(self) -> None:
        """Index earlier answers and observations without changing questions or note content."""
        for item in self.items.find({'origin': None, 'kind': {'$exists': True}, 'revision': {'$exists': True}}):
            inferred = (str(item.get('requestId', '')).startswith('observed:')
                        and item['revision'] == 1 and item['status'] == 'pending')
            origin = 'legacy' if inferred else 'owner'
            fields = {'origin': origin, 'protected': not inferred, 'topic': _topic(item),
                      'status': 'disabled' if item['status'] == 'disabled' else 'confirmed',
                      'syncAt': utcnow()}
            if item.get('manual'):
                fields['key'] = 'local-' + identity(item['_id'])[:20]
            elif '.' in item['_id']:
                fields['questionId'] = item['_id'].partition('.')[0]
            self.items.update_one({'_id': item['_id'], 'origin': None}, {'$set': fields})
        for question in self.questions.find(ANSWERED | {'profileAppliedAt': None}).sort('_id', 1):
            self.from_answer(question)

    def from_answer(self, question: dict) -> None:
        if question.get('profileAppliedAt') or 'processedAt' not in question:
            return
        for obs in question['result']['observations']:
            row = _from_answer(question, obs)
            current = self.items.find_one({'_id': row['_id']})
            if current:
                continue
            targets = question.get('sourceIds') or ([question['versionId']] if question.get('versionId') else [])
            change = {'topic': _topic(row), 'id': '', 'action': 'set'} | obs
            change['sourceIds'] = obs.get('sourceIds') or targets
            self.learn(change, 'answer', question['processedAt'], question=question, template=row)
        self.questions.update_one({'_id': question['_id']}, {'$set': {'profileAppliedAt': utcnow()}})

    def _page(self, before: str | None, size: int) -> tuple[list, str | None]:
        query = {'_id': {'$lt': before}} if before else {}
        rows = list(self.items.find(query).sort('_id', DESCENDING).limit(size + 1))
        return rows[:size], rows[size - 1]['_id'] if len(rows) > size else None

    def _public(self, rows: list[dict]) -> list[dict]:
        qids = [row['questionId'] for row in rows if row.get('questionId')]
        questions = {q['_id']: q for q in self.questions.find({'_id': {'$in': qids}})} if qids else {}
        result = []
        for item in rows:
            question = questions.get(item.get('questionId'), {})
            ids = item.get('sourceIds', question.get('sourceIds', []))[-12:]
            entry = _public(item, question)
            entry.update(origin=item['origin'], protected=item['protected'], topic=item['topic'],
                         statement=item.get('statement', ''), sourceIds=ids,
                         history=[dict(h, updatedAt=iso(h['updatedAt'])) for h in reversed(item.get('history', []))])
            if item.get('basis'):
                entry.update(basis=item['basis'], evidenceCount=item['evidenceCount'],
                             firstObservedAt=iso(item['firstObservedAt']), lastObservedAt=iso(item['lastObservedAt']),
                             validUntil=iso(item.get('validUntil')))
            result.append(entry)
        return with_sources(self.db, result)

    def list(self, before: str | None = None) -> dict:
        rows, cursor = self._page(before, 20)
        return {'items': self._public(rows), 'nextCursor': cursor}

    def evidence(self, before: str | None) -> dict:
        rows, cursor = self._page(before, 100)
        evidence = []
        for item in rows:
            if item['status'] == 'confirmed' and (not item.get('validUntil') or item['validUntil'] > utcnow()):
                ref = {'questionId': item.get('questionId')}
                if not ref['questionId']:
                    ref['itemId'] = item['_id']
                evidence.append(ref | {'learnedAt': iso(item['updatedAt']),
                                       'observations': [{k: item[k] for k in ('key', 'context', 'value')}]})
        return {'evidence': evidence, 'nextCursor': cursor}

    def context(self, *, review: bool = False) -> list[dict]:
        # Personal corrections are small and take priority, independent of the UI's
        # pagination. Never give the model the value/history of a retired item.
        fields = {k: 1 for k in ('key', 'context', 'value', 'topic', 'protected', 'status', 'revision')}
        query = {'origin': {'$exists': True}}
        if review:
            fields.update(basis=1, validUntil=1, lastObservedAt=1, evidenceCount=1)
        else:
            query['$or'] = [{'validUntil': None}, {'validUntil': {'$gt': utcnow()}}]
        rows = self.items.find(query, fields).sort([('protected', -1), ('updatedAt', -1)])
        return [{'id': r['_id'], 'key': r['key'], 'topic': r['topic'], 'context': r['context'],
                 'value': r['value'] if r['status'] == 'confirmed' else '', 'protected': r['protected'],
                 'disabled': r['status'] != 'confirmed', 'revision': r['revision']} |
                ({'basis': r['basis'], 'lastObservedAt': iso(r['lastObservedAt']),
                  'evidenceCount': r['evidenceCount'], 'validUntil': iso(r.get('validUntil'))}
                 if r.get('basis') and r['status'] == 'confirmed' else {}) for r in rows]

    def create(self, payload: dict, key: str | None = None) -> dict:
        require('status' not in payload, '新增画像默认生效')
        fields = _fields(payload, {})
        now, item_id = utcnow(), new_id('ask')
        item = fields | {'_id': item_id, 'key': 'owner-' + identity(item_id)[:20], 'manual': True,
                         'origin': 'owner', 'protected': True, 'statement': fields['value'],
                         'revision': 1, 'learnedAt': now, 'updatedAt': now, 'versionIds': [],
                         'confirmedAt': now, 'syncAt': now}
        if check_idempotency_key(key):
            item.update(requestId=key, requestFields=fields)
        try:
            self.items.insert_one(item)
        except DuplicateKeyError:
            replay = self.items.find_one({'requestId': key}) if key else None
            if not replay:
                raise
            require(all(fields.get(k) == v for k, v in replay['requestFields'].items()),
                    '该幂等键已用于不同的学习记录', 409)
            item = replay
        return {'item': self._public([item])[0]}

    def _current(self, item_id: str, payload: dict) -> dict:
        require(type(payload.get('revision')) is int, '请提交画像版本')
        item = self.items.find_one({'_id': item_id})
        require(item is not None, '没有这条画像', 404)
        require(item['revision'] == payload['revision'], STALE, 409)
        return item

    def _replace(self, current: dict, fields: dict) -> dict | None:
        history = {k: current[k] for k in ('origin', 'value', 'context', 'updatedAt')}
        fields['priorSourceIds'] = list(dict.fromkeys(
            current.get('priorSourceIds', []) + current.get('sourceIds', [])))[-120:]
        fields.update(versionIds=[], syncAt=utcnow())
        if not fields.get('basis'):
            fields.update(basis=None, validUntil=None, weekPeriod=None)
        return self.items.find_one_and_update(
            {'_id': current['_id'], 'revision': current['revision']},
            {'$set': fields, '$inc': {'revision': 1},
             '$push': {'history': {'$each': [history], '$slice': -20}},
             '$unset': {'syncError': '', 'syncCheck': '', 'syncLease': ''}},
            return_document=ReturnDocument.AFTER)

    def edit(self, item_id: str, payload: dict) -> dict:
        current = self._current(item_id, payload)
        fields = _fields(payload, current)
        if current['revision'] and all(current[k] == v for k, v in fields.items()):
            return {'item': self._public([current])[0]}
        now = utcnow()
        if fields['kind'] == 'term' and fields['term'] and fields['value'] == current['value'] and (
                current['term'] != fields['term'] or current['alias'] != fields['alias']):
            fields['value'] = f"{fields['term']} 指 {fields['alias']}"
        fields.update(protected=True, origin='owner', updatedAt=now,
                      confirmedAt=now if fields['status'] == 'confirmed' else current['confirmedAt'])
        if fields['value'] != current['value']:
            fields['statement'] = fields['value']
        saved = self._replace(current, fields)
        require(saved is not None, STALE, 409)
        return {'item': self._public([saved])[0]}

    def learn(self, change: dict, origin: str, started, *, question: dict | None = None,
              template: dict | None = None, message_id: str = '') -> dict | None:
        """Merge one grounded assertion. Owner/chat edits outrank every inference."""
        chat = origin == 'chat'
        key = change['key']
        refs = change.get('sourceIds', [])
        if origin in ('note', 'day', 'week'):
            if not refs or self.db.documents.count_documents(
                    {'_id': {'$in': refs}, 'status': 'active'}) != len(refs):
                return None
        with self.write_lock:
            current = self.items.find_one({'_id': change['id']} if change.get('id') else {'key': key})
            if not current and not change.get('id'):
                # A newly worded inference must not resurrect a correction under a new key.
                current = self.items.find_one({'$or': [
                    {'context': change['context'], 'value': change['value']},
                    {'protected': True, 'history.value': change['value']},
                    {'protected': True, 'topic': change['topic'], 'context': change['context']},
                ]})
                if not chat and not current and refs and self.items.find_one({
                        'protected': True, 'topic': change['topic'], '$or': [
                            {'sourceIds': {'$in': refs}}, {'priorSourceIds': {'$in': refs}}]}, {'_id': 1}):
                    return None
            if current:
                if message_id and current.get('messageId') == message_id:
                    return current
                if change.get('id') and (current['key'] != key or current['revision'] != change['revision']):
                    return None
                if not chat and (current['protected'] or current['status'] == 'disabled'):
                    return None
                if chat and not change.get('id'):
                    return None  # Updating an existing belief requires its visible id and revision.
                if current['updatedAt'] > started:
                    return None
                if not chat and current['context'] == change['context'] and current['value'] == change['value']:
                    if refs:
                        changes = {'$addToSet': {'sourceIds': {'$each': refs}}}
                        if current.get('basis') and change.get('basis') == current['basis']:
                            total = len(set(refs) | set(current.get('sourceIds', [])))
                            last = max(change['lastObservedAt'], current['lastObservedAt'])
                            changes['$set'] = {'lastObservedAt': last, 'evidenceCount': total,
                                               'firstObservedAt': min(change['firstObservedAt'], current['firstObservedAt'])}
                            if current.get('validUntil'):
                                changes['$set']['validUntil'] = last + timedelta(days=30)
                        self.items.update_one({'_id': current['_id'], 'revision': current['revision']}, changes)
                    return current
            elif change.get('id') or change['action'] == 'disable':
                return None

            base = current or template or {}
            if change['action'] == 'disable':
                fields = {'status': 'disabled'}
            else:
                topic = change['topic']
                kind = 'term' if topic == 'term' else 'preference' if topic == 'preference' else 'observation'
                fields = {'context': change['context'], 'value': change['value'], 'kind': kind,
                          'topic': topic, 'status': 'confirmed', 'confirmedAt': started if chat or question else None,
                          'scope': base.get('scope', 'notes'), 'term': '', 'alias': ''}
                if kind == 'term' and template:
                    fields.update(term=template['term'], alias=template['alias'])
            fields.update(origin=origin, protected=chat, updatedAt=started)
            if origin == 'week' and change.get('basis'):
                last = change['lastObservedAt']
                if current and current.get('lastObservedAt') and current['lastObservedAt'] > last:
                    return None
                fields.update(basis=change['basis'], firstObservedAt=change['firstObservedAt'],
                              lastObservedAt=last, evidenceCount=change['evidenceCount'], weekPeriod=change['period'],
                              validUntil=last + timedelta(days=30) if change['basis'] == 'recent' else None)
            if question:
                fields['questionId'] = question['_id']
            if chat:
                # Persist only the explicit profile decision, never a transcript or quote.
                fields.update(messageId=message_id, statement='')
            else:
                fields['sourceIds'] = refs
                if not question:
                    fields['questionId'] = None
            if current:
                return self._replace(current, fields)
            item = base | fields | {'_id': base.get('_id') or new_id('ask'), 'key': key,
                                    'revision': 0 if template else 1, 'learnedAt': started,
                                    'versionIds': [], 'syncAt': utcnow()}
            self.items.insert_one(item)
            return item

    def apply_chat(self, row: dict) -> dict:
        if 'profilePlan' not in row:
            return row
        saved = []
        for change in row['profilePlan']:
            item = self.learn(change, 'chat', row['createdAt'], message_id=row['_id'])
            if item:
                saved.append({'id': item['_id'], 'context': item['context'], 'action': change['action'],
                              'value': item['value'] if change['action'] == 'set' else ''})
        result = {'profileChanges': saved}
        if len(saved) < len(row['profilePlan']):
            result['answer'] = row['answer'] + '\n\n有画像内容已变化，未覆盖冲突项，请查看最新画像。'
        return {k: v for k, v in row.items() if k != 'profilePlan'} | result

    def _candidates(self, item: dict, before: str = '', selection: list[str] | None = None) -> Iterator[dict]:
        require(item['kind'] == 'term' and item['status'] == 'confirmed' and item['revision']
                and item['term'] and item['alias'], '请先确认并保存短称和检索别名', 409)
        calendar = item['scope'] == 'calendar'
        term = item['term']
        pattern = re.compile((r'(?<![A-Za-z0-9_])' if term[0].isascii() else '') + re.escape(term)
                             + (r'(?![A-Za-z0-9_])' if term[-1].isascii() else ''))
        query = {'status': 'active', 'source.kind': 'google_calendar' if calendar else {'$ne': 'google_calendar'},
                 'content': {'$regex': re.escape(term)}}
        if selection is not None:
            query['_id'] = {'$in': selection}
        elif before:
            query['_id'] = {'$lt': before}
        # Other meanings of this short name coexist, but never apply two to the same version.
        alias = item['alias'].casefold()
        exclude = set(item['versionIds'])
        conflict = {'$or': [{'scope': item['scope'], 'term': term}, {'alias': item['alias']}]}
        for rule in self.items.find(APPROVED | conflict, {'versionIds': 1}):
            exclude.update(rule['versionIds'])
        # Skip aliases already searchable in the existing metadata without a lookup per proposal.
        phrase = {'$regex': re.escape(item['alias']), '$options': 'i'}
        metadata = {'$or': [{key: phrase} for key in ('aliases', 'tags', 'description',
                                                       'images.ocrText', 'images.description')]}
        if '_id' in query:
            metadata['_id'] = query['_id']
        exclude.update(row['_id'] for row in self.db.document_analysis.find(metadata, {'_id': 1}))
        projection = {'content': 1, 'rootId': 1, 'capturedAt': 1, 'source.kind': 1}
        for doc in self.db.documents.find(query, projection).sort('_id', DESCENDING):
            if doc['_id'] in exclude:
                continue
            body = document_content(doc)
            text = body.partition('\n')[0] if calendar else body
            if calendar and text.startswith('已取消：'):
                continue
            match = pattern.search(text)
            if not match or alias in body.casefold():
                continue
            start, end = max(0, match.start() - 50), min(len(text), match.end() + 60)
            yield {'documentId': doc.get('rootId', doc['_id']), 'versionId': doc['_id'],
                   'capturedAt': iso(doc.get('capturedAt')), 'excerpt': text[start:end]}

    def preview(self, item_id: str, payload: dict) -> dict:
        item = self._current(item_id, payload)
        before = text_field(payload.get('before') or '', '翻页位置', 200)
        page = []
        for row in self._candidates(item, before):
            if len(page) == CANDIDATE_LIMIT:
                return {'candidates': page, 'nextCursor': page[-1]['versionId']}
            page.append(row)
        return {'candidates': page, 'nextCursor': None}

    def apply(self, item_id: str, payload: dict) -> dict:
        # Other rules can share the same short name. Serialize validation with publication.
        with self.publish_lock:
            return self._publish(item_id, payload)

    def _publish(self, item_id: str, payload: dict) -> dict:
        item = self._current(item_id, payload)
        selection = payload.get('versionIds')
        require(isinstance(selection, list) and 0 < len(selection) <= CANDIDATE_LIMIT,
                f'请勾选 1 至 {CANDIDATE_LIMIT} 条记录')
        ids = [text_field(v, '版本 ID', 200, required=True) for v in selection]
        require(len(set(ids)) == len(ids), '版本 ID 重复')
        allowed = {row['versionId'] for row in self._candidates(item, selection=ids)}
        require(set(ids).difference(item['versionIds']) == allowed, '候选记录已变化，请重新预览', 409)
        # A single atomic publication preserves OCR, hand-written aliases and the analysis lifecycle.
        prior = self.items.find_one_and_update({'_id': item_id, 'revision': item['revision']},
                                               {'$addToSet': {'versionIds': {'$each': ids}}})
        require(prior is not None, STALE, 409)
        added = set(ids).difference(prior['versionIds'])
        prior['versionIds'].extend(added)
        return {'applied': len(added), 'skipped': len(ids) - len(added), 'item': self._public([prior])[0]}
