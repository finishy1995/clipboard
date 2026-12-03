"""Search metadata and append-only notes derived from a specific record version."""
from __future__ import annotations

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..core import ApiError, check_idempotency_key, iso, new_id, require, utcnow

IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
NOTE_PAGE_SIZE = 100


def _text(value: object, field: str, limit: int, *, required: bool = False) -> str:
    require(isinstance(value, str) and len(value) <= limit, f'{field} 必须是最多 {limit} 字符的文本')
    value = value.strip()
    require(not required or value, f'{field} 不能为空')
    require(not any('\ud800' <= char <= '\udfff' for char in value), f'{field} 含有无效字符')
    return value


def _terms(value: object, field: str) -> list[str]:
    require(isinstance(value, list) and len(value) <= 50, f'{field} 必须是最多 50 项的列表')
    return list(dict.fromkeys(_text(item, field, 200, required=True) for item in value))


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

    def _current(self, doc_id: str) -> dict:
        current = self.documents.find_one({'rootId': doc_id, 'status': 'active'})
        if current is not None:
            return current
        require(self.documents.find_one({'_id': doc_id, 'rootId': doc_id}, {'_id': 1}) is None,
                '记录版本正在切换，请刷新后重试', 409)
        raise ApiError(404, '这条记录不存在')

    def _target(self, doc_id: str, version_id: object) -> dict:
        require(isinstance(version_id, str) and version_id, 'versionId 必须是版本 ID')
        current = self._current(doc_id)
        require(current['_id'] == version_id, '记录版本已变化，请刷新后重试', 409)
        return current

    def get(self, doc_id: str) -> dict:
        version_id = self._current(doc_id)['_id']
        row = self.analysis.find_one({'_id': version_id})
        return {'versionId': version_id, 'analysis': _public_analysis(row) if row else None}

    def put(self, doc_id: str, payload: dict) -> dict:
        current = self._target(doc_id, payload.get('versionId'))
        fields = {
            'tags': _terms(payload.get('tags', []), 'tags'),
            'aliases': _terms(payload.get('aliases', []), 'aliases'),
            'description': _text(payload.get('description', ''), 'description', 2000),
            'images': self._images(payload.get('images', []), current.get('fileIds', [])),
        }
        version_id = current['_id']
        previous = self.analysis.find_one({'_id': version_id})
        if previous and all(previous.get(key) == value for key, value in fields.items()):
            return _public_analysis(previous)
        row = self.analysis.find_one_and_update(
            {'_id': version_id}, {'$set': fields | {'updatedAt': utcnow()}},
            upsert=True, return_document=ReturnDocument.AFTER)
        return _public_analysis(row)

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
            images.append({'fileId': file_id, 'ocrText': _text(item.get('ocrText', ''), 'ocrText', 30000),
                           'description': _text(item.get('description', ''), '图片描述', 1000)})
        return images

    def append_note(self, doc_id: str, payload: dict, key: str | None) -> tuple[dict, bool]:
        version_id = self._target(doc_id, payload.get('versionId'))['_id']
        key = check_idempotency_key(key)
        require(key is not None, '缺少 Idempotency-Key')
        parent = payload.get('parentNoteId')
        if parent is not None:
            require(isinstance(parent, str) and parent, 'parentNoteId 必须是思考 ID')
            require(self.notes.find_one({'_id': parent, 'versionId': version_id}, {'_id': 1}),
                    '父思考不属于当前记录版本')
        fields = {'versionId': version_id, 'parentNoteId': parent,
                  'content': _text(payload.get('content'), 'content', 10000, required=True)}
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
