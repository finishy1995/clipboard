"""Resumable chunked uploads. A completed upload is a committed file not yet attached to a document."""
from __future__ import annotations

import os
import threading
from datetime import timedelta
from pathlib import Path
from time import monotonic
from urllib.parse import unquote

from pymongo import ReturnDocument
from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, new_id, require, utcnow
from ..filestore import FileStore, FileTooLarge
from ..oss import SIGNATURE_TTL, OssStore

EXPIRY_SCAN_INTERVAL = 60
IMAGE_EXTENSIONS = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.gif': 'image/gif',
    '.webp': 'image/webp', '.avif': 'image/avif', '.heic': 'image/heic', '.heif': 'image/heif',
    '.bmp': 'image/bmp', '.tif': 'image/tiff', '.tiff': 'image/tiff', '.svg': 'image/svg+xml',
    '.ico': 'image/x-icon',
}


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


def attachment_mime_type(filename: str, raw: object) -> str:
    mime = clean_mime_type(raw)
    if mime == 'application/octet-stream':
        return IMAGE_EXTENSIONS.get(Path(filename).suffix.lower(), mime)
    return mime


def public_file(row: dict) -> dict:
    result = {'id': row['_id'], 'name': row['originalName'], 'mimeType': row['mimeType'],
              'size': row['size'], 'sha256': row.get('sha256')}
    if row.get('storageTier') == 'oss':
        result['storageTier'] = 'oss'
    return result


