"""Owner answers and private, evidence-based learning for the assistant."""
from __future__ import annotations

import re

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

from ..core import iso, new_id, require, text_field, text_terms, utcnow
from .analysis import AnalysisService

PAGE_SIZE = 20
PROFILE_PAGE_SIZE = 100


def _public(row: dict) -> dict:
    return {key: row[key] for key in ('documentId', 'versionId', 'question', 'options', 'status')} | {
        'id': row['_id'], 'createdAt': iso(row['createdAt'])}


class FeedbackService:
    def __init__(self, db: Database, analysis: AnalysisService):
        self.questions = db.assistant_questions
        self.analysis = analysis

    def _page(self, filters: dict, before: str | None, *, size: int = PAGE_SIZE) -> tuple[list, str | None]:
        if before:
            filters['_id'] = {'$lt': before}
        rows = list(self.questions.find(filters).sort('_id', DESCENDING).limit(size + 1))
        page = rows[:size]
        return page, page[-1]['_id'] if len(rows) > size else None

    def create(self, payload: dict) -> dict:
        doc_id = text_field(payload.get('documentId'), '记录 ID', 200, required=True)
        version = text_field(payload.get('versionId'), '版本 ID', 200, required=True)
        question = text_field(payload.get('question'), '问题', 1000, required=True)
        options = text_terms(payload.get('options', []), '选项')
        self.analysis.target(doc_id, version)
        row = self.questions.find_one_and_update({'versionId': version}, {'$setOnInsert': {
            '_id': new_id('ask'), 'documentId': doc_id, 'status': 'pending', 'question': question,
            'options': options, 'createdAt': utcnow()}}, upsert=True, return_document=ReturnDocument.AFTER)
        return _public(row)

    def pending(self, before: str | None) -> dict:
        rows, cursor = self._page({'status': 'pending'}, before)
        return {'questions': [_public(row) for row in rows], 'nextCursor': cursor}

    def respond(self, question_id: str, payload: dict) -> dict:
        action = payload.get('action')
        require(action in ('answer', 'skip'), '请选择回答或跳过')
        row = self.questions.find_one({'_id': question_id})
        require(row is not None, '找不到这个问题', 404)
        if action == 'answer':
            text = text_field(payload.get('text', ''), '回答', 10000)
            option = payload.get('option')
            require(option is None or option in row['options'], '选项无效')
            require(text or option is not None, '请输入回答或选择一个选项')
            fields = {'status': 'answered', 'answer': {'text': text, 'option': option}}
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
        rows, cursor = self._page({'processedAt': {'$exists': True},
                                   'result.observations.0': {'$exists': True}}, before,
                                  size=PROFILE_PAGE_SIZE)
        return {'evidence': [{'questionId': row['_id'], 'learnedAt': iso(row['processedAt']),
                              'observations': row['result']['observations']} for row in rows],
                'nextCursor': cursor}

    def process(self, question_id: str, payload: dict) -> dict:
        row = self.questions.find_one({'_id': question_id})
        require(row is not None, '找不到这个问题', 404)
        require(row['status'] == 'answered', '需要先回答这个问题', 409)
        if 'result' not in row:
            result = self._result(payload)
            self.questions.update_one({'_id': question_id, 'result': {'$exists': False}},
                                      {'$set': {'result': result}})
            row = self.questions.find_one({'_id': question_id})
        if 'processedAt' not in row:
            fields = row['result']['analysis']
            applied = fields is not None and self.analysis.apply_feedback(
                row['documentId'], row['versionId'], question_id, fields)
            row = self.questions.find_one_and_update(
                {'_id': question_id, 'processedAt': {'$exists': False}},
                {'$set': {'processedAt': utcnow(), 'analysisApplied': applied}},
                return_document=ReturnDocument.AFTER) or self.questions.find_one({'_id': question_id})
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
