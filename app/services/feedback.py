"""Owner answers and private, evidence-based learning for the assistant."""
from __future__ import annotations

import re

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

from ..core import iso, new_id, require, text_field, text_terms, utcnow
from .analysis import AnalysisService
from .evidence import identity, source_map
from .learning import LearningService

PAGE_SIZE = 20


def _suggest_options(question: str) -> list[str]:
    """Only recover choices stated in the question or implied by a familiar closed question."""
    text = question.rstrip('？?。 \n')
    if '还是' in text:
        match = re.search(r'(?:指的是|是|指|更喜欢|选择|[：:])\s*([^，,。？?；：:]{1,60})[，,]?还是'
                          r'\s*([^，,。？?；：:]{1,40})$', text)
        if match:
            parts = [*match[1].split('、'), match[2]]
            choices = list(dict.fromkeys(s.strip(' 「」“”"') for s in parts))
            if 2 <= len(choices) <= 4 and all(s and '还是' not in s for s in choices):
                return choices
        return []
    if re.search(r'(进展如何|进度怎么样|到哪一步了|处于什么阶段)$', text):
        return ['还没开始', '进行中', '暂缓', '已完成']
    if re.search(r'什么|哪|多少|怎么|如何|谁|为何|几[点号天次月年]|告诉我|[？?]', text):
        return []
    if text.endswith('吗') or re.search(r'是否|能否|要不要|有没有|是不是|需不需要|会不会|对不对', text):
        if text.startswith(('需要', '是否需要', '需不需要')):
            return ['需要', '不需要']
        return ['是', '否']
    return []


def _options(row: dict) -> list[str]:
    # Older pending questions can offer the same choices without a migration or a model call.
    if row['options'] or row['status'] != 'pending':
        return row['options']
    return _suggest_options(row['question'])


def _public(row: dict) -> dict:
    result = {key: row[key] for key in ('documentId', 'versionId', 'question', 'status')} | {
        'id': row['_id'], 'createdAt': iso(row['createdAt']), 'options': _options(row)}
    if 'context' in row:
        result['context'] = row['context']
    if 'sourceIds' in row:
        result['sourceIds'] = row['sourceIds']
    return result


