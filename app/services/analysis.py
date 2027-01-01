"""Search metadata and append-only notes derived from a specific record version."""
from __future__ import annotations

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..core import ApiError, check_idempotency_key, iso, new_id, require, text_field, text_terms, utcnow
from . import events
from .google_calendar import calendar_event_time
from .target_time import parse_target_time, validate_postponement

IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
NOTE_PAGE_SIZE = 100


def _public_analysis(row: dict) -> dict:
    return {key: row[key] for key in ('tags', 'aliases', 'description', 'images')} | {
        'versionId': row['_id'], 'updatedAt': iso(row['updatedAt'])}


def _public_note(row: dict) -> dict:
    return {key: row[key] for key in ('versionId', 'parentNoteId', 'content')} | {
        'id': row['_id'], 'createdAt': iso(row['createdAt'])}


class AnalysisService:
    def __init__(self, db: Database):
        self.documents, self.files = db.documents, db.files
        self.analysis, self.notes = db.document_analysis, db.document_analysis_notes
        self.target_times = db.document_target_times

    def _current(self, doc_id: str) -> dict:
        current = self.documents.find_one({'rootId': doc_id, 'status': 'active'}, {'_id': 1, 'fileIds': 1})
        if current is not None:
            return current
        require(self.documents.find_one({'_id': doc_id, 'rootId': doc_id}, {'_id': 1}) is None,
                '记录版本正在切换，请刷新后重试', 409)
        raise ApiError(404, '这条记录不存在')

    def target(self, doc_id: str, version_id: object) -> dict:
        require(isinstance(version_id, str) and version_id, 'versionId 必须是版本 ID')
        current = self._current(doc_id)
        require(current['_id'] == version_id, '记录版本已变化，请刷新后重试', 409)
        return current

    def get(self, doc_id: str) -> dict:
        version_id = self._current(doc_id)['_id']
        row = self.analysis.find_one({'_id': version_id})
        return {'versionId': version_id, 'analysis': _public_analysis(row) if row else None}

    def get_target_time(self, doc_id: str) -> dict:
        version_id = self._current(doc_id)['_id']
        row = self.target_times.find_one({'_id': version_id})
        return {'versionId': version_id, 'targetTimeAnalyzed': row is not None,
                'targetTime': row['targetTime'] if row else None}

    def event_preview(self, before: str | None) -> dict:
        return events.event_preview(self.documents.database, before)

    def apply_events(self, payload: dict) -> dict:
        return events.apply_events(self.documents.database, payload)

    def put_target_time(self, doc_id: str, payload: dict) -> dict:
        version_id = self.target(doc_id, payload.get('versionId'))['_id']
        require('targetTime' in payload, '请提交目标时间或 null')
        target_time = parse_target_time(payload['targetTime'])
        only_if_pending = payload.get('onlyIfPending', False)
        require(type(only_if_pending) is bool, 'onlyIfPending 必须为布尔值')
        fields = {'targetTime': target_time}
        if only_if_pending:
            doc = self.documents.find_one({'_id': version_id, 'status': 'active'}, {'content': 1, 'source.kind': 1})
            require(doc is not None, '记录版本已变化，请刷新后重试', 409)
            evidence = self.analysis.find_one({'_id': version_id}, events.EVIDENCE_FIELDS) or {}
            fields = events.derived_event(doc, target_time, evidence, automatic=True) or fields
            update = {'$setOnInsert': fields | {'automatic': True}}
        else:
            # An explicit correction invalidates the previous version-specific projection.
            update = {'$set': fields, '$unset': {'event': '', 'planTime': '', 'automatic': ''}}
        try:
            row = self.target_times.find_one_and_update({'_id': version_id}, update,
                                                        upsert=True, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:
            if not only_if_pending:
                raise
            row = self.target_times.find_one({'_id': version_id})
        return {'versionId': version_id, 'targetTimeAnalyzed': True, 'targetTime': row['targetTime']}

    def postpone_target_time(self, doc_id: str, payload: dict, timezone: str) -> dict:
        version_id = self.target(doc_id, payload.get('versionId'))['_id']
        base = parse_target_time(payload.get('baseTargetTime'))
        target = parse_target_time(payload.get('targetTime'))
        require(base and target, '请提交原目标时间和延期时间')
        validate_postponement(base, target, timezone)
        changes = {'targetTime': target, 'postponed': True}
        calendar = self.documents.find_one(
            {'_id': version_id, 'status': 'active', 'source.kind': 'google_calendar'},
            {'content': 1, 'source.kind': 1})
        if calendar:
            previous = self.target_times.find_one({'_id': version_id}, {'eventTime': 1}) or {}
            changes['eventTime'] = previous.get('eventTime') or calendar_event_time(calendar) or base
        # A second tab may have rescheduled the same version since the week was loaded.
        result = self.target_times.update_one(
            {'_id': version_id, 'targetTime.precision': base['precision'], 'targetTime.value': base['value']},
            {'$set': changes, '$unset': {'event': '', 'planTime': ''}})
        require(result.matched_count, '目标时间已变化，请刷新后重试', 409)
        return {'versionId': version_id, 'targetTimeAnalyzed': True, 'targetTime': target}

    def index_once(self, doc_id: str, version: str, fields: dict, images: list[dict]) -> None:
        """The local worker has already decoded the attached rasters. Never replace owner feedback."""
        current = self.target(doc_id, version)
        require(all(img['fileId'] in current['fileIds'] for img in images), '图片没有关联到当前记录')
        self.analysis.update_one({'_id': version}, {'$setOnInsert': fields | {
            'images': images, 'automatic': True, 'updatedAt': utcnow()}}, upsert=True)

    def put(self, doc_id: str, payload: dict) -> dict:
        current = self.target(doc_id, payload.get('versionId'))
        fields = {
            'tags': text_terms(payload.get('tags', []), 'tags'),
            'aliases': text_terms(payload.get('aliases', []), 'aliases'),
            'description': text_field(payload.get('description', ''), 'description', 2000),
            'images': self._images(payload.get('images', []), current.get('fileIds', [])),
        }
        version_id = current['_id']
        previous = self.analysis.find_one({'_id': version_id})
        if previous and all(previous.get(key) == value for key, value in fields.items()):
            return _public_analysis(previous)
        row = self.analysis.find_one_and_update(
            {'_id': version_id}, {'$set': fields | {'updatedAt': utcnow()},
                                  '$unset': {'automatic': '', 'title': '', 'summary': ''}},
            upsert=True, return_document=ReturnDocument.AFTER)
        return _public_analysis(row)

    def apply_feedback(self, doc_id: str, version_id: str, question_id: str, fields: dict) -> bool:
        if self._current(doc_id)['_id'] != version_id:
            return False
        try:
            self.analysis.update_one({'_id': version_id, 'feedbackIds': {'$ne': question_id}}, {
                '$set': fields | {'updatedAt': utcnow()}, '$setOnInsert': {'images': []},
                '$unset': {'automatic': '', 'title': '', 'summary': ''},
                '$addToSet': {'feedbackIds': question_id},
            }, upsert=True)
        except DuplicateKeyError:
            if self.analysis.find_one({'_id': version_id, 'feedbackIds': question_id}, {'_id': 1}) is None:
                raise
        return True

    def _images(self, value: object, attached_ids: list[str]) -> list[dict]:
        require(isinstance(value, list) and len(value) <= len(attached_ids), 'images 必须是已挂载的图片列表')
        if not value:
            return []
        available = {row['_id'] for row in self.files.find({
            '_id': {'$in': attached_ids}, 'state': 'committed', 'mimeType': {'$in': sorted(IMAGE_TYPES)},
        }, {'_id': 1})}
        images = []
        for item in value:
            require(isinstance(item, dict), 'images 每项必须是对象')
            file_id = item.get('fileId')
            require(isinstance(file_id, str) and file_id in available,
                    'fileId 必须是当前记录中未重复的 JPEG、PNG 或 WebP 图片')
            available.remove(file_id)
            images.append({'fileId': file_id, 'ocrText': text_field(item.get('ocrText', ''), 'ocrText', 30000),
                           'description': text_field(item.get('description', ''), '图片描述', 1000)})
        return images

    def append_note(self, doc_id: str, payload: dict, key: str | None) -> tuple[dict, bool]:
        version_id = self.target(doc_id, payload.get('versionId'))['_id']
        key = check_idempotency_key(key)
        require(key is not None, '缺少 Idempotency-Key')
        parent = payload.get('parentNoteId')
        if parent is not None:
            require(isinstance(parent, str) and parent, 'parentNoteId 必须是思考 ID')
            require(self.notes.find_one({'_id': parent, 'versionId': version_id}, {'_id': 1}),
                    '父思考不属于当前记录版本')
        fields = {'versionId': version_id, 'parentNoteId': parent,
                  'content': text_field(payload.get('content'), 'content', 10000, required=True)}
        note = fields | {'_id': new_id('note'), 'createdAt': utcnow(), 'idempotencyKey': key}
        try:
            self.notes.insert_one(note)
        except DuplicateKeyError:
            existing = self.notes.find_one({'idempotencyKey': key})
            if existing is None:
                raise
            require(all(existing.get(field) == value for field, value in fields.items()),
                    '该 Idempotency-Key 已用于不同的内容', 409)
            return _public_note(existing), False
        return _public_note(note), True

    def list_notes(self, doc_id: str, before: str | None) -> dict:
        version_id = self._current(doc_id)['_id']
        filters = {'versionId': version_id}
        if before:
            filters['_id'] = {'$lt': before}
        rows = list(self.notes.find(filters).sort('_id', DESCENDING).limit(NOTE_PAGE_SIZE + 1))
        page = rows[:NOTE_PAGE_SIZE]
        return {'versionId': version_id, 'notes': [_public_note(row) for row in page],
                'nextCursor': page[-1]['_id'] if len(rows) > NOTE_PAGE_SIZE else None}
