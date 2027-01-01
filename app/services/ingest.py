"""The single write path. A record is successful only after files and MongoDB metadata are committed.

Versions are append-only: an edit inserts a new version and only flips the old one's `status`.
"""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timezone
from itertools import batched
from typing import BinaryIO

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..config import Settings
from ..core import ApiError, check_idempotency_key, new_id, require, utcnow
from ..filestore import FileStore
from .google_calendar import document_content
from .project_profiles import membership, version_projects
from .uploads import UploadService, attachment_mime_type, clean_filename

MultipartFile = tuple[BinaryIO, str | None, str | None]


def _doc_id_for(key: str | None) -> str:
    # Deterministic per key, so a retry after an ambiguous failure claims the same files.
    if key is None:
        return new_id('doc')
    return 'doc_k' + hashlib.sha256(key.encode()).hexdigest()[:26]


def fresh_derived() -> dict:
    return dict(summary=None, tags=[], entities=[], confidence=None,
                understandingStatus='disabled', lastUnderstoodAt=None, version=0)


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
    def __init__(self, db: Database, store: FileStore, uploads: UploadService, settings: Settings,
                 notify_recommendations: Callable[[str], None] | None = None):
        self.documents, self.files = db.documents, db.files
        self.store, self.uploads, self.settings = store, uploads, settings
        self.notify_recommendations = notify_recommendations
        # Bound lock memory and serialize retries before allocating or claiming attachments.
        self._create_locks = [threading.Lock() for _ in range(64)]

    def _request_recommendations(self, doc: dict) -> None:
        # Persist intent in the same insert as the version. Never change it as the job progresses.
        source = doc['source']
        if not self.settings.providers or source['kind'] != 'manual' or source['channel'] != 'web':
            return
        # A later web edit must not opt a calendar or imported record into model processing.
        if doc['version'] > 1 and not self.documents.find_one(
                {'_id': doc['rootId'], 'source.kind': 'manual', 'source.channel': 'web'}, {'_id': 1}):
            return
        doc['manualProcessing'] = 'recommend'

    def _notify(self, doc: dict) -> None:
        if doc.get('manualProcessing') and self.notify_recommendations:
            self.notify_recommendations(doc['_id'])

    def existing(self, key: str | None) -> dict | None:
        return self.documents.find_one({'source.clientRequestId': key}) if key else None

    def ingest(self, content: object, file_ids: object, *, parts: list[MultipartFile] | None = None,
               captured_at: object = None,
               key: str | None = None, channel: str = 'api', kind: str = 'api') -> tuple[dict, bool]:
        """Returns (document, created)."""
        content = self._check_content(content)
        file_ids = [] if file_ids is None else file_ids
        require(isinstance(file_ids, list) and all(isinstance(i, str) for i in file_ids), 'fileIds 必须是字符串列表')
        require(len(set(file_ids)) == len(file_ids), 'fileIds 不能重复')
        require(not (file_ids and parts), '不能同时提交文件和 fileIds')
        require(len(parts or file_ids) <= self.settings.max_files_per_entry,
                f'每条记录最多 {self.settings.max_files_per_entry} 个文件', 413)
        require(content.strip() or file_ids or parts, '文字和文件不能同时为空')
        captured = parse_captured_at(captured_at)
        key = check_idempotency_key(key)
        for _, name, mime in parts or []:
            self.uploads.check_multipart(name, mime)
        lock = self._create_locks[hash(key) % len(self._create_locks)] if key else nullcontext()
        with lock:
            # Text has no side effects before insert. Rely on the unique indexes
            # and read the original only if MongoDB reports a duplicate.
            found = self.existing(key) if file_ids or parts else None
            if parts:
                file_ids = self._multipart_ids(parts, key, found)
            if found:
                return self._replay_ingest(found, content, file_ids), False
            return self._create(content, file_ids, captured, key, channel, kind)

    def _multipart_ids(self, parts: list[MultipartFile], key: str | None, found: dict | None) -> list[str]:
        # An ambiguous insert failure may have left claimed files but no document.
        claimed = []
        if key:
            doc_id = found['_id'] if found else _doc_id_for(key)
            claimed = list(self.files.find({'docId': doc_id, 'state': 'committed'},
                                           {'originalName': 1, 'mimeType': 1, 'sha256': 1}))
        if not found and not claimed:
            return [self.store_stream(*part) for part in parts]

        conflict = '该 Idempotency-Key 已用于不同的内容'
        require(len(parts) == len(claimed), conflict, 409)
        if found:
            # Preserve order even if two attachments are byte-for-byte identical.
            order = {fid: index for index, fid in enumerate(found.get('fileIds', []))}
            claimed.sort(key=lambda row: order.get(row['_id'], len(order)))
        ids = []
        for stream, filename, raw_type in parts:
            name = clean_filename(filename)
            mime = attachment_mime_type(name, raw_type)
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            row = next((r for r in claimed if r['originalName'] == name and r['mimeType'] == mime
                        and r.get('sha256') == digest), None)
            require(row is not None, conflict, 409)
            claimed.remove(row)
            ids.append(row['_id'])
        return ids

    def _create(self, content: str, file_ids: list[str], captured: datetime | None, key: str | None,
                channel: str, kind: str) -> tuple[dict, bool]:
        doc_id = _doc_id_for(key)
        names = self._claim_files(doc_id, file_ids) if file_ids else []
        now = utcnow()
        doc = dict(
            _id=doc_id, title=None, contentType='text/plain', content=content, fileIds=file_ids,
            fileNames=names,
            capturedAt=captured or now, createdAt=now, updatedAt=now, lastAccessedAt=None,
            pinnedAt=None, status='active', rootId=doc_id, version=1, previousVersionId=None,
            revisedAt=captured or now,
            source=dict(kind=kind, channel=channel, clientRequestId=key),
            userTags=[], derived=fresh_derived())
        self._request_recommendations(doc)
        try:
            self.documents.insert_one(doc)
        except DuplicateKeyError:
            if (found := self.existing(key)) is not None:
                return self._replay_ingest(found, content, file_ids), False
            raise
        self._notify(doc)
        return doc, True

    @staticmethod
    def _replay_ingest(found: dict, content: str, file_ids: list[str]) -> dict:
        require(found.get('version', 1) == 1 and found.get('content') == content and found.get('fileIds') == file_ids,
                '该 Idempotency-Key 已用于不同的内容', 409)
        return found

    def _claim_files(self, doc_id: str, file_ids: list[str]) -> list[str]:
        available = {'docId': {'$in': [None, doc_id]}, 'state': 'committed'}
        if len(file_ids) == 1:
            row = self.files.find_one_and_update(
                {'_id': file_ids[0], **available}, {'$set': {'docId': doc_id}}, projection={'originalName': 1})
            if row:
                return [row['originalName']]
            # On a miss use the same detailed errors as a multi-file claim.
        rows = {r['_id']: r for r in self.files.find({'_id': {'$in': file_ids}},
                                                     {'state': 1, 'docId': 1, 'originalName': 1})}
        for fid in file_ids:
            row = rows.get(fid)
            if row is None:
                raise ApiError(409, '文件不存在或已过期，请重新上传', code='attachment_expired', fileId=fid)
            require(row['state'] == 'committed', '文件尚未上传完成', 409)
            require(row['docId'] in (None, doc_id), '文件已属于其他记录', 409)
        # A claimed file is never expired, even if the document insert below fails.
        claimed = self.files.update_many({'_id': {'$in': file_ids}, **available}, {'$set': {'docId': doc_id}})
        if claimed.matched_count != len(file_ids):
            self.files.update_many({'_id': {'$in': file_ids}, 'docId': doc_id}, {'$set': {'docId': None}})
            raise ApiError(409, '文件状态已变化，请重试')
        return [rows[fid]['originalName'] for fid in file_ids]

    def revise(self, root_id: str, content: object, base_version_id: object, *, key: str | None = None,
               channel: str = 'api', kind: str = 'api', restored_from: str | None = None,
               recommendation_id: str | None = None) -> tuple[dict, bool]:
        """Appends a new version with new text; the base version stays untouched apart from its status.

        Returns (version, created). Unchanged text creates nothing and returns the current version.
        """
        content = self._check_content(content)
        require(isinstance(base_version_id, str) and base_version_id, 'baseVersionId 必须是版本 ID')
        key = check_idempotency_key(key)
        if (found := self.existing(key)) is not None:
            return self._replay(found, root_id, content, base_version_id), False

        self.finish_pending(root_id)
        current = self.documents.find_one({'rootId': root_id, 'status': 'active'})
        if current is None or current['_id'] != base_version_id:
            # A concurrent activation can briefly leave no active version after finish_pending.
            if (found := self.existing(key)) is not None:
                return self._replay(found, root_id, content, base_version_id), False
            if current is None:
                root = self.documents.find_one({'_id': root_id, 'rootId': root_id}, {'_id': 1})
                require(root is not None, '这条记录不存在', 404)
            raise ApiError(409, '这条记忆已在别处修改，请刷新后重试')
        if current.get('content') == content or document_content(current) == content:
            return current, False
        require(content.strip() or current.get('fileIds'), '文字和文件不能同时为空')

        now = utcnow()
        doc = dict(
            _id=_doc_id_for(key), title=current.get('title'), contentType=current.get('contentType', 'text/plain'),
            content=content, fileIds=list(current.get('fileIds', [])), fileNames=list(current.get('fileNames', [])),
            capturedAt=current['capturedAt'], createdAt=now, updatedAt=now, lastAccessedAt=None,
            pinnedAt=current.get('pinnedAt'), status='pending', rootId=root_id, version=current['version'] + 1,
            previousVersionId=current['_id'], restoredFromVersionId=restored_from, revisedAt=now,
            source=dict(kind=kind, channel=channel, clientRequestId=key),
            userTags=list(current.get('userTags', [])), derived=fresh_derived())
        if recommendation_id:
            doc['source']['recommendationId'] = recommendation_id
            doc['manualProcessing'] = 'remember'
        elif not restored_from:
            self._request_recommendations(doc)
        try:
            self.documents.insert_one(doc)
        except DuplicateKeyError:
            # root_version admits one successor per base: whoever loses the race must re-read.
            if (found := self.existing(key)) is not None:
                return self._replay(found, root_id, content, base_version_id), False
            raise ApiError(409, '这条记忆已在别处修改，请刷新后重试')
        self._activate(doc)
        return self.documents.find_one({'_id': doc['_id']}), True

    def restore(self, root_id: str, version_id: str, base_version_id: object, *, key: str | None = None,
                channel: str = 'api', kind: str = 'api') -> tuple[dict, bool]:
        """Rollback = a new version carrying an old version's text; the old version is not modified."""
        target = self.documents.find_one({'_id': version_id, 'rootId': root_id})
        require(target is not None, '这个版本不存在', 404)
        return self.revise(root_id, document_content(target), base_version_id, key=key,
                           channel=channel, kind=kind, restored_from=version_id)

    def finish_pending(self, root_id: str | None = None) -> int:
        """Rolls forward versions left `pending` by a crash between insert and activation."""
        query = {'status': 'pending'} | ({'rootId': root_id} if root_id is not None else {})
        count = 0
        for doc in self.documents.find(query):
            self._activate(doc)
            count += 1
        return count

    def backfill_accepted_projects(self) -> None:
        """Repair missing links on previously accepted versions, without touching existing choices."""
        query = {'status': 'active', 'manualProcessing': 'remember'}
        fields = {'previousVersionId': 1, 'rootId': 1, 'createdAt': 1}
        for docs in batched(self.documents.find(query, fields), 256):
            self._inherit_accepted_projects(docs)

    def _inherit_accepted_projects(self, docs: tuple[dict, ...]) -> None:
        # Carry the same projects the owner saw, including links from timeline marks.
        # The marks themselves still refer to the original version.
        db = self.documents.database
        projects = version_projects(db, [vid for d in docs for vid in (d['_id'], d['previousVersionId'])])
        for doc in docs:
            names = projects.get(doc['previousVersionId'])
            if names and doc['_id'] not in projects:
                db.assistant_labels.update_one({'_id': doc['_id']}, {'$setOnInsert': membership(names) | {
                    'rootId': doc['rootId'], 'updatedAt': doc['createdAt']}}, upsert=True)

    def _activate(self, doc: dict) -> None:
        # A pending version won root_version against its base, so it is the only legal successor.
        # Supersede first: active_per_root never allows two active versions, not even briefly.
        self.documents.update_one({'_id': doc['previousVersionId'], 'status': 'active'},
                                  {'$set': {'status': 'superseded'}})
        base = self.documents.find_one({'_id': doc['previousVersionId']}, {'pinnedAt': 1})
        pinned = base.get('pinnedAt') if base is not None else doc.get('pinnedAt')
        # Only the sidecar is copied. This also works for edits without a worker and restores.
        labels = self.documents.database.assistant_labels
        manual = labels.find_one({'rootId': doc['rootId'], 'manual': True}, sort=[('updatedAt', -1)])
        if manual:
            labels.update_one({'_id': doc['_id']}, {'$setOnInsert': {
                k: manual[k] for k in ('rootId', 'project', 'projects', 'manual', 'updatedAt') if k in manual}},
                upsert=True)
        elif doc.get('manualProcessing') == 'remember':
            self._inherit_accepted_projects((doc,))
        activated = self.documents.update_one({'_id': doc['_id'], 'status': 'pending'},
                                              {'$set': {'status': 'active', 'pinnedAt': pinned}})
        if activated.modified_count:
            self._notify(doc)

    def _replay(self, found: dict, root_id: str, content: str, base_version_id: str) -> dict:
        require(found.get('rootId') == root_id and found.get('content') == content
                and found.get('previousVersionId') == base_version_id, '该 Idempotency-Key 已用于不同的内容', 409)
        if found.get('status') == 'pending':
            self.finish_pending(root_id)
            found = self.documents.find_one({'_id': found['_id']})
        return found

    def _check_content(self, content: object) -> str:
        content = '' if content is None else content
        require(isinstance(content, str), '文字内容必须是文本')
        try:
            size = len(content.encode('utf-8'))
        except UnicodeEncodeError:
            raise ApiError(400, '文字内容含有无效字符') from None
        require(size <= self.settings.max_content_bytes,
                f'文字不能超过 {self.settings.max_content_bytes // 1024} KB', 413)
        return content

    def store_stream(self, stream: BinaryIO, filename: object, mime_type: object) -> str:
        """Writes one multipart file into the hot tier and commits its metadata, unattached."""
        file_id = new_id('file')
        size, digest = self.store.write_stream(file_id, stream, self.settings.max_file_bytes)
        final = self.store.commit(file_id)
        name = clean_filename(filename)
        try:
            self.files.insert_one(self.uploads.new_file_record(
                file_id, name, attachment_mime_type(name, mime_type), size, 'committed',
                sha256=digest, hotPath=str(final)))
        except Exception:
            self.store.discard(file_id)
            raise
        return file_id
