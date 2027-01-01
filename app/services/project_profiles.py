"""Owner corrections, the project directory and on-demand project evidence."""
from __future__ import annotations

from datetime import datetime

from pymongo.database import Database

from ..core import require, text_field, utcnow
from .evidence import source_map

FIELDS = ('description', 'aliases', 'status', 'details', 'summary')
STATUSES = ('active', 'paused', 'archived')
TEXT_FIELDS = {'description': ('一句话介绍', 160), 'details': ('项目详情', 4000), 'summary': ('近期进展', 2000)}


def project_names(row: dict) -> list[str]:
    """Read both the current list and the original single-project projection."""
    if 'projects' in row:
        return row['projects']
    return [row['project']] if row.get('project') else []


def membership(names: list[str]) -> dict:
    return {'projects': names, 'project': names[0] if names else ''}


def version_projects(db: Database, ids: list[str]) -> dict[str, list[str]]:
    # Timeline entries remain immutable. Explicit owner corrections take precedence.
    query = {'$in': ids}
    labels = {r['_id']: r for r in db.assistant_labels.find({'_id': query})}
    names = {vid: list(project_names(row)) for vid, row in labels.items()}
    for mark in db.project_entries.find({'versionId': query}, {'versionId': 1, 'projectName': 1}).sort('_id', 1):
        vid = mark['versionId']
        if not labels.get(vid, {}).get('manual') and mark['projectName'] not in names.setdefault(vid, []):
            names[vid].append(mark['projectName'])
    return names


def checked_profile(data: dict) -> dict:
    changes = {}
    for key, (label, size) in TEXT_FIELDS.items():
        if key in data:
            value = text_field(data[key], label, size)
            require('\x00' not in value, f'{label}含有无效字符')
            if key == 'description':
                require(len(value.splitlines()) <= 1, '一句话介绍请写在一行内')
            changes[key] = value
    if 'status' in data:
        require(data['status'] in STATUSES, '项目状态无效')
        changes['status'] = data['status']
    if 'aliases' in data:
        aliases = data['aliases']
        require(isinstance(aliases, list) and len(aliases) <= 12, '项目别名最多 12 个')
        unique = {}
        for alias in aliases:
            alias = text_field(alias, '项目别名', 80, required=True)
            require('\x00' not in alias and len(alias.splitlines()) == 1, '项目别名无效')
            unique.setdefault(alias.casefold(), alias)
        changes['aliases'] = list(unique.values())
    return changes


def _card(row: dict) -> dict:
    # Pre-profile projects can still be discovered before their first background pass.
    keywords = row.get('keywords') or [row['name']]
    fallback = '待补充简介，关键词为' + '、'.join(keywords)
    return {'id': row['_id'], 'name': row['name'], 'description': row.get('description') or fallback[:160],
            'aliases': row.get('aliases', []), 'status': row.get('status', 'active')}


def _version(row: dict) -> dict:
    return {'_id': row['_id'], 'revision': row.get('revision')}


def _stored(changes: dict) -> dict:
    # Keep the previous progress field and the original project identity / search keywords.
    return {'assistantSummary' if field == 'summary' else field: value for field, value in changes.items()}


