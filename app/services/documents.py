"""Reading documents: list, search, timeline, version history, pin. Original content is never modified here.

Only the active version of a record is visible to normal reads; older versions are reachable via `versions()`.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, iso, require, utcnow
from .uploads import public_file

SORT = [('pinnedAt', DESCENDING), ('revisedAt', DESCENDING), ('_id', DESCENDING)]
# Both the all-record index and the unpinned view use this revision order.
LATEST_SORT = [('revisedAt', DESCENDING), ('_id', DESCENDING)]
PAGE_SIZE = 20
PINNED_LIMIT = 500
SEARCH_FIELDS = ('content', 'fileNames', '_analysis.tags', '_analysis.aliases', '_analysis.description',
                 '_analysis.images.ocrText', '_analysis.images.description')


def parse_cursor(cursor: str) -> tuple[datetime, str]:
    revised, sep, doc_id = cursor.partition('|')
    require(sep and doc_id, '翻页参数无效')
    try:
        value = datetime.fromisoformat(revised.replace('Z', '+00:00'))
    except ValueError:
        raise ApiError(400, '翻页参数无效')
    require(value.tzinfo is not None, '翻页参数无效')
    return value, doc_id


class DocumentService:
    def __init__(self, db: Database, settings: Settings):
        self.documents, self.files, self.settings = db.documents, db.files, settings
        self.analysis = db.document_analysis

    def public(self, docs: list[dict]) -> list[dict]:
        ids = [fid for d in docs for fid in d.get('fileIds', [])]
        files = {f['_id']: f for f in self.files.find({'_id': {'$in': ids}})} if ids else {}
        result = []
        for d in docs:
            version = d.get('version', 1)
            result.append({
                'id': d.get('rootId', d['_id']),
                'versionId': d['_id'],
                'version': version,
                'content': d.get('content') or '',
                'files': [public_file(files[fid]) for fid in d.get('fileIds', []) if fid in files],
                'capturedAt': iso(d.get('capturedAt')),
                'createdAt': iso(d.get('createdAt')),
                'editedAt': iso(d.get('createdAt')) if version > 1 else None,
                'pinned': d.get('pinnedAt') is not None,
                'pinnedAt': iso(d.get('pinnedAt')),
                'source': {k: d.get('source', {}).get(k) for k in ('kind', 'channel')},
            })
        return result

    def _active(self, doc_id: str) -> dict:
        doc = self.documents.find_one({'rootId': doc_id, 'status': 'active'})
        require(doc is not None, '这条记录不存在', 404)
        return doc

    def get(self, doc_id: str) -> dict:
        return self.public([self._active(doc_id)])[0]

    def versions(self, doc_id: str) -> list[dict]:
        """Every version of a record, newest first. Superseded versions are only ever exposed here."""
        docs = list(self.documents.find({'rootId': doc_id, 'status': {'$in': ['active', 'superseded']}})
                    .sort('version', DESCENDING))
        require(docs, '这条记录不存在', 404)
        numbers = {d['_id']: d.get('version') for d in docs}
        result = []
        for doc, item in zip(docs, self.public(docs)):
            result.append(item | {'current': doc['status'] == 'active',
                                  'restoredFromVersion': numbers.get(doc.get('restoredFromVersionId'))})
        return result

    def _find(self, query: str, filters: list[dict], sort: list[tuple[str, int]], limit: int) -> list[dict]:
        query = query.strip()
        require(len(query) <= 200, '搜索关键词不能超过 200 个字符')
        active = {'$and': [{'status': 'active'}, *filters]}
        if not query:
            return list(self.documents.find(active).sort(sort).limit(limit))

        terms = []
        for term in query.split():
            regex = {'$regex': re.escape(term), '$options': 'i'}
            terms.append({'$or': [{field: regex} for field in SEARCH_FIELDS]})
        pipeline = [
            {'$match': active},
            {'$sort': dict(sort)},
            {'$lookup': {'from': self.analysis.name, 'localField': '_id',
                         'foreignField': '_id', 'as': '_analysis'}},
            {'$match': {'$and': terms}},
            {'$limit': limit},
            {'$project': {'_analysis': 0}},
        ]
        return list(self.documents.aggregate(pipeline))

    def list(self, query: str = '', limit: int | None = None) -> list[dict]:
        limit = abs(min(limit or self.settings.list_limit, 500))
        return self.public(self._find(query, [], SORT, limit))

    def pinned_list(self, query: str = '') -> list[dict]:
        return self.public(self._find(query, [{'pinnedAt': {'$type': 'date'}}],
                                      [('pinnedAt', DESCENDING), ('_id', DESCENDING)], PINNED_LIMIT))

    def latest_page(self, query: str = '', limit: int | None = None, before: str | None = None,
                    *, include_pinned: bool = False) -> dict:
        """Keyset pagination by revision time. The web list keeps pinned records in a separate section."""
        limit = min(limit or PAGE_SIZE, 100)
        require(limit > 0, '每页条数必须大于 0')
        filters = [] if include_pinned else [{'pinnedAt': None}]
        if before:
            revised, doc_id = parse_cursor(before)
            filters.append({'$or': [{'revisedAt': {'$lt': revised}},
                                    {'revisedAt': revised, '_id': {'$lt': doc_id}}]})
        docs = self._find(query, filters, LATEST_SORT, limit + 1)
        has_next = len(docs) > limit
        docs = docs[:limit]
        cursor = f"{iso(docs[-1]['revisedAt'])}|{docs[-1]['_id']}" if has_next else None
        result = self.public(docs)
        if include_pinned and result:
            version_ids = [item['versionId'] for item in result]
            analyzed = {row['_id'] for row in self.analysis.find({'_id': {'$in': version_ids}}, {'_id': 1})}
            for item in result:
                item['analyzed'] = item['versionId'] in analyzed
        return {'documents': result, 'nextCursor': cursor}

    def has_active_attachment(self, doc_id: str, file_id: str) -> bool:
        return self.documents.find_one({'rootId': doc_id, 'status': 'active', 'fileIds': file_id}, {'_id': 1}) is not None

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
        current = self._active(doc_id)
        if pinned and current.get('pinnedAt') is not None:
            return self.public([current])[0]
        doc = self.documents.find_one_and_update(
            {'_id': current['_id'], 'status': 'active'},
            {'$set': {'pinnedAt': utcnow() if pinned else None, 'updatedAt': utcnow()}},
            return_document=ReturnDocument.AFTER)
        require(doc is not None, '这条记忆已在别处修改，请刷新后重试', 409)
        return self.public([doc])[0]
