"""The single write path. A record is successful only after files and MongoDB metadata are committed."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import BinaryIO

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..config import Settings
from ..core import ApiError, new_id, require, utcnow
from ..filestore import FileStore
from .uploads import UploadService, clean_filename, clean_mime_type

IDEMPOTENCY_KEY = re.compile(r'[A-Za-z0-9._:-]{8,128}')


def _doc_id_for(key: str | None) -> str:
    # Deterministic per key, so a retry after an ambiguous failure claims the same files.
    if key is None:
        return new_id('doc')
    return 'doc_k' + hashlib.sha256(key.encode()).hexdigest()[:26]


def parse_captured_at(raw: object) -> datetime | None:
    if raw is None:
        return None
    require(isinstance(raw, str), 'capturedAt 必须是 ISO 时间字符串')
    try:
        value = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        raise ApiError(400, 'capturedAt 必须是 ISO 时间字符串')
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class IngestService:
    def __init__(self, db: Database, store: FileStore, uploads: UploadService, settings: Settings):
        self.documents, self.files = db.documents, db.files
        self.store, self.uploads, self.settings = store, uploads, settings

    def check_key(self, key: str | None) -> str | None:
        if key is None or key == '':
            return None
        require(IDEMPOTENCY_KEY.fullmatch(key), 'Idempotency-Key 格式无效（8-128 位字母、数字或 ._:-）')
        return key

    def existing(self, key: str | None) -> dict | None:
        return self.documents.find_one({'source.clientRequestId': key}) if key else None

    def ingest(self, content: object, file_ids: object, *, captured_at: object = None,
               key: str | None = None, channel: str = 'api', kind: str = 'api') -> tuple[dict, bool]:
        """Returns (document, created)."""
        content = '' if content is None else content
        require(isinstance(content, str), '文字内容必须是文本')
        require(len(content.encode('utf-8')) <= self.settings.max_content_bytes,
                f'文字不能超过 {self.settings.max_content_bytes // 1024} KB', 413)
        file_ids = [] if file_ids is None else file_ids
        require(isinstance(file_ids, list) and all(isinstance(i, str) for i in file_ids), 'fileIds 必须是字符串列表')
        require(len(set(file_ids)) == len(file_ids), 'fileIds 不能重复')
        require(len(file_ids) <= self.settings.max_files_per_entry,
                f'每条记录最多 {self.settings.max_files_per_entry} 个文件', 413)
        require(content.strip() or file_ids, '文字和文件不能同时为空')
        captured = parse_captured_at(captured_at)
        key = self.check_key(key)

        if (found := self.existing(key)) is not None:
            require(found.get('content') == content and found.get('fileIds') == file_ids,
                    '该 Idempotency-Key 已用于不同的内容', 409)
            return found, False

        doc_id = _doc_id_for(key)
        rows = {r['_id']: r for r in self.files.find({'_id': {'$in': file_ids}})}
        for fid in file_ids:
            row = rows.get(fid)
            require(row is not None, '文件不存在或已过期，请重新上传', 409)
            require(row['state'] == 'committed', '文件尚未上传完成', 409)
            require(row['docId'] in (None, doc_id), '文件已属于其他记录', 409)
        # Claim files first: a claimed file is never expired, even if the document insert below fails.
        claimed = self.files.update_many({'_id': {'$in': file_ids}, 'docId': {'$in': [None, doc_id]},
                                          'state': 'committed'}, {'$set': {'docId': doc_id}})
        if claimed.matched_count != len(file_ids):
            self.files.update_many({'_id': {'$in': file_ids}, 'docId': doc_id}, {'$set': {'docId': None}})
            raise ApiError(409, '文件状态已变化，请重试')

        now = utcnow()
        doc = dict(
            _id=doc_id, title=None, contentType='text/plain', content=content, fileIds=file_ids,
            fileNames=[rows[f]['originalName'] for f in file_ids],
            capturedAt=captured or now, createdAt=now, updatedAt=now, lastAccessedAt=None,
            pinnedAt=None, status='active',
            source=dict(kind=kind, channel=channel, clientRequestId=key),
            userTags=[], derived=dict(summary=None, tags=[], entities=[], confidence=None,
                                      understandingStatus='disabled', lastUnderstoodAt=None, version=0))
        try:
            self.documents.insert_one(doc)
        except DuplicateKeyError:
            if (found := self.existing(key)) is not None:
                return found, False
            raise
        return doc, True

    def store_stream(self, stream: BinaryIO, filename: object, mime_type: object) -> str:
        """Writes one multipart file into the hot tier and commits its metadata, unattached."""
        file_id = new_id('file')
        size, digest = self.store.write_stream(file_id, stream, self.settings.max_file_bytes)
        final = self.store.commit(file_id)
        try:
            self.files.insert_one(self.uploads.new_file_record(
                file_id, clean_filename(filename), clean_mime_type(mime_type), size, 'committed',
                sha256=digest, hotPath=str(final)))
        except Exception:
            self.store.discard(file_id)
            raise
        return file_id
