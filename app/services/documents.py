"""Reading documents: list, search, timeline, pin. Original content is never modified here."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, iso, require, utcnow
from .uploads import public_file

SORT = [('pinnedAt', DESCENDING), ('capturedAt', DESCENDING), ('_id', DESCENDING)]


class DocumentService:
    def __init__(self, db: Database, settings: Settings):
        self.documents, self.files, self.settings = db.documents, db.files, settings

    def public(self, docs: list[dict]) -> list[dict]:
        ids = [fid for d in docs for fid in d.get('fileIds', [])]
        files = {f['_id']: f for f in self.files.find({'_id': {'$in': ids}})} if ids else {}
        result = []
        for d in docs:
            result.append({
                'id': d['_id'],
                'content': d.get('content') or '',
                'files': [public_file(files[fid]) for fid in d.get('fileIds', []) if fid in files],
                'capturedAt': iso(d.get('capturedAt')),
                'createdAt': iso(d.get('createdAt')),
                'pinned': d.get('pinnedAt') is not None,
                'pinnedAt': iso(d.get('pinnedAt')),
                'source': {k: d.get('source', {}).get(k) for k in ('kind', 'channel')},
            })
        return result

    def get(self, doc_id: str) -> dict:
        doc = self.documents.find_one({'_id': doc_id, 'status': 'active'})
        require(doc is not None, '这条记录不存在', 404)
        return self.public([doc])[0]

    def list(self, query: str = '', limit: int | None = None) -> list[dict]:
        query = query.strip()
        require(len(query) <= 200, '搜索关键词不能超过 200 个字符')
        limit = min(limit or self.settings.list_limit, 500)
        filters: list[dict] = [{'status': 'active'}]
        for term in query.split():
            regex = {'$regex': re.escape(term), '$options': 'i'}
            filters.append({'$or': [{'content': regex}, {'fileNames': regex}]})
        docs = list(self.documents.find({'$and': filters}).sort(SORT).limit(limit))
        return self.public(docs)

    def timeline(self, day: str) -> list[dict]:
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            raise ApiError(400, '日期格式应为 YYYY-MM-DD')
        zone = ZoneInfo(self.settings.timezone)
        start = datetime.combine(parsed, time.min, zone)
        end = start + timedelta(days=1)
        docs = self.documents.find({'status': 'active', 'capturedAt': {'$gte': start, '$lt': end}})
        return self.public(list(docs.sort([('capturedAt', DESCENDING), ('_id', DESCENDING)])))

    def pin(self, doc_id: str, pinned: object) -> dict:
        require(type(pinned) is bool, '置顶状态必须为布尔值')
        current = self.documents.find_one({'_id': doc_id, 'status': 'active'})
        require(current is not None, '这条记录不存在', 404)
        if pinned and current.get('pinnedAt') is not None:
            return self.public([current])[0]
        doc = self.documents.find_one_and_update(
            {'_id': doc_id}, {'$set': {'pinnedAt': utcnow() if pinned else None, 'updatedAt': utcnow()}},
            return_document=ReturnDocument.AFTER)
        return self.public([doc])[0]
