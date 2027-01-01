"""A text-only daily briefing. The catalog, tools and writes all use active version IDs."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import cached_property
from itertools import batched
from math import isfinite
from typing import TYPE_CHECKING

from ..core import ApiError, require, text_field, text_terms
from .project_profiles import version_projects
from .review_reader import FIELDS, TEXT_ONLY, ReviewReader, _brief

if TYPE_CHECKING:
    from .copilot import Copilot

DAY_BYTES = 160_000
MAX_REPAIRS = 3


class DailyReview(ReviewReader):
    kind = 'day'
    stages = ('records', 'brief')

    def __init__(self, copilot: Copilot, day: date, now: datetime):
        self.cp, self.db, self.zone = copilot, copilot.db, copilot.zone
        self.period, self.limit = day, DAY_BYTES
        self.day, self.now = day, now.astimezone(self.zone)
        self.tomorrow = day + timedelta(days=1)
        start = datetime.combine(day, time.min, self.zone)
        self.bounds = {'$gte': start, '$lt': start + timedelta(days=1)}

    @cached_property
    def profiles(self) -> list[dict]:
        return self.cp.state.feedback.learning.context()

    @cached_property
    def tasks(self) -> dict:
        return {t['id']: t for t in self.cp.state.task_list(unfinished=True)}

    def documents(self) -> list[dict]:
        query = {'status': 'active', 'source.kind': {'$nin': ['google_calendar', 'garmin']},
                 '$or': [{key: self.bounds} for key in ('capturedAt', 'revisedAt', 'createdAt')]}
        return list(self.db.documents.find(query, {'_id': 1}).sort([('revisedAt', 1), ('_id', 1)]))

    def _notes(self, documents: list[dict]) -> list[dict]:
        notes = []
        for group in batched(documents, 256):
            ids = [d['_id'] for d in group]
            query = {'_id': {'$in': ids}}
            docs = {d['_id']: d for d in self.db.documents.find(query | TEXT_ONLY, FIELDS)}
            meta = self._metadata(ids)
            targets = {r['_id']: r for r in self.db.document_target_times.find(query, {'targetTime': 1})}
            for vid in ids:
                if not (doc := docs.get(vid)):
                    continue
                info = meta.get(vid, {})
                note = _brief(doc, info)
                captured = doc['capturedAt'].astimezone(self.zone)
                note.update(capturedAt=captured.isoformat(), analyzed=bool(info.get('automatic')))
                if doc.get('version', 1) > 1:
                    note.update(edited=True, revisedAt=doc['revisedAt'].astimezone(self.zone).isoformat())
                elif captured.date() != self.day:
                    note['backfilled'] = True
                if target := targets.get(vid, {}).get('targetTime'):
                    note['target'] = target['value']
                notes.append(note)
        return notes

    def _projects(self, records: list[dict]) -> list[dict]:
        labels = version_projects(self.db, [r['id'] for r in records])
        names = set()
        for row in records:
            if linked := labels.get(row['id']):
                row['projects'] = linked
                names.update(linked)
        # An API note may arrive before indexing. Include a named project for
        # context without assigning it or undoing an explicit empty membership.
        unclassified = '\n'.join(row['title'] + '\n' + row['text'] for row in records
                                 if row['id'] not in labels).casefold()
        if unclassified:
            for project in self.cp.state.projects.directory():
                if any(len(term) >= 2 and term.casefold() in unclassified
                       for term in [project['name'], *project['aliases']]):
                    names.add(project['name'])
        # Also catch today's activity on older records and project files.
        labels_today = self.db.assistant_labels.distinct('_id', {'updatedAt': self.bounds})
        marked = self.db.project_entries.distinct('versionId', {'createdAt': self.bounds})
        if labels_today or marked:
            active = self.db.documents.distinct('_id', TEXT_ONLY | {'_id': {'$in': labels_today + marked}})
            for linked in version_projects(self.db, active).values():
                names.update(linked)
        names.update(self.db.assistant_tasks.distinct('project', {'updatedAt': self.bounds}))
        names.update(self.db.review_projects.distinct('name', {'$or': [
            {key: self.bounds} for key in ('createdAt', 'profileEditedAt', 'assistantAt')]}))
        return self.cp.state.projects.briefs(names)

    def _health(self) -> dict:
        fields = ('steps', 'distanceMeters', 'activeKilocalories', 'avgStress', 'bodyBatteryMax', 'bodyBatteryMin')
        row = self.db.health_daily.find_one({'source': 'garmin', 'date': self.day.isoformat()},
                                            {k: 1 for k in (*fields, 'sleep.durationMinutes')}) or {}
        values = {k: row.get(k) for k in fields}
        values['sleepMinutes'] = (row.get('sleep') or {}).get('durationMinutes')
        return {k: round(v, 1) for k, v in values.items() if type(v) in (int, float) and isfinite(v) and v >= 0}

    def packet(self, documents: list[dict] | None = None, *, stage: str = 'records',
               findings: list[dict] | None = None) -> dict:
        data = self.base(stage)
        if stage == 'records':
            notes = self._notes(documents if documents is not None else self.documents())
            data.update(notes=notes, projects=self._projects(notes))
            return data
        schedule = self.schedule_for([self.day, self.tomorrow])
        links = version_projects(self.db, [row['id'] for row in schedule])
        for row in schedule:
            if names := links.get(row['id']):
                row['projects'] = names
        profile = [p for p in self.profiles if p['protected'] or p['topic'] in ('identity', 'goal', 'preference')]
        tasks = [{k: t[k] for k in ('id', 'title', 'project', 'status')} | {'reason': t['reason'][:100]}
                 for t in self.tasks.values()]
        return data | {'tomorrow': self.tomorrow.isoformat(), 'findings': findings or [], 'schedule': schedule,
                       'tasks': tasks, 'pending': self.pending(30), 'health': self._health(),
                       'profileItems': profile[:8], 'context': self.cp.review_hints(self.day - timedelta(days=1))}

    def _repairs(self, tools: dict, packet: dict) -> list[dict]:
        # A short catalog entry alone can never authorize a reanalysis.
        notes = {n['id']: n for n in packet['notes'] if n.get('analyzed') and n['source'] in ('manual', 'api')}
        visible = {r['id'] for r in packet['notes'] + packet['schedule']}
        read = [r for batch in packet.get('toolResults', []) for r in batch.get('records', [])]
        requests = {}
        rows = tools.get('request_reanalysis', [])
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            try:
                vid = text_field(row.get('versionId'), '记录版本', 200, required=True)
                reason = text_field(row.get('reason'), '重整理由', 300, required=True)
                quote = text_field(row.get('quote'), '原文', 200, required=True)
                refs = text_terms(row.get('sourceIds'), '重整依据')
            except ApiError:
                continue
            field = row.get('field')
            if (vid not in notes or vid not in refs or len(refs) > 4 or not set(refs) <= visible
                    or field not in ('project', 'targetTime', 'task', 'summary', 'aliases')
                    or (field in ('summary', 'aliases') and len(refs) < 2)
                    or (field == 'targetTime' and notes[vid].get('target'))
                    or (field == 'project' and not notes[vid].get('projects'))
                    or not any(r['id'] == vid and quote in r['text'] for r in read)):
                continue
            requests.setdefault(vid, {'versionId': vid, 'field': field, 'sourceIds': refs,
                                      'reason': reason, 'quote': quote})
            if len(requests) == MAX_REPAIRS:
                break
        return list(requests.values())

    def _facts(self, observations: list[dict], notes: list[dict]) -> list[dict]:
        # Even a faithful summary can turn an inference into an apparent fact.
        # Only an exact passage from the day's own text may be learned here.
        allowed = {n['id'] for n in notes if n.get('source') in ('manual', 'api')}
        facts = []
        for item in observations:
            refs = item['sourceIds']
            if item['topic'] == 'preference' or len(refs) != 1 or refs[0] not in allowed:
                continue
            doc = self.db.documents.find_one({'_id': refs[0], 'status': 'active'}, {'content': 1})
            if doc and item['value'] in doc.get('content', ''):
                facts.append(item)
        return facts

    def _check(self, plan: dict, data: dict, packet: dict, read: list[dict], tools: dict) -> None:
        if packet['stage'] == 'records':
            plan['observations'] = self._facts(plan['observations'], packet['notes'])
            plan['repairs'] = self._repairs(tools, packet)