class UploadService:
    def __init__(self, db: Database, store: FileStore, settings: Settings, oss: OssStore | None = None):
        self.files, self.sessions = db.files, db.upload_sessions
        self.store, self.settings = store, settings
        self.oss = oss
        self.lock = threading.Lock()
        self._next_expiry_scan = 0.0

    def new_file_record(self, file_id: str, name: str, mime: str, size: int, state: str, **extra) -> dict:
        row = dict(_id=file_id, docId=None, originalName=name, mimeType=mime, size=size,
                   sha256=None, version=1, role='attachment', state=state, createdAt=utcnow(),
                   lastAccessedAt=None)
        if extra.get('storageTier') != 'oss':
            row.update(storageTier='hot', hotPath=str(self.store.final_path(file_id)))
        row.update(extra)
        return row

    def uses_oss(self, mime: str) -> bool:
        return self.settings.oss_upload_mode != 'legacy' and not mime.startswith('image/')

    def check_multipart(self, filename: object, mime: object) -> None:
        require(not self.uses_oss(attachment_mime_type(clean_filename(filename), mime)),
                '非图片请先通过 /api/uploads 直传 OSS，再用 fileIds 保存', 415)

    def _oss_store(self) -> OssStore:
        require(self.oss is not None, 'OSS 文件存储暂时不可用', 503)
        return self.oss

    def _sign(self, session: dict, row: dict) -> dict:
        require(self.settings.oss_upload_mode == 'enabled', 'OSS 直传暂时暂停，请稍后重试', 503)
        expires = min(SIGNATURE_TTL, session['expiresAt'] - utcnow())
        require(expires >= timedelta(seconds=1), '上传任务不存在或已过期', 404)
        upload = self._oss_store().sign_upload(row['objectKey'], session['expectedSize'], expires)
        return {'uploadId': session['_id'], 'fileId': row['_id'], 'storageTier': 'oss',
                'received': 0, 'total': session['expectedSize'], 'upload': upload}

    def create(self, payload: dict) -> dict:
        size = payload.get('size')
        require(type(size) is int and size >= 0, '文件大小无效')
        if size > self.settings.max_file_bytes:
            raise FileTooLarge(self.settings.max_file_bytes)
        if monotonic() >= self._next_expiry_scan:
            self.expire(if_due=True)
        file_id, upload_id, now = new_id('file'), new_id('up'), utcnow()
        name = clean_filename(payload.get('filename'))
        mime = attachment_mime_type(name, payload.get('mimeType'))
        session = dict(_id=upload_id, fileId=file_id, expectedSize=size, receivedBytes=0,
                       status='open', createdAt=now, updatedAt=now,
                       expiresAt=now + timedelta(hours=self.settings.upload_session_ttl_hours))
        if self.uses_oss(mime):
            session['storageTier'] = 'oss'
            row = self.new_file_record(file_id, name, mime, size, 'uploading',
                                       storageTier='oss', objectKey=f'attachments/{file_id}')
            signed = self._sign(session, row)
            with self.lock:
                self.sessions.insert_one(session)
                self.files.insert_one(row)
            return signed
        self.store.create_tmp(file_id)
        self.files.insert_one(self.new_file_record(file_id, name, mime, size, 'uploading'))
        self.sessions.insert_one(session | {'tmpPath': str(self.store.tmp_path(file_id))})
        return {'uploadId': upload_id, 'fileId': file_id, 'received': 0, 'total': size,
                'chunkSize': self.settings.chunk_bytes}

    def _session(self, upload_id: str) -> dict:
        row = self.sessions.find_one({'_id': upload_id})
        require(row is not None and row['status'] in ('open', 'completed'), '上传任务不存在或已过期', 404)
        if row['status'] == 'open':
            require(row['expiresAt'] > utcnow(), '上传任务不存在或已过期', 404)
            if row.get('storageTier') != 'oss' and self.settings.oss_upload_mode != 'legacy':
                file = self.files.find_one({'_id': row['fileId']})
                if file is not None and file['state'] == 'uploading' and self.uses_oss(file['mimeType']):
                    raise ApiError(409, '此附件需重新创建 OSS 上传会话', code='upload_route_changed')
        return row

    def offset(self, upload_id: str) -> dict:
        row = self._session(upload_id)
        return {'received': row['receivedBytes'], 'total': row['expectedSize'], 'status': row['status'],
                **({'storageTier': 'oss'} if row.get('storageTier') == 'oss' else {})}

    def renew(self, upload_id: str) -> dict:
        with self.lock:
            session = self._session(upload_id)
            require(session.get('storageTier') == 'oss' and session['status'] == 'open',
                    '只有进行中的 OSS 上传可以续签', 409)
            row = self.files.find_one({'_id': session['fileId']})
            require(row is not None, '上传任务不存在或已过期', 404)
            require(row['state'] == 'uploading', '文件已经上传，请确认完成', 409)
            return self._sign(session, row)

    def append(self, upload_id: str, offset: int, data: bytes) -> dict:
        require(data, '分片不能为空')
        require(len(data) <= self.settings.chunk_bytes,
                f'分片不能超过 {self.settings.chunk_bytes // (1024 * 1024)} MB', 413)
        with self.lock:
            row = self._session(upload_id)
            require(row['status'] == 'open', '上传已完成', 409)
            require(row.get('storageTier') != 'oss', '此附件必须直接上传到 OSS', 415)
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
            file = self.files.find_one({'_id': file_id})
            require(file is not None, '上传任务不存在或已过期', 404)
            if row['status'] == 'completed':
                return public_file(file)
            if row.get('storageTier') == 'oss':
                return self._complete_oss(row, file)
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

    def _complete_oss(self, session: dict, file: dict) -> dict:
        if file['state'] == 'uploading':
            info = self._oss_store().head(file['objectKey'])
            if info is None:
                raise ApiError(409, 'OSS 尚未收到文件', code='oss_object_missing')
            require(info.size == session['expectedSize'], 'OSS 文件大小与声明不符', 409)
            file = self.files.find_one_and_update(
                {'_id': file['_id'], 'state': 'uploading'},
                {'$set': {'state': 'committed', 'objectETag': info.etag}},
                return_document=ReturnDocument.AFTER)
        self.sessions.update_one({'_id': session['_id']}, {'$set': {
            'status': 'completed', 'receivedBytes': session['expectedSize'], 'updatedAt': utcnow()}})
        return public_file(file)

    def download_url(self, file: dict) -> str:
        return self._oss_store().sign_download(file['objectKey'], file['originalName'])

    def cancel(self, upload_id: str) -> dict:
        with self.lock:
            row = self.sessions.find_one_and_update(
                {'_id': upload_id, 'status': 'open'},
                {'$set': {'status': 'aborted', 'updatedAt': utcnow()}})
            if row:
                deleted = self.files.delete_one({'_id': row['fileId'], 'state': 'uploading'})
                if deleted.deleted_count and row.get('storageTier') != 'oss':
                    self.store.discard(row['fileId'])
        return {'cancelled': row is not None}

    def expire(self, *, if_due: bool = False) -> int:
        """Drop expired open sessions and completed files never attached to a document."""
        with self.lock:
            # Several files may start together. Session expiry itself is checked on every access.
            if if_due and monotonic() < self._next_expiry_scan:
                return 0
            now, removed = utcnow(), 0
            cutoff = now - timedelta(hours=self.settings.upload_session_ttl_hours)
            for row in self.sessions.find({'status': 'open', 'expiresAt': {'$lt': now}}):
                self.sessions.update_one({'_id': row['_id']}, {'$set': {'status': 'expired', 'updatedAt': now}})
                deleted = self.files.delete_one({'_id': row['fileId'], 'state': 'uploading'})
                if deleted.deleted_count and row.get('storageTier') != 'oss':
                    self.store.discard(row['fileId'])
                removed += 1
            for row in self.files.find({'docId': None, 'state': 'committed', 'createdAt': {'$lt': cutoff}}):
                if self.files.delete_one({'_id': row['_id'], 'docId': None}).deleted_count:
                    if row.get('storageTier') != 'oss':
                        self.store.discard(row['_id'])
                    removed += 1
            if self.store.tmp.is_dir():
                live = {f"{r['fileId']}.part" for r in self.sessions.find(
                    {'status': 'open', 'storageTier': {'$ne': 'oss'}}, {'fileId': 1})}
                for path in self.store.tmp.iterdir():
                    if path.name not in live and path.stat().st_mtime < cutoff.timestamp():
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
            self._next_expiry_scan = monotonic() + EXPIRY_SCAN_INTERVAL
        return removed