class FeedbackService:
    def __init__(self, db: Database, analysis: AnalysisService):
        self.db = db
        self.questions = db.assistant_questions
        self.analysis = analysis
        self.learning = LearningService(db)

    def _page(self, filters: dict, before: str | None, *, size: int = PAGE_SIZE) -> tuple[list, str | None]:
        if before:
            filters['_id'] = {'$lt': before}
        rows = list(self.questions.find(filters).sort('_id', DESCENDING).limit(size + 1))
        page = rows[:size]
        return page, page[-1]['_id'] if len(rows) > size else None

    def create(self, payload: dict) -> dict:
        version = payload.get('versionId')
        doc_id = payload.get('documentId')
        if version is not None or doc_id is not None:
            doc_id = text_field(doc_id, '记录 ID', 200, required=True)
            version = text_field(version, '版本 ID', 200, required=True)
            self.analysis.target(doc_id, version)
            ids = [version]
        else:
            ids = text_terms(payload.get('sourceIds', []), '问题来源')
            require(len(ids) <= 12, '每道题最多关联 12 个来源')
            if ids:
                sources = source_map(self.db, ids)
                require(len(sources) == len(ids), '问题来源已发生变化', 409)
                version, doc_id = ids[0], sources[ids[0]]['documentId']
        question = text_field(payload.get('question'), '问题', 1000, required=True)
        options = text_terms(payload.get('options', []), '选项') or _suggest_options(question)
        context = text_field(payload.get('context', ''), '问题背景', 1000)
        # A retry must not re-open a skipped, answered or automatically resolved question.
        key = identity(sorted(ids), re.sub(r'[\s?？。]+', '', question.casefold()))
        if version and len(ids) == 1:
            old = self.questions.find_one({'versionId': version, 'question': question,
                                           'identity': {'$exists': False}})
            if old:
                return _public(old)
        row = self.questions.find_one_and_update({'identity': key}, {'$setOnInsert': {
            '_id': new_id('ask'), 'documentId': doc_id, 'versionId': version, 'sourceIds': ids,
            'status': 'pending', 'question': question, 'options': options,
            'context': context, 'createdAt': utcnow()}}, upsert=True, return_document=ReturnDocument.AFTER)
        return _public(row)

    def pending(self, before: str | None) -> dict:
        rows, cursor = self._page({'status': 'pending'}, before)
        sources = source_map(self.db, [vid for row in rows if len(row.get('sourceIds', [])) > 1
                                      for vid in row['sourceIds']])
        items = []
        for row in rows:
            item = _public(row)
            if len(row.get('sourceIds', [])) > 1:
                item['sources'] = [sources[vid] for vid in row['sourceIds'] if vid in sources]
            items.append(item)
        return {'questions': items, 'nextCursor': cursor}

    def respond(self, question_id: str, payload: dict) -> dict:
        action = payload.get('action')
        require(action in ('answer', 'skip'), '请选择回答或跳过')
        row = self.questions.find_one({'_id': question_id})
        require(row is not None, '找不到这个问题', 404)
        if action == 'answer':
            text = text_field(payload.get('text', ''), '回答', 10000)
            option = payload.get('option')
            options = _options(row)
            require(option is None or option in options, '选项无效')
            require(text or option is not None, '请输入回答或选择一个选项')
            fields = {'status': 'answered', 'answer': {'text': text, 'option': option}}
            if option is not None and not row['options']:
                fields['options'] = options
        else:
            fields = {'status': 'skipped'}
        saved = self.questions.find_one_and_update({'_id': question_id, 'status': 'pending'},
                                                   {'$set': fields | {'respondedAt': utcnow()}},
                                                   return_document=ReturnDocument.AFTER)
        if saved is None:
            saved = self.questions.find_one({'_id': question_id})
            require(all(saved.get(key) == value for key, value in fields.items()), '这个问题已处理', 409)
        return _public(saved)

    def answers(self, before: str | None) -> dict:
        rows, cursor = self._page({'status': 'answered', 'processedAt': {'$exists': False}}, before)
        return {'answers': [_public(row) | {'answer': row['answer'],
                                            'staged': 'result' in row} for row in rows],
                'nextCursor': cursor}

    def profile(self, before: str | None) -> dict:
        return self.learning.evidence(before)

    def process(self, question_id: str, payload: dict, *, validated: bool = False) -> dict:
        row = self.questions.find_one({'_id': question_id})
        require(row is not None, '找不到这个问题', 404)
        require(row['status'] == 'answered', '需要先回答这个问题', 409)
        if 'result' not in row:
            result = self._result(payload)
            if validated:
                result['observations'] = payload['observations']
            self.questions.update_one({'_id': question_id, 'result': {'$exists': False}},
                                      {'$set': {'result': result}})
            row = self.questions.find_one({'_id': question_id})
        if 'processedAt' not in row:
            fields = row['result']['analysis']
            single = bool(row.get('documentId')) and len(row.get('sourceIds', [])) <= 1
            applied = fields is not None and single and self.analysis.apply_feedback(
                row['documentId'], row['versionId'], question_id, fields)
            row = self.questions.find_one_and_update(
                {'_id': question_id, 'processedAt': {'$exists': False}},
                {'$set': {'processedAt': utcnow(), 'analysisApplied': applied}},
                return_document=ReturnDocument.AFTER) or self.questions.find_one({'_id': question_id})
        self.learning.from_answer(row)
        return {'id': question_id, 'processedAt': iso(row['processedAt']),
                'analysisApplied': row['analysisApplied']}

    @staticmethod
    def _result(payload: dict) -> dict:
        fields = payload.get('analysis')
        observations = payload.get('observations')
        require('analysis' in payload and (fields is None or isinstance(fields, dict)),
                '整理更新必须是对象或 null')
        if fields is not None:
            fields = {
                'tags': text_terms(fields.get('tags'), '标签'),
                'aliases': text_terms(fields.get('aliases'), '别名'),
                'description': text_field(fields.get('description'), '描述', 2000),
            }
            require(any(fields.values()), '整理更新不能为空')
        require(isinstance(observations, list) and len(observations) <= 12, '笔记最多 12 项')
        normalized, keys = [], set()
        for item in observations:
            require(isinstance(item, dict), '笔记必须是对象')
            key = text_field(item.get('key'), '笔记主题', 80, required=True)
            require(re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', key) and key not in keys,
                    '笔记主题必须是不重复的小写英文标识')
            keys.add(key)
            normalized.append({
                'key': key,
                'value': text_field(item.get('value'), '确认内容', 400, required=True),
                'context': text_field(item.get('context'), '适用范围', 400, required=True),
            })
        return {'analysis': fields, 'observations': normalized}
