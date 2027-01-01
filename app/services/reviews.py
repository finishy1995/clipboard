"""Owner-only period summaries and append-only, source-linked project annotations."""
from __future__ import annotations

import re
from calendar import monthrange
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from itertools import islice
from typing import Iterable
from zoneinfo import ZoneInfo

from pymongo import DESCENDING
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..config import Settings
from ..core import ApiError, check_idempotency_key, iso, new_id, require, text_field, utcnow
from .documents import ANALYSIS_FIELDS, LATEST_SORT, MAX_ANALYSIS_IDS, SEARCH_FIELDS, parse_cursor
from .events import events_for_versions
from .google_calendar import document_content
from .learning import published_aliases

MAX_ITEMS = 500
MATCH_PAGE = 50
KINDS = {'decision': '决定', 'progress': '进展', 'verification': '验证', 'paused': '暂缓'}
CALENDAR = 'google_calendar'
RECORD_FIELDS = {'_id': 1, 'rootId': 1, 'capturedAt': 1, 'source.kind': 1, 'content': 1, 'pinnedAt': 1}


def _window(period: str, raw: str | None, today: date, zone: ZoneInfo) -> tuple[date, date, dict]:
    require(period in ('week', 'month'), '回顾周期只能选择周或月')
    try:
        selected = today if raw is None else date.fromisoformat(raw)
        require(raw is None or selected.isoformat() == raw, '日期格式应为 YYYY-MM-DD')
        if period == 'week':
            start = selected - timedelta(days=selected.weekday())
            end = start + timedelta(days=6)
        else:
            start = selected.replace(day=1)
            end = selected.replace(day=monthrange(selected.year, selected.month)[1])
        # Build each local midnight independently, including weeks with a DST transition.
        lower = datetime.combine(start, time.min, zone).astimezone(timezone.utc)
        upper = datetime.combine(end + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ApiError(400, '请使用有效范围内的 YYYY-MM-DD 日期')
    return start, end, {'$gte': lower, '$lt': upper}


def _key(raw: str | None) -> str:
    key = check_idempotency_key(raw)
    require(key, '缺少 Idempotency-Key')
    return key


def _same(row: dict, fields: dict) -> dict:
    require(all(row[k] == v for k, v in fields.items()), '该 Idempotency-Key 已用于不同的内容', 409)
    return row


def _append(collection: Collection, prefix: str, key: str, fields: dict) -> dict:
    row = {'_id': new_id(prefix), 'idempotencyKey': key, 'createdAt': utcnow(), **fields}
    try:
        collection.insert_one(row)
    except DuplicateKeyError:
        if existing := collection.find_one({'idempotencyKey': key}):
            return _same(existing, fields)
        raise
    return row


def _project(row: dict) -> dict:
    return {'id': row['_id'], 'name': row['name'], 'keywords': row['keywords'], 'createdAt': iso(row['createdAt'])}


def _excerpt(text: str) -> str:
    compact = ' '.join(text[:500].split())
    return compact[:120] + ('…' if len(compact) > 120 or len(text) > 500 else '')


def _calendar_title(doc: dict) -> str:
    # Never include a calendar's name, link, location or hidden legacy fields in a heading.
    return ' '.join(document_content(doc).partition('\n')[0].split()) or '（无标题）'


class ReviewService:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.zone = ZoneInfo(settings.timezone)
        self.projects, self.entries = db.review_projects, db.project_entries

    def _record(self, doc: dict, text: str, target: dict | None = None) -> dict:
        return {'documentId': doc['rootId'], 'versionId': doc['_id'],
                'source': doc.get('source', {}).get('kind') or 'manual',
                'excerpt': _excerpt(text), 'pinned': bool(doc.get('pinnedAt')),
                'capturedLocalAt': doc['capturedAt'].astimezone(self.zone).isoformat(),
                'targetTime': target}

    def _records(self, docs: Iterable[dict], topics: Counter | None = None) -> list[dict]:
        # Keep only short excerpts in memory. A report never returns raw attachments,
        # calendar metadata, thought notes or the contents of an earlier version.
        records = {}
        for doc in docs:
            text = _calendar_title(doc) if doc.get('source', {}).get('kind') == CALENDAR else document_content(doc)
            records[doc['_id']] = self._record(doc, text)
        if not records:
            return []
        versions = list(records)
        query = {'_id': {'$in': versions}}
        for row in self.db.document_analysis.find(query, {'tags': 1, 'description': 1}):
            item = records[row['_id']]
            if item['source'] != CALENDAR:
                if not item['excerpt']:
                    item['excerpt'] = _excerpt(row.get('description', ''))
                if topics is not None:
                    topics.update(dict.fromkeys(row.get('tags', []), 1))
        for row in self.db.document_target_times.find(query, {'targetTime': 1, 'eventTime': 1}):
            item = records[row['_id']]
            item['targetTime'] = row.get('targetTime')
            if item['source'] == CALENDAR:
                item['eventTime'] = row.get('eventTime') or item['targetTime']
        for version, event in events_for_versions(self.db, versions).items():
            records[version].update(event)
        return list(records.values())

    def _entry_rows(self, rows: list[dict]) -> list[dict]:
        if not rows:
            return []
        sources = self.db.documents.find(
            {'status': 'active', '_id': {'$in': list({row['versionId'] for row in rows})}}, RECORD_FIELDS)
        current = {r['versionId']: r for r in self._records(sources)}
        result = []
        for row in rows:
            rec = current.get(row['versionId'])
            result.append({'id': row['_id'], 'createdAt': iso(row['createdAt']),
                           'sourceChanged': rec is None, 'record': rec,
                           **{k: row[k] for k in ('projectId', 'projectName', 'documentId', 'versionId',
                                                  'kind', 'reason', 'nextStep')}})
        return result

    def _timeline(self, filters: dict) -> tuple[list[dict], bool]:
        rows = list(self.entries.find(filters).sort('createdAt', DESCENDING).limit(MAX_ITEMS + 1))
        return self._entry_rows(rows[:MAX_ITEMS]), len(rows) > MAX_ITEMS

    def list_projects(self) -> dict:
        rows = list(self.projects.find().sort('_id', DESCENDING).limit(MAX_ITEMS + 1))
        return {'projects': [_project(row) for row in rows[:MAX_ITEMS]], 'truncated': len(rows) > MAX_ITEMS}

    def create_project(self, payload: dict, key: str | None) -> dict:
        require(payload.keys() <= {'name', 'keywords'}, '项目字段无效')
        name = text_field(payload.get('name'), '项目名称', 80, required=True)
        words = payload.get('keywords')
        require(isinstance(words, list) and 1 <= len(words) <= 12, '请填写 1 至 12 个项目关键词')
        keywords = {}
        for word in words:
            value = text_field(word, '项目关键词', 80, required=True)
            require('\x00' not in value, '项目关键词含有无效字符')
            keywords.setdefault(value.casefold(), value)
        fields = {'name': name, 'keywords': list(keywords.values())}
        return {'project': _project(_append(self.projects, 'project', _key(key), fields))}

    def _get_project(self, project_id: str) -> dict:
        row = self.projects.find_one({'_id': project_id})
        require(row is not None, '项目不存在', 404)
        return row

    def add_entry(self, project_id: str, payload: dict, key: str | None) -> dict:
        key = _key(key)
        require(payload.keys() <= {'documentId', 'versionId', 'kind', 'reason', 'nextStep'}, '项目标记字段无效')
        kind = payload.get('kind')
        require(isinstance(kind, str) and kind in KINDS, '请选择决定、进展、验证或暂缓')
        document = text_field(payload.get('documentId'), '记录 ID', 200, required=True)
        version = text_field(payload.get('versionId'), '版本 ID', 200, required=True)
        fields = {'projectId': project_id, 'projectName': self._get_project(project_id)['name'],
                  'documentId': document, 'versionId': version, 'kind': kind,
                  'reason': text_field(payload.get('reason', ''), '依据', 1000),
                  'nextStep': text_field(payload.get('nextStep', ''), '待验证事项', 1000)}
        # A retry may arrive after an edit. Return its original marker with sourceChanged,
        # but never permit a new annotation to point at a superseded version.
        if existing := self.entries.find_one({'idempotencyKey': key}):
            row = _same(existing, fields)
        else:
            current = self.db.documents.find_one({'status': 'active', 'rootId': document}, {'_id': 1})
            require(current, '来源记录不存在', 404)
            require(current['_id'] == version, '来源版本已变化，请刷新后再标记', 409)
            row = _append(self.entries, 'mark', key, fields)
        return {'entry': self._entry_rows([row])[0]}

    def _matches(self, project: dict, before: str | None) -> tuple[list[dict], str | None]:
        words = project['keywords']
        public_aliases = published_aliases(self.db, words)
        for label in self.db.assistant_labels.find(
                {'$or': [{'projects': project['name']}, {'project': project['name']}]}, {'_id': 1}):
            public_aliases[label['_id']] = [project['name']]
        pattern = {'$regex': '|'.join(re.escape(w) for w in words), '$options': 'i'}
        active = {'status': 'active'}
        if before:
            revised, doc_id = parse_cursor(before)
            active['$or'] = [{'revisedAt': {'$lt': revised}}, {'revisedAt': revised, '_id': {'$lt': doc_id}}]
        # As in the normal search, avoid joining every version when metadata matches
        # only a small number of documents. A common term falls back to an uncut join.
        meta = {'$or': [{field: pattern} for field in ANALYSIS_FIELDS]}
        ids = [row['_id'] for row in self.db.document_analysis.find(meta, {'_id': 1}, limit=MAX_ANALYSIS_IDS + 1)]
        if len(ids) <= MAX_ANALYSIS_IDS:
            options = [{'content': pattern}, {'fileNames': pattern},
                       {'_id': {'$in': ids + list(public_aliases)}}]
            pipeline = [{'$match': {'$and': [active, {'$or': options}]}}, {'$sort': dict(LATEST_SORT)}]
        else:
            options = [{field: pattern} for field in SEARCH_FIELDS]
            if public_aliases:
                options.append({'_id': {'$in': list(public_aliases)}})
            pipeline = [
                {'$match': active}, {'$sort': dict(LATEST_SORT)},
                {'$lookup': {'from': 'document_analysis', 'localField': '_id',
                             'foreignField': '_id', 'as': '_analysis'}},
                {'$match': {'$or': options}},
            ]
        pipeline += [
            {'$lookup': {'from': 'project_entries', 'localField': '_id', 'foreignField': 'versionId', 'as': 'marks'}},
            {'$match': {'marks.projectId': {'$ne': project['_id']}}},
            {'$project': {**RECORD_FIELDS, 'revisedAt': 1}},
        ]
        matches = []
        with self.db.documents.aggregate(pipeline, batchSize=MATCH_PAGE + 1) as docs:
            for doc in docs:
                if doc.get('source', {}).get('kind') == CALENDAR:
                    # The old calendar template stored metadata not exposed to the reader.
                    visible = document_content(doc)
                    if (visible != doc['content'] and doc['_id'] not in public_aliases
                            and not any(w.casefold() in visible.casefold() for w in words)
                            and not self.db.document_analysis.find_one({'_id': doc['_id'], **meta}, {'_id': 1})):
                        continue
                if len(matches) == MATCH_PAGE:
                    last = matches[-1]
                    return self._records(matches), f"{iso(last['revisedAt'])}|{last['_id']}"
                matches.append(doc)
        return self._records(matches), None

    def project(self, project_id: str, before: str | None = None) -> dict:
        project = self._get_project(project_id)
        entries, truncated = self._timeline({'projectId': project_id})
        records, cursor = self._matches(project, before)
        return {'project': _project(project), 'entries': entries, 'records': records,
                'nextCursor': cursor, 'truncated': truncated}

    def _scheduled(self, field: str, bounds: dict) -> tuple[list[tuple[str, dict]], int]:
        # Keep both sorts on their respective range indexes, before the document lookup.
        query = {f'{field}.value': bounds, f'{field}.precision': {'$in': ['day', 'hour', 'minute']}}
        if field == 'targetTime':
            query['eventTime'] = None
        pipeline = [
            {'$match': query}, {'$sort': {f'{field}.value': DESCENDING}},
            {'$lookup': {'from': 'documents', 'localField': '_id', 'foreignField': '_id', 'as': 'document'}},
            {'$match': {'document.status': 'active', 'document.source.kind': CALENDAR}},
        ]
        rows = self.db.document_target_times.aggregate(pipeline + [
            {'$limit': MAX_ITEMS + 1}, {'$unwind': '$document'},
            {'$project': {'targetTime': 1, 'eventTime': 1, **{f'document.{k}': 1 for k in RECORD_FIELDS}}},
        ])
        items = []
        for row in rows:
            title = _calendar_title(row['document'])
            item = self._record(row['document'], title, row.get('targetTime'))
            items.append((title, item | {'eventTime': row[field]}))
        count = len(items)
        if count > MAX_ITEMS:
            count = next(self.db.document_target_times.aggregate(pipeline + [{'$count': 'n'}]), {'n': 0})['n']
        return items, count

    def _calendar(self, start: date, end: date) -> tuple[list[dict], int]:
        # A sync can backfill old meetings. If the owner postponed a personal target,
        # keep the event in its originally scheduled period, not the reminder period.
        bounds = {'$gte': start.isoformat(), '$lte': end.isoformat() + 'T23:59'}
        items, count = self._scheduled('targetTime', bounds)
        postponed, extra = self._scheduled('eventTime', bounds)
        # An owner can postpone an event between these reads. Keep the updated
        # row once, without removing distinct invitations with identical titles.
        by_id = {row[1]['documentId']: row for row in items + postponed}
        count += extra - (len(items) + len(postponed) - len(by_id))
        items = list(by_id.values())
        items.sort(key=lambda row: row[1]['eventTime']['value'])
        groups = {}
        for title, item in items[-MAX_ITEMS:]:
            group = groups.setdefault(title.casefold(), {'title': title, 'records': []})
            group['records'].append(item)
        return [g | {'count': len(g['records'])} for g in groups.values()], count

    def _summary(self, report: dict) -> str:
        """Summarise observed changes. Never compare a partial period against a complete one."""
        parts = []
        if entries := report['entries']:
            kinds = Counter(e['kind'] for e in entries)
            changes = '、'.join(f'{kinds[k]} 条{label}' for k, label in KINDS.items() if kinds[k])
            projects = len({e['projectId'] for e in entries})
            parts.append(f'{projects} 个项目新增 {changes}标记')
        manual = [r for r in report['records'] if r['source'] == 'manual']
        if manual:
            days = len({r['capturedLocalAt'][:10] for r in manual})
            text = f'有 {days} 天手动记录'
            start = date.fromisoformat(report['start'])
            if not report['truncated'] and report['end'] < report['today'] and start.year > 1:
                period = report['period']
                previous = (start - timedelta(days=1)).isoformat()
                _, _, bounds = _window(period, previous, start, self.zone)
                prior = self.db.documents.count_documents(
                    {'status': 'active', 'source.kind': 'manual', 'capturedAt': bounds})
                delta = len(manual) - prior
                unit = '周' if period == 'week' else '月'
                if delta:
                    direction = '多' if delta > 0 else '少'
                    text += f'，比上{unit}{direction} {abs(delta)} 条'
                else:
                    text += f'，条数与上{unit}持平'
            parts.append(text)
        if diaries := sum(r.get('eventKind') == 'diary' for r in report['records']):
            parts.append(f'日记 {diaries} 篇')
        if repeats := [g for g in report['calendar'] if g['count'] > 1]:
            parts.append(f"{sum(g['count'] for g in repeats)} 条同名日程归为 {len(repeats)} 组")
        if not parts:
            return ''
        return ('已展示的内容中，' if report['truncated'] else '') + '。'.join(parts) + '。'

    def report(self, period: str = 'week', day: str | None = None) -> dict:
        today = utcnow().astimezone(self.zone).date()
        start, end, bounds = _window(period, day, today, self.zone)
        filters = {'status': 'active', 'capturedAt': bounds, 'source.kind': {'$ne': CALENDAR}}
        docs = self.db.documents.find(filters, RECORD_FIELDS).sort('capturedAt', DESCENDING).limit(MAX_ITEMS + 1)
        topics = Counter()
        records = self._records(islice(docs, MAX_ITEMS), topics)
        counts = Counter(item['source'] for item in records)
        more = next(docs, None) is not None
        if more:
            rows = self.db.documents.aggregate([
                {'$match': filters}, {'$group': {'_id': '$source.kind', 'n': {'$sum': 1}}},
            ])
            counts.clear()
            for row in rows:
                counts[row['_id'] or 'manual'] += row['n']
        calendar, scheduled = self._calendar(start, end)
        entries, truncated = self._timeline({'createdAt': bounds})
        report = {
            'period': period, 'start': start.isoformat(), 'end': end.isoformat(), 'today': today.isoformat(),
            'timezone': self.zone.key, 'counts': {'manual': counts['manual'], 'api': counts['api'],
                                                 'import': counts['import'], 'calendar': scheduled},
            'records': records, 'calendar': calendar, 'entries': entries,
            'topics': [{'tag': tag, 'count': n} for tag, n in topics.most_common(10)],
            'truncated': truncated or scheduled > MAX_ITEMS or more,
        }
        return report | {'summary': self._summary(report)}
