"""Weekly handoff from daily reports, project files and private note-level leads."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import cached_property
from itertools import batched
from typing import TYPE_CHECKING

from ..core import iso, require
from .project_profiles import version_projects
from .review_reader import TEXT_ONLY, ReviewReader

if TYPE_CHECKING:
    from .copilot import Copilot

WEEK_BYTES = 200_000
PERSONAL = {'status': 'active', 'source.kind': {'$in': ['manual', 'api']}}


def _visible(packet: dict) -> set[str]:
    return {vid for key in ('reviews', 'profileClues', 'projectDetails', 'tasks')
            for row in packet.get(key, []) for vid in row.get('sourceIds', [])}


def _cards(details: list[dict]) -> list[dict]:
    return [{k: row[k] for k in ('id', 'name', 'status', 'description', 'aliases')} for row in details]


class WeeklyReview(ReviewReader):
    kind = 'week'
    stages = ('progress', 'profile', 'brief')
    _visible = staticmethod(_visible)

    def __init__(self, copilot: Copilot, monday: date, now: datetime):
        self.cp, self.db, self.zone = copilot, copilot.db, copilot.zone
        self.period, self.limit = monday, WEEK_BYTES
        self.monday, self.now = monday, now.astimezone(self.zone)
        self.start = datetime.combine(monday, time.min, self.zone)
        self.end = self.start + timedelta(days=7)
        self.bounds = {'$gte': self.start, '$lt': self.end}

    @cached_property
    def profiles(self) -> list[dict]:
        return self.cp.state.feedback.learning.context(review=True)

    @cached_property
    def tasks(self) -> dict:
        rows = self.cp.state.task_list(unfinished=True, week=self.bounds)
        return {t['id']: t | {'sourceIds': [s['versionId'] for s in t['sources']]} for t in rows}

    def _reviews(self, requests: list[dict]) -> list[dict]:
        if not requests:
            return []
        rows = list(self.db.assistant_reviews.find({'$or': requests}).sort('date', 1))
        ids = {v for row in rows for v in row.get('sourceIds', [])}
        valid = set(self.db.documents.distinct('_id', TEXT_ONLY | {'_id': {'$in': list(ids)}}))
        for item in self.db.profile_items.find({'protected': True}, {'sourceIds': 1, 'priorSourceIds': 1}):
            valid.difference_update(item.get('sourceIds', []), item.get('priorSourceIds', []))
        return [{'kind': r['kind'], 'date': r['date'], 'summary': r['summary'],
                 'suggestions': r.get('suggestions', []), 'sourceIds': r.get('sourceIds', [])}
                for r in rows if set(r.get('sourceIds', [])) <= valid]

    def _clues(self) -> list[dict]:
        # Match the week of the note/revision or backfill, not the worker's execution date.
        query = PERSONAL | {'$or': [{'revisedAt': self.bounds}, {'createdAt': self.bounds}]}
        fields = {'revisedAt': 1}
        result = []
        for group in batched(self.db.documents.find(query, fields).sort([('revisedAt', 1), ('_id', 1)]), 256):
            ids = [d['_id'] for d in group]
            meta = {r['_id']: r['profileClues'] for r in self.db.document_analysis.find(
                {'_id': {'$in': ids}, 'profileClues.0': {'$exists': True}}, {'profileClues': 1})}
            for doc in group:
                for clue in meta.get(doc['_id'], []):
                    if clue.get('sourceIds') == [doc['_id']]:
                        result.append(clue | {'date': doc['revisedAt'].astimezone(self.zone).date().isoformat()})
        return result

    def packet(self, *, stage: str = 'progress', findings: list[dict] | None = None) -> dict:
        data = self.base(stage)
        if stage == 'profile':
            clues = self._clues()
            topics = {c['topic'] for c in clues}
            if topics:
                topics.update(('preference', 'focus'))
                data['profileItems'] = [p for p in self.profiles if p['topic'] in topics]
            return data | {'profileClues': clues}
        if stage == 'brief':
            schedule = self.schedule_for([self.end.date() + timedelta(days=i) for i in range(7)], months=False)
            links = version_projects(self.db, [s['id'] for s in schedule])
            for row in schedule:
                if names := links.get(row['id']):
                    row['projects'] = names
            return data | {'nextWeek': self.end.date().isoformat(), 'schedule': schedule,
                           'findings': findings or [], 'pending': self.pending()}
        days = [(self.monday + timedelta(days=i)).isoformat() for i in range(7)]
        previous = (self.monday - timedelta(days=7)).isoformat()
        reviews = self._reviews([{'kind': 'day', 'date': {'$in': days}}, {'kind': 'week', 'date': previous}])
        present = {row['date'] for row in reviews if row['kind'] == 'day'}
        # Resolve only the IDs of linked deadlines. No calendar content in the progress pass.
        upcoming = {'$gte': self.end.date().isoformat(), '$lt': (self.end.date() + timedelta(days=7)).isoformat()}
        targets = self.db.document_target_times.distinct('_id', {'$or': [
            {'targetTime.value': upcoming}, {'targetTime.value': self.end.strftime('%G-W%V')}]})
        ids = self.db.documents.distinct('_id', PERSONAL | {'_id': {'$in': targets}})
        due = {name for names in version_projects(self.db, ids).values() for name in names}
        activity = {}
        tasks = []
        for task in self.tasks.values():
            if task['project'] and task['updatedAt'] < self.end and not task['weekly']:
                activity[task['project']] = max(activity.get(task['project'], task['updatedAt']), task['updatedAt'])
            tasks.append({k: task[k] for k in ('id', 'title', 'project', 'status', 'sourceIds', 'manual')} |
                         {'reason': task['reason'][:120], 'updatedAt': iso(task['updatedAt'])})
        details = self.cp.state.projects.weekly(self.start, self.end, due, activity)
        return data | {'reviews': reviews, 'missingDays': [d for d in days if d not in present],
                       'projects': _cards(details), 'projectDetails': details, 'tasks': tasks}

    def _tools(self, packet: dict, tools: dict) -> dict:
        requests = tools.get('read_reviews', [])
        require(isinstance(requests, list) and len(requests) <= 4, '每周查阅回顾数量无效')
        dates = []
        for row in requests:
            require(isinstance(row, dict) and row.get('kind') in ('day', 'week')
                    and isinstance(row.get('date'), str), '回顾类型或日期无效')
            try:
                day = date.fromisoformat(row['date'])
            except ValueError:
                require(False, '回顾日期无效')
            require(day < self.monday and (row['kind'] == 'day' or day.weekday() == 0), '请指定更早的回顾日期')
            dates.append({'kind': row['kind'], 'date': day.isoformat()})
        visible = _visible(packet)
        for batch in packet.get('toolResults', []):
            visible.update(v for review in batch.get('reviews', []) for v in review['sourceIds'])
        result = self._read(packet, tools, visible)
        if dates:
            result['reviews'] = self._reviews(dates)
        return result

    def _observations(self, proposals: list[dict], output: dict, packet: dict, read: list[dict]) -> list[dict]:
        if not proposals or any(b.get('limited') for b in packet.get('toolResults', [])):
            return []
        raw = {r['key']: r for r in output.get('observations', []) if isinstance(r, dict)
               and isinstance(r.get('key'), str)}
        leads = {vid for clue in packet['profileClues'] for vid in clue['sourceIds']}
        searched = any('matches' in batch for batch in packet.get('toolResults', []))
        docs = {d['_id']: d for d in self.db.documents.find(
            PERSONAL | {'_id': {'$in': [r['id'] for r in read]}, 'revisedAt': {'$lt': self.end}},
            {'rootId': 1, 'content': 1, 'revisedAt': 1})}
        accepted = []
        for item in proposals:
            entry, ids = raw[item['key']], item['sourceIds']
            quotes, basis = entry.get('quotes'), entry.get('basis')
            if (not leads.intersection(ids) or not set(ids) <= docs.keys() or entry.get('sourceIds') != ids
                    or not isinstance(quotes, list) or len(quotes) != len(ids)):
                continue
            if not all(isinstance(q, str) and q.strip() and len(q) <= 400 and q in docs[v]['content']
                       and any(r['id'] == v and q in r['text'] for r in read) for v, q in zip(ids, quotes)):
                continue
            dates = [docs[v]['revisedAt'].astimezone(self.zone) for v in ids]
            if basis == 'explicit':
                if quotes != [item['value']]:
                    continue
            elif basis in ('recent', 'inferred'):
                roots = {docs[v]['rootId'] for v in ids}
                texts = {''.join(docs[v]['content'].casefold().split()) for v in ids}
                excerpts = {''.join(q.casefold().split()) for q in quotes}
                if min(len(roots), len(texts), len(excerpts)) != len(ids):
                    continue
                if basis == 'recent' and (item['topic'] != 'focus' or len(ids) < 2):
                    continue
                if basis == 'inferred' and (not searched or len(ids) < 3 or len({d.isocalendar()[:2] for d in dates}) < 2):
                    continue
            else:
                continue
            accepted.append(item | {'basis': basis, 'firstObservedAt': min(dates), 'lastObservedAt': max(dates),
                                    'evidenceCount': len(ids), 'period': packet['period']})
        return accepted[:3]

    def _check(self, result: dict, data: dict, packet: dict, read: list[dict], tools: dict) -> None:
        if packet['stage'] == 'profile':
            result['observations'] = self._observations(result['observations'], data, packet, read)
        if packet['stage'] != 'progress' or not (result['tasks'] or result['projects']):
            return
        ids = {r['id'] for r in read}
        # No relabeling or new tasks. Dossiers and status changes require current-week text.
        direct = set(self.db.documents.distinct('_id', PERSONAL | {'_id': {'$in': list(ids)},
                                                                  'revisedAt': self.bounds}))
        links = version_projects(self.db, list(direct))
        result['projects'] = [row for row in result['projects'] if row['projectId'] and
                              all(row['name'] in links.get(v, []) for v in row['sourceIds'])]
        result['tasks'] = [row for row in result['tasks'] if (old := self.tasks.get(row['id']))
                           and not old['manual'] and row['status'] != old['status']
                           and old['title'] == row['title'] and old['project'] == row['project']
                           and set(row['sourceIds']) <= direct]
        return result
