"""Recheck one evidenced omission using text, with no access to the image or rewrite pipeline."""
from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from ..core import text_field, text_terms
from .assistant_state import checked_updates
from .daily_review import MAX_REPAIRS
from .review_reader import FIELDS, TEXT_ONLY
from .evidence import excerpt
from .google_calendar import document_content
from .project_profiles import membership, project_names
from .target_time import parse_target_time

if TYPE_CHECKING:
    from .copilot import Copilot


class DailyRepair:
    def __init__(self, cp: Copilot, job: dict):
        self.cp, self.db = cp, cp.db
        self.job, self.request = job, job['request']
        self.vid, self.field = self.request['versionId'], self.request['field']

    def reserve(self, now: datetime) -> bool:
        # Catch-up jobs for multiple dates share one atomic execution-day limit.
        # Reclaiming a lease for this same request must not spend another slot.
        jobs = self.db.document_recommendations
        day = now.astimezone(self.cp.zone).date().isoformat()
        key = {'_id': 'repair-limit:' + day}
        jobs.update_one(key, {'$setOnInsert': {'kind': 'repair-limit', 'key': day, 'requests': []}}, upsert=True)
        request = self.job['_id']
        return bool(jobs.update_one(key | {'$or': [{'requests': request},
                                                     {f'requests.{MAX_REPAIRS - 1}': {'$exists': False}}]},
                                    {'$addToSet': {'requests': request}}).matched_count)

    def _evidence(self) -> dict | None:
        vid = self.vid
        ids = self.request['sourceIds']
        docs = {d['_id']: d for d in self.db.documents.find(TEXT_ONLY | {'_id': {'$in': ids}}, FIELDS)}
        if len(docs) != len(ids) or vid not in docs or self.request['quote'] not in document_content(docs[vid]):
            return None
        root = docs[vid]['rootId']
        meta = self.db.document_analysis.find_one(
            {'_id': vid, 'automatic': True, 'feedbackIds': {'$exists': False}},
            {'title': 1, 'summary': 1, 'aliases': 1, 'updatedAt': 1})
        if not meta or meta['updatedAt'] > self.job['startedAt']:
            return None
        if self.db.assistant_labels.find_one({'rootId': root, 'manual': True}, {'_id': 1}):
            return None
        label = self.db.assistant_labels.find_one({'_id': vid}) or {}
        target = self.db.document_target_times.find_one({'_id': vid})
        if label.get('manual') or (target and target.get('postponed')):
            return None
        if self.field == 'targetTime' and target and (target.get('targetTime') or not target.get('automatic')):
            return None
        if self.field == 'project' and (not project_names(label) or self.db.project_entries.find_one(
                {'versionId': vid}, {'_id': 1})):
            return None
        if self.db.assistant_tasks.find_one({'sourceIds': vid, 'manual': True}, {'_id': 1}):
            return None
        return {'docs': docs, 'meta': meta, 'projects': project_names(label)}

    def packet(self, now: datetime) -> dict | None:
        evidence = self._evidence()
        if not evidence:
            return None
        docs, meta = evidence['docs'], evidence['meta']
        doc = docs[self.vid]
        note = {'id': self.vid, 'capturedAt': doc['capturedAt'].astimezone(self.cp.zone).isoformat(),
                'text': excerpt(document_content(doc), 16000, [self.request['quote']]),
                **membership(evidence['projects'])}
        repair = self.request | {'previous': {k: meta[k] for k in ('title', 'summary', 'aliases') if k in meta},
                                 'evidence': [{'id': k, 'text': document_content(d)[:1500]}
                                              for k, d in docs.items() if k != self.vid]}
        directory = self.cp.state.projects.directory() if self.field == 'project' else []
        tasks = []
        if self.field == 'task':
            tasks = [{'id': t['_id'], **{k: t[k] for k in ('title', 'project', 'status', 'reason')}}
                     for t in self.db.assistant_tasks.find({'sourceIds': self.vid})]
        return {'kind': 'note', 'repair': repair, 'recommend': False, 'now': now.astimezone(self.cp.zone).isoformat(),
                'notes': [note], 'tasks': tasks, 'pending': [], 'projects': directory,
                'profileItems': [], 'schedule': [], 'context': []}

    def check(self, output: dict, packet: dict) -> dict:
        if output.get('sourceIds') != [self.vid]:
            return {}
        if self.field == 'targetTime':
            target = parse_target_time(output['targetTime'])
            return {'targetTime': target} if target else {}
        if self.field == 'aliases':
            aliases = text_terms(output['analysis']['aliases'], '别名')
            return {'aliases': aliases} if aliases else {}
        if self.field == 'summary':
            summary = text_field(output.get('summary'), '摘要', 120, required=True)
            title = text_field(output['analysis'].get('title'), '短标题', 40, required=True)
            return {'summary': summary, 'title': title}
        if self.field == 'project':
            # Only move the association to known names. A repair cannot change
            # other projects' profiles, invent new ones, or clear all memberships.
            known = {row['name'] for row in packet.get('projectDetails', [])}
            names = []
            for row in output['projects']:
                if row.get('sourceIds') != [self.vid] or row['name'] not in known:
                    return {}
                names.append(row['name'])
            return membership(list(dict.fromkeys(names))) if names else {}
        if self.field == 'task':
            updates = checked_updates(output | {'projects': [], 'questions': [], 'resolved': [],
                                                'observations': []}, packet)
            new = [t for t in updates['tasks'] if not t['id'] and t['sourceIds'] == [self.vid]
                   and t['status'] in ('open', 'waiting')]
            return {'task': new[0]} if len(new) == 1 else {}
        return {}

    def apply(self, plan: dict) -> str:
        if not plan:
            return 'skipped'
        evidence = self._evidence()
        if not evidence:
            return 'stale'
        key = {'_id': self.vid}
        started = self.job['startedAt']
        if self.field == 'targetTime':
            times = self.db.document_target_times
            # Fill only a previously empty automatic result, never a manual clearing.
            times.update_one(key, {'$setOnInsert': {'automatic': True, 'targetTime': None}}, upsert=True)
            result = times.update_one(key | {'automatic': True, 'targetTime': None, 'postponed': {'$ne': True}},
                                      {'$set': plan})
        elif self.field == 'project':
            result = self.db.assistant_labels.update_one(
                key | {'manual': {'$ne': True}, 'updatedAt': {'$not': {'$gt': started}}},
                {'$set': plan | {'updatedAt': started}})
        elif self.field == 'task':
            self.cp.state._apply_task(plan['task'], started, insert_only=True)
            return 'completed'
        else:
            meta = evidence['meta']
            if self.field == 'aliases':
                aliases = list(dict.fromkeys(meta.get('aliases', []) + plan['aliases']))
                plan = {'aliases': aliases[:50]}
            result = self.db.document_analysis.update_one(
                key | {'automatic': True, 'updatedAt': meta['updatedAt'], 'feedbackIds': {'$exists': False}},
                {'$set': plan | {'updatedAt': started}})
        return 'completed' if result.matched_count else 'stale'
