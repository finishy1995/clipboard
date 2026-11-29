"""Resumable chunked uploads. A completed upload is a committed file not yet attached to a document."""
from __future__ import annotations

import os
import threading
from datetime import timedelta
from pathlib import Path
from urllib.parse import unquote

from pymongo import ReturnDocument
from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, new_id, require, utcnow
from ..filestore import FileStore, FileTooLarge


def clean_filename(raw: object, default: str = '文件') -> str:
    name = Path(unquote(raw)).name if isinstance(raw, str) else ''
    name = ''.join(c for c in name if c >= ' ').strip()
    return (name or default)[:180]


def clean_mime_type(raw: object) -> str:
    if not isinstance(raw, str):
        return 'application/octet-stream'
    mime = raw.split(';', 1)[0].strip().lower()
    if not mime or len(mime) > 120 or any(c < ' ' for c in mime) or '/' not in mime:
        return 'application/octet-stream'
    return mime


def public_file(row: dict) -> dict:
    return {'id': row['_id'], 'name': row['originalName'], 'mimeType': row['mimeType'],
            'size': row['size'], 'sha256': row.get('sha256')}


class UploadService:
    def __init__(self, db: Database, store: FileStore, settings: Settings):
        self.files, self.sessions = db.files, db.upload_sessions
        self.store, self.settings = store, settings
        self.lock = threading.Lock()

    def new_file_record(self, file_id: str, name: str, mime: str, size: int, state: str, **extra) -> dict:
        row = dict(_id=file_id, docId=None, originalName=name, mimeType=mime, size=size,
                   sha256=None, version=1, role='attachment', storageTier='hot',
                   hotPath=str(self.store.final_path(file_id)), state=state,
                   createdAt=utcnow(), lastAccessedAt=None)
        row.update(extra)
        return row

    def create(self, payload: dict) -> dict:
        size = payload.get('size')
        require(type(size) is int and size >= 0, '文件大小无效')
        if size > self.settings.max_file_bytes:
            raise FileTooLarge(self.settings.max_file_bytes)
        self.expire()
        file_id, upload_id, now = new_id('file'), new_id('up'), utcnow()
        self.store.create_tmp(file_id)
        self.files.insert_one(self.new_file_record(
            file_id, clean_filename(payload.get('filename')), clean_mime_type(payload.get('mimeType')),
            size, 'uploading'))
        self.sessions.insert_one(dict(
            _id=upload_id, fileId=file_id, expectedSize=size, receivedBytes=0,
            tmpPath=str(self.store.tmp_path(file_id)), status='open', createdAt=now, updatedAt=now,
            expiresAt=now + timedelta(hours=self.settings.upload_session_ttl_hours)))
        return {'uploadId': upload_id, 'fileId': file_id, 'received': 0, 'total': size,
                'chunkSize': self.settings.chunk_bytes}

    def _session(self, upload_id: str) -> dict:
        row = self.sessions.find_one({'_id': upload_id})
        require(row is not None and row['status'] in ('open', 'completed'), '上传任务不存在或已过期', 404)
        return row

    def offset(self, upload_id: str) -> dict:
        row = self._session(upload_id)
        return {'received': row['receivedBytes'], 'total': row['expectedSize'], 'status': row['status']}

    def append(self, upload_id: str, offset: int, data: bytes) -> dict:
        require(data, '分片不能为空')
        require(len(data) <= self.settings.chunk_bytes,
                f'分片不能超过 {self.settings.chunk_bytes // (1024 * 1024)} MB', 413)
        with self.lock:
            row = self._session(upload_id)
            require(row['status'] == 'open', '上传已完成', 409)
            if offset != row['receivedBytes']:
                raise ApiError(409, '分片位置不一致', received=row['receivedBytes'])
            received = offset + len(data)
            require(received <= row['expectedSize'], '文件内容超过声明大小', 413)
            current = self.store.tmp_size(row['fileId'])
            require(current is not None and current >= offset, '临时文件状态不一致，请重新上传', 409)
            self.store.append(row['fileId'], offset, data)
            self.sessions.update_one({'_id': upload_id},
                                     {'$set': {'receivedBytes': received, 'updatedAt': utcnow()}})
        return {'received': received, 'total': row['expectedSize']}

    def complete(self, upload_id: str) -> dict:
        with self.lock:
            row = self._session(upload_id)
            file_id = row['fileId']
            if row['status'] == 'completed':
                return public_file(self.files.find_one({'_id': file_id}))
            require(row['receivedBytes'] == row['expectedSize'], '文件尚未上传完整', 409)
            tmp, final = self.store.tmp_path(file_id), self.store.final_path(file_id)
            # A retry after a crash between rename and the metadata update finds the final file.
            source = tmp if tmp.is_file() else final
            require(source.is_file() and source.stat().st_size == row['expectedSize'],
                    '临时文件状态不一致，请重新上传', 409)
            digest = self.store.sha256(source)
            if source == tmp:
                self.store.commit(file_id)
            updated = self.files.find_one_and_update(
                {'_id': file_id},
                {'$set': {'state': 'committed', 'sha256': digest, 'hotPath': str(final)}},
                return_document=ReturnDocument.AFTER)
            self.sessions.update_one({'_id': upload_id},
                                     {'$set': {'status': 'completed', 'updatedAt': utcnow()}})
            return public_file(updated)

    def cancel(self, upload_id: str) -> dict:
        with self.lock:
            row = self.sessions.find_one_and_update(
                {'_id': upload_id, 'status': 'open'},
                {'$set': {'status': 'aborted', 'updatedAt': utcnow()}})
            if row:
                self.files.delete_one({'_id': row['fileId'], 'state': 'uploading'})
                self.store.discard(row['fileId'])
        return {'cancelled': row is not None}

    def expire(self) -> int:
        """Drop expired open sessions and completed files never attached to a document."""
        now, removed = utcnow(), 0
        cutoff = now - timedelta(hours=self.settings.upload_session_ttl_hours)
        with self.lock:
            for row in self.sessions.find({'status': 'open', 'expiresAt': {'$lt': now}}):
                self.sessions.update_one({'_id': row['_id']}, {'$set': {'status': 'expired', 'updatedAt': now}})
                self.files.delete_one({'_id': row['fileId'], 'state': 'uploading'})
                self.store.discard(row['fileId'])
                removed += 1
            for row in self.files.find({'docId': None, 'state': 'committed', 'createdAt': {'$lt': cutoff}}):
                if self.files.delete_one({'_id': row['_id'], 'docId': None}).deleted_count:
                    self.store.discard(row['_id'])
                    removed += 1
            if self.store.tmp.is_dir():
                live = {f"{r['fileId']}.part" for r in self.sessions.find({'status': 'open'}, {'fileId': 1})}
                for path in self.store.tmp.iterdir():
                    if path.name not in live and path.stat().st_mtime < cutoff.timestamp():
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
        return removed