class ProjectProfiles:
    def __init__(self, db: Database):
        self.db = db
        self.projects = db.review_projects

    def directory(self) -> list[dict]:
        fields = {'name': 1, 'keywords': 1, 'description': 1, 'status': 1, 'aliases': 1}
        return [_card(row) for row in self.projects.find({}, fields).sort('_id', 1)]

    def _row(self, project_id: str) -> dict:
        row = self.projects.find_one({'_id': project_id})
        require(row, '项目不存在', 404)
        return row

    def _linked(self, rows: list[dict]) -> dict[str, list[str]]:
        # Project timeline annotations and automatic/manual labels are both explicit
        # associations. A keyword match alone is not an association.
        by_id = {row['_id']: set() for row in rows}
        by_name = {row['name']: row['_id'] for row in rows}
        match = {'$in': list(by_name)}
        for label in self.db.assistant_labels.find({'$or': [{'projects': match}, {'project': match}]}):
            for name in project_names(label):
                if name in by_name:
                    by_id[by_name[name]].add(label['_id'])
        marks = list(self.db.project_entries.find({'projectId': {'$in': list(by_id)}},
                                                  {'versionId': 1, 'projectId': 1}))
        overridden = set(self.db.assistant_labels.distinct('_id', {
            'manual': True, '_id': {'$in': [m['versionId'] for m in marks]}})) if marks else set()
        for mark in marks:
            if mark['versionId'] not in overridden:
                by_id[mark['projectId']].add(mark['versionId'])
        ids = set().union(*by_id.values())
        query = {'status': 'active', '_id': {'$in': list(ids)}, 'source.kind': {'$ne': 'garmin'}}
        current = {d['_id']: d['capturedAt'] for d in self.db.documents.find(query, {'capturedAt': 1})} if ids else {}
        return {key: sorted(refs & current.keys(), key=lambda v: (current[v], v), reverse=True)
                for key, refs in by_id.items()}

    def _views(self, rows: list[dict], *, include_sources: bool = True, compact: bool = False) -> list[dict]:
        linked = self._linked(rows)
        # Excerpts are only read for active, recent links after the requested projects are known.
        sources = source_map(self.db, [vid for refs in linked.values() for vid in refs[:12]]) if include_sources else {}
        result = []
        for row in rows:
            refs = linked[row['_id']]
            locked = row.get('lockedFields', [])
            summary = row.get('assistantSummary', '')
            if 'summary' not in locked and not set(row.get('sourceIds', [])).intersection(refs):
                summary = ''
            if include_sources:
                result.append(_card(row) | {'summary': summary,
                                            'sources': [sources[vid] for vid in refs[:12] if vid in sources]})
            else:
                result.append(_card(row) | {'summary': summary[:160] if compact else summary})
        return result

    def briefs(self, names: set[str]) -> list[dict]:
        if not names:
            return []
        rows = list(self.projects.find({'name': {'$in': list(names)}}, {'details': 0}).sort('_id', 1))
        return self._views(rows, include_sources=False, compact=True)

    def weekly(self, start: datetime, end: datetime, due: set[str], activity: dict) -> list[dict]:
        """Rank real activity, not assistantAt. Only selected dossiers leave the server."""
        rows = list(self.projects.find({}, {'name': 1, 'status': 1, 'createdAt': 1, 'profileEditedAt': 1}))
        if not rows:
            return []
        linked = self._linked(rows)
        ids = list({vid for refs in linked.values() for vid in refs})
        dates, entered = {}, {}
        for doc in self.db.documents.find({'_id': {'$in': ids}, 'status': 'active'},
                                          {'revisedAt': 1, 'createdAt': 1, 'source.kind': 1}):
            dates[doc['_id']] = doc['revisedAt']
            if doc.get('source', {}).get('kind') in ('manual', 'api'):
                entered[doc['_id']] = doc.get('createdAt')
        marked = {(m['projectId'], m['versionId']): m['createdAt'] for m in self.db.project_entries.find(
            {'versionId': {'$in': ids}, 'createdAt': {'$lt': end}}, {'versionId': 1, 'projectId': 1, 'createdAt': 1}
        ).sort('createdAt', 1)}
        corrected = {r['_id']: r['updatedAt'] for r in self.db.assistant_labels.find(
            {'_id': {'$in': ids}, 'manual': True, 'updatedAt': {'$lt': end}}, {'updatedAt': 1})}
        ranked = []
        for row in rows:
            key = row['_id']
            times = [row.get('createdAt'), row.get('profileEditedAt'), activity.get(row['name'])]
            for vid in linked[key]:
                times.extend((dates.get(vid), entered.get(vid), marked.get((key, vid)), corrected.get(vid)))
            last = max((t for t in times if t and t < end), default=None)
            if last or not row.get('createdAt') or row['name'] in due:
                ranked.append((last, key, row))
        ranked.sort(key=lambda r: (r[0] is not None, r[0], r[1]), reverse=True)
        recent = [key for _, key, row in ranked if row.get('status', 'active') == 'active'][:5]
        selected = [key for last, key, row in ranked
                    if key in recent or (last and last >= start) or row['name'] in due]
        dossiers = {r['_id']: r for r in self.projects.find({'_id': {'$in': selected}})}
        result = []
        for key in selected:
            row = dossiers.get(key)
            if not row:
                continue
            refs = linked[key]
            valid = 'summary' in row.get('lockedFields', []) or set(row.get('sourceIds', [])) & set(refs)
            recent_ids = sorted((vid for vid in refs if vid in dates and start <= dates[vid] < end),
                                key=dates.get, reverse=True)
            result.append(_card(row) | {'details': row.get('details', ''), 'lockedFields': row.get('lockedFields', []),
                                        'summary': row.get('assistantSummary', '') if valid else '',
                                        'notes': [], 'sourceIds': recent_ids[:12]})
        return result

    def overview(self) -> list[dict]:
        rows = list(self.projects.find({}, {'details': 0}).sort([('assistantAt', -1), ('_id', -1)]))
        return self._views(rows)

    def missing(self) -> list[str]:
        rows = list(self.projects.find({'$or': [{'description': None}, {'details': None}]}, {'name': 1}))
        return [key for key, refs in self._linked(rows).items() if refs] if rows else []

    def detail(self, project_id: str, *, include_sources: bool = True) -> dict:
        row = self._row(project_id)
        card = self._views([row], include_sources=include_sources)[0]
        return card | {'details': row.get('details', ''), 'lockedFields': row.get('lockedFields', []),
                       'revision': row.get('revision', 0)}

    def correct(self, project_id: str, payload: dict) -> dict:
        require(payload.keys() <= {*FIELDS, 'revision', 'unlock'}, '项目档案字段无效')
        revision = payload.get('revision')
        require(type(revision) is int and revision >= 0, '缺少有效的项目档案版本')
        unlock = payload.get('unlock', [])
        require(isinstance(unlock, list) and len(unlock) <= len(FIELDS) and all(k in FIELDS for k in unlock),
                '请指定可交还助理维护的字段')
        changes = checked_profile(payload)
        require(changes or unlock, '没有需要更新的字段')
        require(not changes.keys() & set(unlock), '同一字段不能同时纠正和交还助理')
        if 'description' in changes:
            require(changes['description'], '一句话介绍不能为空')
        row = self._row(project_id)
        conflict = '档案已更新，请重新加载后再修改'
        require(row.get('revision', 0) == revision, conflict, 409)
        locked = (set(row.get('lockedFields', [])) | changes.keys()) - set(unlock)
        update = _stored(changes) | {'lockedFields': sorted(locked), 'profileEditedAt': utcnow()}
        saved = self.projects.update_one(_version(row), {'$set': update, '$inc': {'revision': 1}})
        require(saved.matched_count, conflict, 409)
        return self.detail(project_id)

    def maintain(self, project_id: str, changes: dict, sources: list[str], started) -> None:
        row = self._row(project_id)
        # A simultaneous owner edit invalidates the write. A later pass will read
        # the correction and can still update every field the owner did not lock.
        fresh = {field: changes[field] for field in FIELDS
                 if field in changes and field not in row.get('lockedFields', [])}
        for field in ('description', 'details'):
            if not fresh.get(field):
                fresh.pop(field, None)
        if not fresh:
            return
        fields = _stored(fresh) | {'assistantAt': started}
        if 'summary' in fresh:
            fields['sourceIds'] = sources
        self.projects.update_one(_version(row) | {'assistantAt': {'$not': {'$gte': started}},
                                                  'profileEditedAt': {'$not': {'$gt': started}}},
                                 {'$set': fields, '$inc': {'revision': 1}})
