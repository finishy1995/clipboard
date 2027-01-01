"""Reading documents: list, search, timeline, version history, pin. Original content is never modified here.

Only the active version of a record is visible to normal reads; older versions are reachable via `versions()`.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from itertools import groupby
from zoneinfo import ZoneInfo

from pymongo import DESCENDING, ReturnDocument
from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, iso, require, utcnow
from .events import event_details, plan_excerpt
from .google_calendar import document_content
from .learning import published_aliases
from .project_profiles import membership, project_names, version_projects
from .uploads import public_file

SORT = [('pinnedAt', DESCENDING), ('revisedAt', DESCENDING), ('_id', DESCENDING)]
# Both the all-record index and the unpinned view use this revision order.
LATEST_SORT = [('revisedAt', DESCENDING), ('_id', DESCENDING)]
PAGE_SIZE = 20
PINNED_LIMIT = 500
ANALYSIS_FIELDS = ('tags', 'aliases', 'description', 'images.ocrText', 'images.description')
SEARCH_FIELDS = ('content', 'fileNames', *(f'_analysis.{field}' for field in ANALYSIS_FIELDS))
SEARCH_WINDOW = 96
MAX_ANALYSIS_IDS = 128
TARGET_ORDER = {'month': 0, 'week': 1, 'day': 2, 'hour': 3, 'minute': 3}
# Skip internal fields and duplicate file names when reading lists and calendars.
PUBLIC_FIELDS = {'_id': 1, 'rootId': 1, 'version': 1, 'content': 1, 'fileIds': 1, 'capturedAt': 1, 'manualProcessing': 1,
                 'createdAt': 1, 'pinnedAt': 1, 'source.kind': 1, 'source.channel': 1}
PAGE_FIELDS = PUBLIC_FIELDS | {'revisedAt': 1}
SEARCH_PROJECTION = PAGE_FIELDS | {f'_analysis.{field}': 1 for field in ANALYSIS_FIELDS}
FILE_FIELDS = {'originalName': 1, 'mimeType': 1, 'size': 1, 'sha256': 1, 'storageTier': 1}


def analysis_matches(analysis: dict, words: list[str]) -> list[str]:
    fields = [*analysis.get('tags', []), *analysis.get('aliases', []), analysis.get('description', '')]
    for image in analysis.get('images', []):
        fields.extend((image.get('ocrText', ''), image.get('description', '')))
    excerpts = {}
    for term in words:
        pattern = re.compile(re.escape(term), re.IGNORECASE)
        for field in fields:
            if field and (match := pattern.search(field)):
                start, end = max(0, match.start() - 24), min(len(field), match.end() + 24)
                excerpt = ('…' if start else '') + field[start:end] + ('…' if end < len(field) else '')
                excerpts[excerpt] = None
                break
    return list(excerpts)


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
        self.target_times = db.document_target_times

    def public(self, docs: list[dict]) -> list[dict]:
        ids = list(dict.fromkeys(fid for d in docs for fid in d.get('fileIds', [])))
        files = {f['_id']: f for f in self.files.find({'_id': {'$in': ids}}, FILE_FIELDS)} if ids else {}
        versions = [d['_id'] for d in docs if d.get('status', 'active') == 'active']
        labels = version_projects(self.documents.database, versions) if versions and self.settings.api_token_hashes else {}
        # Read only the job states in one batch. Review decisions belong to a version,
        # while the original processing request on the document is immutable.
        reviews = [d['_id'] for d in docs if d.get('manualProcessing') == 'recommend'
                   and d.get('status', 'active') == 'active']
        jobs = self.documents.database.document_recommendations
        states = {j['_id']: j['state'] for j in jobs.find({'_id': {'$in': reviews}}, {'state': 1})} if reviews else {}
        zone = ZoneInfo(self.settings.timezone)
        result = []
        for d in docs:
            version = d.get('version', 1)
            result.append({
                'id': d.get('rootId', d['_id']),
                'versionId': d['_id'],
                'version': version,
                'content': document_content(d),
                'files': [public_file(files[fid]) for fid in d.get('fileIds', []) if fid in files],
                'capturedAt': iso(d.get('capturedAt')),
                'createdAt': iso(d.get('createdAt')),
                'capturedLocalAt': d['capturedAt'].astimezone(zone).isoformat() if d.get('capturedAt') else None,
                'editedAt': iso(d.get('createdAt')) if version > 1 else None,
                'pinned': d.get('pinnedAt') is not None,
                'pinnedAt': iso(d.get('pinnedAt')),
                'source': {k: d.get('source', {}).get(k) for k in ('kind', 'channel')},
            })
            if d.get('searchMatches'):
                result[-1]['searchMatches'] = d['searchMatches']
            if d.get('manualProcessing') and d.get('status', 'active') == 'active':
                result[-1]['manualProcessing'] = d['manualProcessing']
                if d['manualProcessing'] == 'recommend':
                    result[-1]['recommendationState'] = states.get(d['_id'], 'queued')
            if d.get('status', 'active') == 'active' and self.settings.api_token_hashes:
                result[-1].update(membership(labels.get(d['_id'], [])))
        return result

    def _active(self, doc_id: str) -> dict:
        doc = self.documents.find_one({'rootId': doc_id, 'status': 'active'}, PUBLIC_FIELDS)
        require(doc is not None, '这条记录不存在', 404)
        return doc

    def get(self, doc_id: str) -> dict:
        return self.public([self._active(doc_id)])[0]

    def versions(self, doc_id: str) -> list[dict]:
        """Every version of a record, newest first. Superseded versions are only ever exposed here."""
        fields = PUBLIC_FIELDS | {'status': 1, 'restoredFromVersionId': 1}
        docs = list(self.documents.find({'rootId': doc_id, 'status': {'$in': ['active', 'superseded']}}, fields)
                    .sort('version', DESCENDING))
        require(docs, '这条记录不存在', 404)
        numbers = {d['_id']: d.get('version') for d in docs}
        result = []
        for doc, item in zip(docs, self.public(docs)):
            result.append(item | {'current': doc['status'] == 'active',
                                  'restoredFromVersion': numbers.get(doc.get('restoredFromVersionId'))})
        return result

    def _find(self, query: str, filters: list[dict], sort: list[tuple[str, int]], limit: int,
              *, pinned_only: bool = False) -> list[dict]:
        query = query.strip()
        require(len(query) <= 200, '搜索关键词不能超过 200 个字符')
        active = {'$and': [{'status': 'active'}, *filters]}
        if not query:
            return list(self.documents.find(active, PAGE_FIELDS).sort(sort).limit(limit))

        words = list(dict.fromkeys(query.split()))
        patterns = {word: {'$regex': re.escape(word), '$options': 'i'} for word in words}
        aliases = published_aliases(self.analysis.database, words)
        project_match = {'$regex': '|'.join(re.escape(w) for w in words), '$options': 'i'}
        for label in self.analysis.database.assistant_labels.find(
                {'$or': [{'project': project_match}, {'projects': project_match}]}):
            aliases.setdefault(label['_id'], []).extend(project_names(label))
        terms, alias_ids = [], {}
        for word, pattern in patterns.items():
            options = [{field: pattern} for field in SEARCH_FIELDS]
            ids = [vid for vid, values in aliases.items() if any(word.casefold() in v.casefold() for v in values)]
            if ids:
                options.append({'_id': {'$in': ids}})
            alias_ids[word] = ids
            terms.append({'$or': options})
        match = [
            {'$lookup': {'from': self.analysis.name, 'localField': '_id',
                         'foreignField': '_id', 'as': '_analysis'}},
            {'$match': {'$and': terms}},
            {'$project': SEARCH_PROJECTION},
        ]
        ordered = [{'$match': active}, {'$sort': dict(sort)}]
        if not pinned_only:
            # Common terms can fill the page directly from the ordered index. A rare
            # term should not force a lookup on every single version in the library.
            recent = ordered + [{'$limit': max(SEARCH_WINDOW, limit)}] + match
            docs = self._search_page(recent, words, limit, aliases, probe=True)
            if len(docs) == limit:
                return docs

            # Every hit must contain the longest term somewhere. Bound the ID list
            # and fall back to the full join if the analysis alone is too broad.
            longest = max(words, key=len)
            pattern = patterns[longest]
            meta = {'$or': [{field: pattern} for field in ANALYSIS_FIELDS]}
            ids = [row['_id'] for row in self.analysis.find(meta, {'_id': 1}, limit=MAX_ANALYSIS_IDS + 1,
                                                            batch_size=MAX_ANALYSIS_IDS + 1)]
            ids.extend(alias_ids[longest])
            if len(ids) <= MAX_ANALYSIS_IDS:
                candidates = [{'content': pattern}, {'fileNames': pattern}]
                if ids:
                    candidates.append({'_id': {'$in': ids}})
                ordered = [{'$match': active | {'$or': candidates}}, {'$sort': dict(sort)}]
        # Re-evaluate the entire requested range, including the probe, for a single
        # consistent ordering. Always check every term against the joined version.
        return self._search_page(ordered + match, words, limit, aliases)

    def _search_page(self, pipeline: list[dict], words: list[str], limit: int,
                     aliases: dict[str, list[str]], *, probe: bool = False) -> list[dict]:
        docs = []
        # Let MongoDB exhaust the bounded probe in the first batch, avoiding a
        # second round trip to close its cursor. The full search must allow for
        # hidden calendar matches and can continue fetching until the page fills.
        if probe:
            pipeline = pipeline + [{'$limit': limit}]
        batch_size = limit + 1 if probe else limit
        with self.documents.aggregate(pipeline, batchSize=batch_size) as rows:
            for doc in rows:
                analysis = doc.pop('_analysis')
                doc['analyzed'] = bool(analysis)
                # An explicit alias does not mark the record as processed by the daily worker.
                if values := aliases.get(doc['_id']):
                    if not analysis:
                        analysis = [{}]
                    analysis[0].setdefault('aliases', []).extend(values)
                # Legacy calendar text can match hidden metadata. Filter before counting a page.
                if doc.get('source', {}).get('kind') == 'google_calendar':
                    visible = document_content(doc).casefold()
                    if not all(term.casefold() in visible or (analysis and analysis_matches(analysis[0], [term]))
                               for term in words):
                        continue
                elif analysis:
                    doc['searchMatches'] = analysis_matches(analysis[0], words)
                docs.append(doc)
                if len(docs) == limit:
                    break
        return docs

    def list(self, query: str = '', limit: int | None = None) -> list[dict]:
        limit = min(abs(limit or self.settings.list_limit), 500)
        return self.public(self._find(query, [], SORT, limit))

    def pinned_list(self, query: str = '') -> list[dict]:
        return self.public(self._find(query, [{'pinnedAt': {'$type': 'date'}}],
                                      [('pinnedAt', DESCENDING), ('_id', DESCENDING)], PINNED_LIMIT, pinned_only=True))

    def latest_page(self, query: str = '', limit: int | None = None, before: str | None = None,
                    *, include_pinned: bool = False, pinned_only: bool = False, include_status: bool = True) -> dict:
        """Keyset pagination by revision time."""
        limit = min(limit or PAGE_SIZE, 100)
        require(limit > 0, '每页条数必须大于 0')
        filters = [] if include_pinned else [{'pinnedAt': {'$type': 'date'} if pinned_only else None}]
        if before:
            revised, doc_id = parse_cursor(before)
            filters.append({'$or': [{'revisedAt': {'$lt': revised}},
                                    {'revisedAt': revised, '_id': {'$lt': doc_id}}]})
        docs = self._find(query, filters, LATEST_SORT, limit + 1, pinned_only=pinned_only)
        has_next = len(docs) > limit
        docs = docs[:limit]
        cursor = f"{iso(docs[-1]['revisedAt'])}|{docs[-1]['_id']}" if has_next else None
        result = self.public(docs)
        if include_pinned and include_status and result:
            version_ids = [item['versionId'] for item in result]
            if query.strip():
                analyzed = {doc['_id'] for doc in docs if doc['analyzed']}
            else:
                analyzed = {row['_id'] for row in self.analysis.find({'_id': {'$in': version_ids}}, {'_id': 1})}
            targets = {row['_id']: row['targetTime'] for row in self.target_times.find(
                {'_id': {'$in': version_ids}}, {'targetTime': 1})}
            for item in result:
                version_id = item['versionId']
                item['analyzed'] = version_id in analyzed
                item['targetTimeAnalyzed'] = version_id in targets
                item['targetTime'] = targets.get(version_id)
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
        docs = self.documents.find({'status': 'active', 'capturedAt': {'$gte': start, '$lt': end}}, PUBLIC_FIELDS)
        return self.public(list(docs.sort([('capturedAt', DESCENDING), ('_id', DESCENDING)])))

    def _target_date(self, day: str | None) -> tuple[date, date]:
        today = utcnow().astimezone(ZoneInfo(self.settings.timezone)).date()
        if day is None:
            return today, today
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            raise ApiError(400, '日期格式应为 YYYY-MM-DD')
        require(parsed.isoformat() == day, '日期格式应为 YYYY-MM-DD')
        return parsed, today

    def _target_documents(self, days: list[date]) -> list[dict]:
        week = days[0].isocalendar()
        targets = [f'{week.year:04d}-W{week.week:02d}']
        # Keep ranges inside each month so they cannot include YYYY-Www or a bare YYYY-MM.
        ranges = []
        for month, dates in groupby((day.isoformat() for day in days), key=lambda value: value[:7]):
            targets.append(month)
            values = list(dates)
            for field in ('targetTime.value', 'planTime.value'):
                ranges.append({field: {'$gte': values[0], '$lte': values[-1] + 'T23:59'}})
        rows = list(self.target_times.aggregate([
            {'$match': {'$or': [{'targetTime.value': {'$in': targets}}, *ranges]}},
            {'$lookup': {'from': self.documents.name, 'localField': '_id', 'foreignField': '_id', 'as': 'document'}},
            # _id matches at most one version. Filtering first keeps the indexed equality lookup on MongoDB 8.
            {'$match': {'document.status': 'active'}},
            {'$unwind': '$document'},
            {'$project': {'targetTime': 1, 'event': 1, 'planTime': 1,
                          **{f'document.{key}': 1 for key in PUBLIC_FIELDS}}},
        ]))
        details = event_details(rows)
        dates = {day.isoformat() for day in days}
        entries = []
        for row in rows:
            value = row['targetTime']['value']
            if value in targets or value[:10] in dates:
                entries.append(row | details.get(row['_id'], {}))
            if row.get('planTime') and row['planTime']['value'][:10] in dates:
                entries.append(row | {'targetTime': row['planTime'], 'eventKind': 'plan',
                                      'eventText': plan_excerpt(row['document']['content'])})
        # Stable sorts keep the newest record first for equal targets without a blocking sort after lookup.
        ordered = sorted(entries, key=lambda row: (row['document']['capturedAt'], row['_id']), reverse=True)
        ordered.sort(key=lambda row: (TARGET_ORDER[row['targetTime']['precision']], row['targetTime']['value']))
        docs = self.public([row['document'] for row in ordered])
        for doc, row in zip(docs, ordered):
            doc.update({k: row[k] for k in ('targetTime', 'eventKind', 'eventText', 'eventRelatedId') if k in row})
        return docs

    def target_timeline(self, day: str | None) -> dict:
        selected, today = self._target_date(day)
        return {'date': selected.isoformat(), 'today': today.isoformat(),
                'documents': self._target_documents([selected])}

    def target_week(self, day: str | None) -> dict:
        selected, today = self._target_date(day)
        start = selected - timedelta(days=selected.weekday())
        try:
            days = [start + timedelta(days=offset) for offset in range(7)]
        except OverflowError:
            raise ApiError(400, '日期所在周超出支持范围')
        return {'weekStart': start.isoformat(), 'weekEnd': days[-1].isoformat(),
                'today': today.isoformat(), 'timezone': self.settings.timezone,
                'documents': self._target_documents(days)}

    def pin(self, doc_id: str, pinned: object) -> dict:
        require(type(pinned) is bool, '置顶状态必须为布尔值')
        current = self._active(doc_id)
        if pinned and current.get('pinnedAt') is not None:
            return self.public([current])[0]
        doc = self.documents.find_one_and_update(
            {'_id': current['_id'], 'status': 'active'},
            {'$set': {'pinnedAt': utcnow() if pinned else None, 'updatedAt': utcnow()}},
            projection=PUBLIC_FIELDS, return_document=ReturnDocument.AFTER)
        require(doc is not None, '这条记忆已在别处修改，请刷新后重试', 409)
        return self.public([doc])[0]
