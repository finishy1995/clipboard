"""Text-only schedule, historical lookup and scoped read tools shared by both reviews."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from typing import Callable

from ..core import require, text_terms
from .assistant_state import checked_updates
from .events import event_details, plan_excerpt
from .google_calendar import document_content
from .profile_updates import TOPICS
from .recommendation_model import contract

FIELDS = {'content': 1, 'source.kind': 1, 'title': 1, 'derived.summary': 1, 'version': 1,
          'capturedAt': 1, 'createdAt': 1, 'revisedAt': 1, 'rootId': 1}
TEXT_ONLY = {'status': 'active', 'source.kind': {'$ne': 'garmin'}}


def _brief(doc: dict, meta: dict) -> dict:
    text = document_content(doc).strip()
    heading = meta.get('title') or doc.get('title') or text.partition('\n')[0].lstrip('# ')
    summary = meta.get('summary') or (doc.get('derived') or {}).get('summary')
    return {'id': doc['_id'], 'source': doc.get('source', {}).get('kind', 'manual'),
            'title': (heading or '附件记录')[:40],
            'text': summary[:120] if summary else text[:50] or '仅附件，暂无文字摘要'}


OUTPUT_RESERVE = 8192
TOOL_RESERVE = 16000
LISTS = ('notes', 'schedule', 'tasks', 'projects', 'projectDetails', 'reviews', 'profileClues', 'profileItems',
         'pending', 'findings')


def encoded_size(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode('utf-8'))


@lru_cache(maxsize=8)
def stage_contract(kind: str, stage: str) -> tuple[int, dict]:
    prompt, schema = contract(kind, stage)
    # Include JSON mode where the entire schema is embedded as a string, and
    # room for provider framing, model name and the workspace envelope.
    size = encoded_size(prompt) + encoded_size(json.dumps(schema, ensure_ascii=False)) + 1024
    return size, schema['properties']


def review_size(packet: dict) -> int:
    fixed, _ = stage_contract(packet['kind'], packet['stage'])
    text = json.dumps(packet, ensure_ascii=False, separators=(',', ':'))
    return fixed + encoded_size(text) + OUTPUT_RESERVE


def finding(plan: dict) -> dict:
    return {k: plan[k] for k in ('summary', 'sourceIds', 'suggestions')}


class ReviewReader:
    kind: str
    period: date
    stages: tuple[str, ...]
    limit: int

    def base(self, stage: str) -> dict:
        return {'kind': self.kind, 'period': self.period.isoformat(), 'now': self.now.isoformat(), 'stage': stage,
                'notes': [], 'projects': [], 'tasks': [], 'profileItems': [], 'schedule': [], 'pending': [],
                'context': []}

    def pending(self, limit: int = 0) -> list[dict]:
        rows = self.db.assistant_questions.find({'status': 'pending'}, {'question': 1}).sort('_id', -1)
        return [{'id': r['_id'], 'question': r['question'][:150]} for r in rows.limit(limit)]

    def _pages(self, packet: dict) -> list[dict]:
        _, fields = stage_contract(packet['kind'], packet['stage'])
        cap = self.limit - (TOOL_RESERVE if 'tools' in fields else 0)
        if review_size(packet) + 64 <= cap:
            return [packet]
        # Pack whole rows, keeping small reference sets alongside primary evidence.
        # Each project stays with its dossier. Never send a profile-only page with no leads.
        keep = {'records': ('projects',), 'progress': ('reviews',), 'brief': ('findings', 'profileItems'),
                'profile': ('profileItems',)}.get(packet['stage'], ())
        keys = [k for k in LISTS if k in packet and k not in keep]
        base = packet | {k: [] for k in keys}
        if review_size(base) + 4096 > cap:
            if packet['stage'] == 'profile':
                # Large topic histories are still available via read_profile.
                packet = packet | {'profileItems': []}
            keys = [k for k in LISTS if k in packet and (k != 'profileItems' or packet['stage'] != 'profile')]
            base = packet | {k: [] for k in keys}
        base_size = review_size(base) + 128
        cards = {r['id']: r for r in packet['projects']} if packet.get('projectDetails') else {}
        pages = []
        size = 0
        for key in keys:
            if key == 'projects' and cards:
                continue
            for row in packet[key]:
                entries = [(key, row)]
                if key == 'projectDetails':
                    entries.append(('projects', cards[row['id']]))
                cost = sum(encoded_size(json.dumps(item, ensure_ascii=False, separators=(',', ':'))) + 1
                           for _, item in entries)
                if not pages or size + cost > cap:
                    pages.append(packet | {k: [] for k in keys})
                    size = base_size
                require(size + cost <= cap, '单条回顾资料超出当前步骤容量')
                for section, item in entries:
                    pages[-1][section].append(item)
                size += cost
        for i, page in enumerate(pages, 1):
            page['batch'] = f'{i}/{len(pages)}'
        require(pages, '回顾资料超出当前步骤容量')
        return pages

    def _append_results(self, packet: dict, results: dict) -> None:
        # Bound follow-ups too. An incomplete read never authorizes a write.
        block = {}
        packet.setdefault('toolResults', []).append(block)
        size = review_size(packet) + 256
        for key, rows in results.items():
            block[key] = []
            for row in rows:
                cost = encoded_size(json.dumps(row, ensure_ascii=False, separators=(',', ':'))) + 1
                if size + cost > self.limit:
                    block['limited'] = True
                    continue
                block[key].append(row)
                size += cost

    def _run_page(self, packet: dict, renew: Callable) -> dict:
        stage = packet['stage']
        _, fields = stage_contract(packet['kind'], stage)
        allowed = fields.get('tools', {}).get('properties', {})
        for turn in range(3):
            packet['final'] = turn == 2 or not allowed or review_size(packet) + 1024 >= self.limit
            require(review_size(packet) <= self.limit, '回顾请求超出当前步骤容量')
            renew()
            output = self.cp.run(packet)
            tools = output.get('tools', {}) if allowed else {}
            require(isinstance(tools, dict), '回顾工具请求无效')
            tools = {k: v for k, v in tools.items() if k in allowed}
            if not packet['final'] and (results := self._tools(packet, tools)):
                self._append_results(packet, results)
                continue
            data = {k: output.get(k, []) if k in fields else [] for k in (
                'suggestions', 'sourceIds', 'projects', 'tasks', 'observations', 'resolved', 'questions')}
            data['summary'] = output.get('summary', '') if 'summary' in fields else ''
            if 'ask_user' in allowed:
                data['questions'] = tools.get('ask_user', [])
            batches = packet.get('toolResults', [])
            read = [r for b in batches for r in b.get('records', []) if r['text'].strip()]
            ids = {v for f in packet.get('findings', []) for v in f['sourceIds']}
            if packet['kind'] == 'week':
                ids.update(self._visible(packet))
                ids.update(r['id'] for r in read)
            profile = packet['profileItems'] + [p for b in batches for p in b.get('profile', [])]
            checked = packet | {'notes': packet['notes'] + [{'id': v} for v in ids], 'profileItems': profile}
            plan = checked_updates(data, checked)
            if 'summary' in fields:
                require(plan['summary'], '缺少回顾摘要')
            daily = packet['kind'] == 'day'
            plan['summary'] = plan['summary'][:300 if daily else 600]
            plan['suggestions'] = [s[:150] for s in plan['suggestions'][:2 if daily else 3]]
            self._check(plan, data, packet, read, tools)
            return plan
        raise AssertionError('回顾未结束')

    def _tools(self, packet: dict, tools: dict) -> dict:
        return self._read(packet, tools)

    def run(self, renew: Callable, *, completed: dict | None = None, save: Callable | None = None) -> dict | None:
        # Each stage starts with fresh context. Only brief findings and their
        # original source IDs cross the boundary, never tool history or raw notes.
        done = dict(completed or {})
        for stage, saved in list(done.items()):
            refs = {v for plan in saved for v in plan['sourceIds']}
            refs.update(v for plan in saved for key in ('observations', 'repairs', 'projects', 'tasks', 'questions')
                        for row in plan.get(key, []) for v in row['sourceIds'])
            if refs and self.db.documents.count_documents(TEXT_ONLY | {'_id': {'$in': list(refs)}}) != len(refs):
                del done[stage]
        plans = []
        for stage in self.stages:
            if stage not in done:
                findings = [finding(p) for p in done.get(self.stages[0], [])] if stage == 'brief' else []
                packet = self.packet(stage=stage, findings=findings)
                meaningful = any(packet.get(k) for k in (*LISTS, 'health', 'context') if k != 'profileItems')
                if stage == 'brief' and plans:
                    meaningful = True
                done[stage] = [self._run_page(page, renew) for page in self._pages(packet)] if meaningful else []
                if save and stage != 'brief':
                    save(done)
            plans.extend(done[stage])
        level = done['brief']
        if not level:
            return None
        while len(level) > 1:
            packet = self.base('merge') | {
                'merge': True, 'findings': [finding(p) for p in level]}
            pages = self._pages(packet)
            require(len(pages) < len(level), '回顾摘要超出合并容量')
            level = [self._run_page(page, renew) for page in pages]
        result = level[0].copy()
        daily = self.kind == 'day'
        for key, field, limit in [('observations', 'key', 12 if daily else 3),
                                  ('questions', 'question', 3 if daily else 2), ('repairs', 'versionId', 3),
                                  ('projects', 'projectId', 100), ('tasks', 'id', 100)]:
            unique = {}
            for plan in plans:
                for row in plan.get(key, []):
                    unique.setdefault(row[field], row)
            result[key] = list(unique.values())[:limit]
        result['resolved'] = list(dict.fromkeys(q for p in plans for q in p['resolved']))
        if not daily:
            result['weeklyReview'] = True
        return result

    def _metadata(self, ids: list[str]) -> dict:
        return {a['_id']: a for a in self.db.document_analysis.find(
            {'_id': {'$in': ids}}, {'title': 1, 'summary': 1, 'automatic': 1})}

    def schedule_for(self, days: list[date], *, months: bool = True) -> list[dict]:
        # Calendar event time survives a postponed personal reminder. A diary
        # and its next-day plan can also have two distinct times for one id.
        dates = {day.isoformat() for day in days}
        broad = {day.strftime('%G-W%V') for day in days}
        if months:
            broad.update(day.strftime('%Y-%m') for day in days)
        ranges = [{key + '.value': {'$gte': day, '$lte': day + 'T23:59'}}
                  for day in dates for key in ('targetTime', 'eventTime', 'planTime')]
        rows = list(self.db.document_target_times.aggregate([
            {'$match': {'$or': [{'targetTime.value': {'$in': sorted(broad)}}, *ranges]}},
            {'$lookup': {'from': 'documents', 'localField': '_id', 'foreignField': '_id', 'as': 'document'}},
            {'$unwind': '$document'},
            {'$match': {'document.status': 'active', 'document.source.kind': {'$ne': 'garmin'}}},
            {'$project': {'targetTime': 1, 'eventTime': 1, 'planTime': 1, 'event': 1,
                          **{f'document.{key}': 1 for key in FIELDS}}},
        ]))
        details = event_details(rows)
        info = self._metadata([r['_id'] for r in rows])
        result = []
        for row in rows:
            vid, doc = row['_id'], row['document']
            item = _brief(doc, info.get(vid, {}))
            calendar = item['source'] == 'google_calendar'
            if calendar and document_content(doc).startswith('已取消：'):
                continue
            if details.get(vid, {}).get('eventKind') == 'original':
                continue
            if calendar and (event := row.get('eventTime')) and event['value'][:10] in dates:
                result.append(item | {'kind': 'calendar', 'target': event['value']})
            if target := row.get('targetTime'):
                value = target['value']
                if value[:10] in dates or value in broad:
                    kind = ('reminder' if row.get('eventTime') else 'calendar') if calendar else 'goal'
                    result.append(item | {'kind': kind, 'target': value})
            if (plan := row.get('planTime')) and plan['value'][:10] in dates:
                if text := plan_excerpt(document_content(doc)):
                    result.append(item | {'kind': 'plan', 'target': plan['value'], 'text': text[:50]})
        return sorted(result, key=lambda row: (row['target'], row['id']))

    def _search(self, term: str) -> list[dict]:
        pattern = {'$regex': re.escape(term), '$options': 'i'}
        query = {'$or': [{'content': pattern}, {'title': pattern}]}
        try:
            start = datetime.combine(date.fromisoformat(term), time.min, self.zone)
            query = {'capturedAt': {'$gte': start, '$lt': start + timedelta(days=1)}}
        except ValueError:
            pass
        hits = list(self.db.documents.find(query | TEXT_ONLY, FIELDS).sort('revisedAt', -1).limit(6))
        info = self._metadata([d['_id'] for d in hits])
        return [_brief(d, info.get(d['_id'], {})) | {'capturedAt': d['capturedAt'].astimezone(self.zone).isoformat()}
                for d in hits]

    def _read(self, packet: dict, tools: dict, extra_ids: set[str] | None = None) -> dict:
        results = {}
        visible = {r['id'] for r in packet['notes'] + packet['schedule']} | (extra_ids or set())
        for previous in packet.get('toolResults', []):
            for group in ('records', 'matches'):
                visible.update(r['id'] for r in previous.get(group, []))
            for task in previous.get('tasks', []):
                visible.update(task['sourceIds'])
        reads = tools.get('read_records', [])
        require(isinstance(reads, list) and len(reads) <= 6, '回顾查阅记录数量无效')
        if reads:
            results['records'] = []
        for read in reads:
            require(isinstance(read, dict) and isinstance(read.get('id'), str) and read['id'] in visible
                    and type(read.get('offset')) is int and read['offset'] >= 0, '回顾查阅超出本次记录范围')
            doc = self.db.documents.find_one(TEXT_ONLY | {'_id': read['id']}, FIELDS)
            if doc:
                text, start = document_content(doc), read['offset']
                end = start + 4000
                results['records'].append({'id': read['id'], 'text': text[start:end],
                                           'offset': start, 'more': end < len(text)})
        terms = text_terms(tools.get('search_records', []), '历史检索词')
        require(len(terms) <= 3 and all(len(t) <= 30 for t in terms), '回顾历史检索词过多或过长')
        if terms:
            results['matches'] = [row for term in terms for row in self._search(term)]
        projects = text_terms(tools.get('read_projects', []), '项目 ID')
        require(len(projects) <= 3 and set(projects) <= {p['id'] for p in packet['projects']}, '回顾查阅了未知项目')
        for key in projects:
            detail = self.cp.state.projects.detail(key, include_sources=False)
            results.setdefault('projects', []).append({k: detail[k] for k in ('id', 'name', 'summary', 'details')})
        tasks = text_terms(tools.get('read_tasks', []), '事项 ID')
        require(len(tasks) <= 8 and set(tasks) <= {t['id'] for t in packet['tasks']}, '回顾查阅了未知事项')
        for key in tasks:
            task = self.tasks[key]
            results.setdefault('tasks', []).append({'id': key, 'reason': task['reason'],
                                                    'sourceIds': [s['versionId'] for s in task['sources']]})
        topics = text_terms(tools.get('read_profile', []), '画像主题')
        require(len(topics) <= 2 and set(topics) <= set(TOPICS), '回顾查阅了未知画像主题')
        if topics:
            results['profile'] = [p for p in self.profiles if p['topic'] in topics][:12]
        return results
