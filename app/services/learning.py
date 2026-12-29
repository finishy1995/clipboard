"""Private owner corrections and explicitly published, version-scoped term aliases."""
from __future__ import annotations

import re
from collections.abc import Iterator
from threading import Lock

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..core import ApiError, check_idempotency_key, iso, new_id, require, text_field, utcnow
from .google_calendar import document_content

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


def _fields(payload: dict, current: dict) -> dict:
    data = {**current, **payload}
    kind = data.get('kind')
    require(kind in ('term', 'preference', 'observation'), '请选择术语、偏好或观察')
    status = data.get('status', 'pending' if kind == 'observation' else 'confirmed')
    require(status in ('pending', 'confirmed', 'disabled'), '学习状态无效')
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
    return {'kind': kind, 'status': status, 'scope': scope, 'term': term, 'alias': alias,
            'context': text_field(data.get('context'), '适用范围', 400, required=True),
            'value': text_field(data.get('value'), '内容', 400, required=True)}


class LearningService:
    def __init__(self, db: Database):
        self.db = db
        self.items = db.profile_items
        self.questions = db.assistant_questions
        self.publish_lock = Lock()

    def _page(self, before: str | None, size: int) -> tuple[list, str | None]:
        # Owner-created entries use the same chronological id space as the question feed.
        bounds = {'_id': {'$lt': before}} if before else {}
        projection = {'result.observations': 1, 'question': 1, 'answer': 1, 'processedAt': 1,
                      'respondedAt': 1, 'documentId': 1, 'versionId': 1}
        sources = list(self.questions.find(ANSWERED | bounds, projection).sort('_id', DESCENDING).limit(size + 1))
        sources.extend(self.items.find({'manual': True} | bounds).sort('_id', DESCENDING).limit(size + 1))
        sources.sort(key=lambda row: row['_id'], reverse=True)
        cursor = sources[size - 1]['_id'] if len(sources) > size else None
        groups = [(row, [row] if row.get('manual') else
                   [_from_answer(row, obs) for obs in row['result']['observations']]) for row in sources[:size]]
        ids = [item['_id'] for row, group in groups if not row.get('manual') for item in group]
        if ids:
            overrides = {row['_id']: row for row in self.items.find({'_id': {'$in': ids}})}
            groups = [(row, [overrides.get(item['_id'], item) for item in group]) for row, group in groups]
        return groups, cursor

    def list(self, before: str | None = None) -> dict:
        groups, cursor = self._page(before, 20)
        return {'items': [_public(item, row) for row, group in groups for item in group],
                'nextCursor': cursor}

    def evidence(self, before: str | None) -> dict:
        groups, cursor = self._page(before, 100)
        evidence = []
        for source, group in groups:
            active = [item for item in group if item['status'] == 'confirmed']
            if active:
                ref = {'itemId': source['_id'], 'questionId': None} if source.get('manual') else {
                    'questionId': source['_id']}
                evidence.append(ref | {'learnedAt': iso(max(item['updatedAt'] for item in active)),
                                       'observations': [{k: item[k] for k in ('key', 'context', 'value')}
                                                        for item in active]})
        return {'evidence': evidence, 'nextCursor': cursor}

    def create(self, payload: dict, key: str | None = None) -> dict:
        require('status' not in payload, '新建时由学习类型决定状态')
        fields = _fields(payload, {})
        now = utcnow()
        item = fields | {'_id': new_id('ask'), 'key': 'owner-' + fields['kind'], 'manual': True,
                         'revision': 1, 'learnedAt': now, 'updatedAt': now, 'versionIds': [],
                         'confirmedAt': now if fields['status'] == 'confirmed' else None}
        if check_idempotency_key(key):
            item.update(requestId=key, requestFields=fields)
        try:
            self.items.insert_one(item)
        except DuplicateKeyError:
            replay = self.items.find_one({'requestId': key}) if key else None
            if not replay:
                raise
            require(replay['requestFields'] == fields, '该幂等键已用于不同的学习记录', 409)
            item = replay
        return {'item': _public(item, {})}

    def _current(self, item_id: str, payload: dict) -> tuple[dict, dict]:
        require(type(payload.get('revision')) is int, '请提交学习记录的版本')
        item = self.items.find_one({'_id': item_id})
        question = {}
        question_id, sep, key = item_id.partition('.')
        if sep:
            question = self.questions.find_one({'_id': question_id} | ANSWERED)
            require(question is not None, '没有这条学习记录', 404)
            if not item:
                item = next((_from_answer(question, obs) for obs in question['result']['observations']
                             if obs['key'] == key), None)
        require(item is not None, '没有这条学习记录', 404)
        require(item['revision'] == payload['revision'], STALE, 409)
        return item, question

    def edit(self, item_id: str, payload: dict) -> dict:
        current, question = self._current(item_id, payload)
        fields = _fields(payload, current)
        if current['revision'] and all(current[k] == v for k, v in fields.items()):
            return {'item': _public(current, question)}
        now = utcnow()
        if fields['kind'] == 'term' and fields['term'] and fields['value'] == current['value'] and (
                current['term'] != fields['term'] or current['alias'] != fields['alias']):
            fields['value'] = f"{fields['term']} 指 {fields['alias']}"
        # Revoke any published matches atomically with a correction. Re-enabling needs a fresh preview.
        changes = fields | {'revision': current['revision'] + 1, 'versionIds': [], 'updatedAt': now,
                            'confirmedAt': now if fields['status'] == 'confirmed' else current['confirmedAt']}
        if current.get('manual'):
            changes['key'] = 'owner-' + fields['kind']
        if current['revision'] == 0:
            saved = current | changes
            try:
                self.items.insert_one(saved)
            except DuplicateKeyError:
                raise ApiError(409, STALE)
        else:
            saved = self.items.find_one_and_update(
                {'_id': item_id, 'revision': current['revision']}, {'$set': changes},
                return_document=ReturnDocument.AFTER)
            require(saved is not None, STALE, 409)
        return {'item': _public(saved, question)}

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
        item, _ = self._current(item_id, payload)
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
        item, question = self._current(item_id, payload)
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
        return {'applied': len(added), 'skipped': len(ids) - len(added), 'item': _public(prior, question)}
