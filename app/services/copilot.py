"""Assistant context, read-only search tools and owner-specific conversations."""
from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from itertools import groupby
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, check_idempotency_key, iso, new_id, require, text_field, text_terms, utcnow
from .assistant_state import AssistantState
from .documents import DocumentService
from .evidence import with_sources
from .google_calendar import document_content
from .llm_usage import ModelUsage
from .memory_providers import AtlasMemory, RemoteError, recall_context
from .profile_updates import proposals
from .project_profiles import membership, version_projects
from .recommendation_model import RecommendationModel
from .reviews import KINDS


def _excerpt(value: str, size: int, terms: list[str]) -> str:
    if len(value) <= size:
        return value
    for term in terms:
        offset = value.casefold().find(term.casefold())
        if offset >= 0:
            start = max(0, offset - size // 3)
            return ('…' if start else '') + value[start:start + size] + '…'
    return value[:size // 2] + '…' + value[-size // 2:]


def _historical_lookup(question: str) -> bool:
    return bool(re.search(r'原文|原话|哪条|以前|当时|之前|历史|过去|曾经|'
                          r'(?:找|搜|查阅).{0,15}(?:笔记|记录|记忆)|\b(?:search|original|previously)\b',
                          question, re.I))


class Copilot:
    def __init__(self, db: Database, settings: Settings, documents: DocumentService, state: AssistantState):
        self.db, self.settings, self.documents, self.state = db, settings, documents, state
        self.zone = ZoneInfo(settings.timezone)
        self.aae = AtlasMemory(settings)
        self.usage = ModelUsage(db, self.zone)
        self.model = RecommendationModel(settings.openai_api_key, settings.max_content_bytes, self.usage)
        self.memory_backoff = 0.
        self.messages: dict[str, dict] = {}
        self.message_lock = Lock()
        self.ask_lock = Lock()

    @staticmethod
    def _selection(packet: dict) -> dict:
        kind = packet['kind']
        limit = {'note': 3, 'answer': 3, 'ask': 5, 'day': 8, 'week': 8, 'project': 1}[kind]
        request = {key: packet[key] for key in ('kind', 'now', 'projects', 'period', 'question', 'feedback')
                   if key in packet}
        request.update(selectProjects=True, projectLimit=min(limit, len(packet['projects'])), notes=[])
        if kind == 'ask':
            request['history'] = [{'question': turn['question'], 'answer': turn['answer'][:300]}
                                  for turn in packet['history'][-3:]]
            request['tasks'] = [task | {'reason': ''} for task in packet['tasks']
                                if task['project'] and task['status'] in ('open', 'waiting')][:15]
        elif kind == 'project':
            request['context'] = packet['context']
        else:
            size = 1000 if kind in ('note', 'answer') else 120
            for note in packet['notes']:
                request['notes'].append({key: _excerpt(value, size, []) if key in ('text', 'imageText') else value
                                         for key, value in note.items()})
        return request

    def _read_projects(self, packet: dict, request: dict, args: dict) -> None:
        ids = args.get('projectIds') if isinstance(args, dict) else None
        directory = {row['id'] for row in request['projects']}
        if (not isinstance(ids, list) or set(args) != {'projectIds'}
                or any(not isinstance(key, str) or key not in directory for key in ids)
                or len(set(ids)) > request['projectLimit']):
            raise RemoteError('助理请求的项目不在本次目录内或超出数量限制')
        if packet['kind'] == 'project' and ids != [packet['projectId']]:
            raise RemoteError('助理未选择需要补充档案的项目')
        details = []
        hidden = set()
        if packet['kind'] == 'ask' and not _historical_lookup(packet['question']):
            hidden = set(self.db.profile_items.distinct('sourceIds', {'protected': True}))
            hidden.update(self.db.profile_items.distinct('priorSourceIds', {'protected': True}))
        for key in dict.fromkeys(ids):
            project = self.state.projects.detail(key)
            project.pop('revision')
            limit = 8 if packet['kind'] in ('ask', 'project') else 4
            sources = [s['versionId'] for s in project.pop('sources') if s['versionId'] not in hidden][:limit]
            notes = self._notes(sources, max_size=500)
            marks = self.db.project_entries.find({'projectId': key, 'versionId': {'$in': sources}}).sort(
                'createdAt', -1).limit(6)
            for mark in marks:
                if any(n['id'] == mark['versionId'] for n in notes):
                    packet['context'].append(
                        f"用户项目标记 {mark['projectName']} {KINDS[mark['kind']]}（{mark['versionId']}）"
                        f" 依据 {mark['reason'][:300]} 后续 {mark['nextStep'][:300]}")
            if packet['kind'] == 'project':
                # Only this maintenance job may use linked records as its primary evidence.
                packet['notes'], notes = notes, []
            details.append(project | {'notes': notes})
        packet['projectDetails'] = details

    def _invoke(self, packet: dict) -> dict:
        result = self.aae.invoke(packet | {'includeUsage': True})
        if not isinstance(result, dict):
            raise RemoteError('AAE 助理返回的结果格式无效')
        receipts = result.pop('_usage', None)
        if isinstance(receipts, list) and 1 <= len(receipts) <= 2:
            for receipt in receipts:
                self.usage.record(receipt if isinstance(receipt, dict) else {}, workspace=True)
        else:
            # Legacy workspaces do not report usage. Record one known invocation only.
            self.usage.record({}, workspace=True)
        return result

    def run(self, packet: dict) -> dict:
        workspace = self.settings.aae_workspace_id
        call = None
        # Subsequent literal searches in the same turn reuse the checked tool result.
        if packet.get('projects') and 'projectDetails' not in packet:
            request = self._selection(packet)
            if workspace:
                args = self._invoke(request)
            else:
                args, call = self.model.select_projects(request)
            self._read_projects(packet, request, args)
        if workspace:
            return self._invoke(packet)
        return self.model.run(packet, call) if call else self.model.run(packet)

    def recall(self, query: str, exclude: str = '') -> tuple[list[str], list[str]]:
        if monotonic() >= self.memory_backoff:
            try:
                return recall_context(self.db, self.aae, query, exclude)
            except RemoteError:
                # A not-yet-provisioned Memory runtime must not block local tools or model calls.
                self.memory_backoff = monotonic() + 180
        return [], []

    def _notes(self, ids: list[str], terms: list[str] | None = None, *, max_size: int = 3000) -> list[dict]:
        if not ids:
            return []
        ids = list(dict.fromkeys(ids))
        query = {'_id': {'$in': ids}}
        docs = {d['_id']: d for d in self.db.documents.find(
            query | {'status': 'active', 'source.kind': {'$ne': 'garmin'}},
            {'content': 1, 'capturedAt': 1, 'source.kind': 1})}
        analysis = {a['_id']: a for a in self.db.document_analysis.find(query)}
        labels = version_projects(self.db, ids)
        targets = {a['_id']: a['targetTime']['value'] for a in self.db.document_target_times.find(query)
                   if a.get('targetTime')}
        notes = []
        size = max(200, min(max_size, 36000 // len(ids)))
        for vid in ids:
            if not (doc := docs.get(vid)):
                continue
            meta = analysis.get(vid, {})
            note = {'id': vid, 'text': _excerpt(document_content(doc), size, terms or []),
                    'capturedAt': doc['capturedAt'].astimezone(self.zone).isoformat()}
            ocr = '\n'.join(field for im in meta.get('images', [])
                            for field in (im.get('ocrText'), im.get('description')) if field)
            if ocr:
                note['imageText'] = _excerpt(ocr, size, terms or [])
            if meta.get('description'):
                note['description'] = _excerpt(meta['description'], min(300, size), terms or [])
            if vid in labels:
                note.update(membership(labels[vid]))
            if vid in targets:
                note['target'] = targets[vid]
            if note['text'] or note.get('imageText') or note.get('description'):
                notes.append(note)
        return notes

    def _schedule(self, today: date, start: date | None) -> list[dict]:
        dates = {today + timedelta(days=i) for i in range(8)}
        if start:
            dates.update(start + timedelta(days=i) for i in range(min(7, (today - start).days)))
        rows = []
        # Use the same calendar view as the owner, including manually postponed goals.
        for _, week in groupby(sorted(dates), key=lambda d: d.isocalendar()[:2]):
            for doc in self.documents._target_documents(list(week)):
                text = doc.get('eventText') or doc['content']
                if not text or text.startswith('已取消：') or doc.get('eventKind') == 'original':
                    continue
                row = {'id': doc['versionId'], 'text': text[:400], 'target': doc['targetTime']['value']}
                if row not in rows:
                    rows.append(row)
        return sorted(rows, key=lambda s: (s['target'] < today.isoformat(), s['target']))[:40]

    def packet(self, kind: str, notes: list[dict], hints: list[str], start: date | None = None) -> dict:
        now = utcnow().astimezone(self.zone)
        state = self.state
        projects = state.projects.directory()
        current = state.task_list()[:60]
        tasks = [{k: t[k] for k in ('id', 'title', 'project', 'status', 'reason')} for t in current]
        pending = [] if kind == 'ask' else [
            {'id': q['_id'], 'question': q['question']} for q in self.db.assistant_questions.find(
                {'status': 'pending'}, {'question': 1}).sort('_id', -1).limit(30)]
        profile = state.feedback.learning.context()
        context = list(hints)
        if kind == 'ask':
            # An old, unfinished commitment may be absent from keyword search and recent notes.
            seen = {note['id'] for note in notes}
            sources = [t['sources'][0]['versionId'] for t in current if t['status'] in ('open', 'waiting')]
            notes.extend(self._notes([vid for vid in sources if vid not in seen][:20]))
        if kind in ('day', 'week', 'ask'):
            corrected = self.db.profile_items.find_one({'protected': True}, {'updatedAt': 1}, sort=[('updatedAt', -1)])
            recent = {'startedAt': {'$gt': corrected['updatedAt']}} if corrected else {}
            reviews = list(self.db.assistant_reviews.find(recent).sort('date', -1).limit(8))
            refs = [v for review in reviews for v in review.get('sourceIds', [])]
            current_ids = {row['_id'] for row in self.db.documents.find(
                {'status': 'active', '_id': {'$in': refs}}, {'_id': 1})} if refs else set()
            for review in reviews:
                if any(v not in current_ids for v in review.get('sourceIds', [])):
                    continue
                context.append(review['date'] + ' 整理线索：' + review['summary'][:700])
        payload = {'kind': kind, 'now': now.isoformat(), 'notes': notes, 'tasks': tasks, 'projects': projects,
                   'schedule': self._schedule(now.date(), start) if kind in ('day', 'week', 'ask') else [],
                   'profileItems': profile, 'pending': pending, 'context': context}
        if start:
            payload['period'] = start.isoformat()
        return payload

    def period_documents(self, kind: str, start: date) -> list[dict]:
        since = datetime.combine(start, time.min, self.zone)
        until = since + timedelta(days=1 if kind == 'day' else 7)
        # Cover edits to old notes too. A user can record yesterday's events after midnight.
        bounds = {'$gte': since, '$lt': until}
        query = {'status': 'active', 'source.kind': {'$nin': ['google_calendar', 'garmin']},
                 '$or': [{'capturedAt': bounds}, {'revisedAt': bounds}]}
        fields = {'fileIds': 1, 'manualProcessing': 1, 'source.kind': 1}
        return list(self.db.documents.find(query, fields).sort('revisedAt', -1).limit(201))

    def period(self, kind: str, start: date, documents: list[dict] | None = None) -> dict:
        ids = [d['_id'] for d in (documents if documents is not None else self.period_documents(kind, start))]
        notes = self._notes(ids[:200][::-1])
        hints, _ = self.recall(' '.join((n['text'] or n.get('imageText', ''))[:80] for n in notes)[:2000])
        if len(ids) > 200:
            hints.insert(0, '本周期只提供最近 200 条，答复请注明范围。')
        return self.packet(kind, notes, hints, start)

    def answer(self, row: dict) -> dict:
        text = ' · '.join(filter(None, (row['answer'].get('option'), row['answer'].get('text'))))
        notes = self._notes(row.get('sourceIds') or ([row['versionId']] if row.get('versionId') else []))
        hints, _ = self.recall(row['question'] + ' ' + text)
        if len(notes) == 1:
            meta = self.db.document_analysis.find_one({'_id': notes[0]['id']})
            if meta:
                hints.append('当前检索信息：' + ' '.join([*meta['tags'], *meta['aliases'], meta['description']]))
        return self.packet('answer', notes, hints) | {'feedback': {'question': row['question'], 'answer': text}}

    def _search(self, terms: list[str]) -> list[str]:
        ids = []
        for term in terms:
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}', term):
                try:
                    begin = datetime.combine(date.fromisoformat(term), time.min, self.zone)
                    for row in self.db.documents.find({'status': 'active', 'capturedAt': {
                            '$gte': begin, '$lt': begin + timedelta(days=1)}}, {'_id': 1}).limit(10):
                        ids.append(row['_id'])
                except ValueError:
                    pass
            page = self.documents.latest_page(term, limit=8, include_pinned=True, include_status=False)
            ids.extend(d['versionId'] for d in page['documents'])
        return ids

    def _ask(self, question: str, history: list[dict]) -> dict:
        changes = list(self.db.profile_items.find({'protected': True},
                                                 {'updatedAt': 1, 'sourceIds': 1, 'priorSourceIds': 1}))
        if changes:
            cutoff = max(row['updatedAt'] for row in changes)
            history = [m for m in history if m['createdAt'] > cutoff]
        # Don't re-inject a corrected belief through the default recent-notes
        # fallback. The original is still available on explicit document lookup.
        excluded = {vid for row in changes for vid in row.get('sourceIds', []) + row.get('priorSourceIds', [])}
        if _historical_lookup(question):
            excluded.clear()
        hints, ids = self.recall(question)
        terms = re.findall(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{1,29}|[\u4e00-\u9fff]{2,30}', question)[:3]
        ids += self._search(terms)
        ids += [v for m in history for v in m['sourceIds']]
        ids += [d['_id'] for d in self.db.documents.find(
            {'status': 'active', 'source.kind': {'$nin': ['garmin', 'google_calendar']}},
            {'_id': 1}).sort('revisedAt', -1).limit(8)]
        packet = self.packet('ask', self._notes([v for v in ids if v not in excluded], terms), hints)
        packet['notes'] = [n for n in packet['notes'] if n['id'] not in excluded]
        packet['schedule'] = [n for n in packet['schedule'] if n['id'] not in excluded]
        ids = [n['id'] for n in packet['notes']]
        packet.update(question=question, extended=False, history=[
            {'question': m['question'], 'answer': m['answer'][:2000]} for m in reversed(history)])
        result = self.run(packet)
        searches = text_terms(result.get('searches', []), '检索词')[:3]
        if searches:
            # The only secondary tool the runtime can request is bounded literal search.
            terms = [s[:30] for s in searches]
            more = [v for v in self._search(terms) if v not in excluded]
            packet.update(extended=True, notes=self._notes(more + ids, terms))
            result = self.run(packet)
        answer = text_field(result.get('answer'), '回复', 16000, required=True)
        sources = text_terms(result.get('sourceIds'), '引文')
        seen = {n['id'] for n in packet['notes'] + packet['schedule']}
        seen.update(n['id'] for project in packet.get('projectDetails', []) for n in project['notes'])
        require(not result.get('searches') and all(v in seen for v in sources), '助理的引用无法核对')
        count = self.db.documents.count_documents({'status': 'active', '_id': {'$in': sources}})
        require(count == len(sources), '引用版本已变化')
        changes = proposals(result.get('profileChanges'), packet)
        reply = {'answer': answer, 'sourceIds': sources}
        if changes:
            reply['profilePlan'] = changes
        return reply

    def recent_messages(self) -> list[dict]:
        # Insertion order is chronological even when two replies have the same timestamp.
        cutoff = utcnow() - timedelta(days=1)
        with self.message_lock:
            while self.messages:
                first = next(iter(self.messages))
                if self.messages[first]['createdAt'] > cutoff:
                    break
                del self.messages[first]
            return [m for m in self.messages.values() if 'profilePlan' not in m]

    def ask(self, payload: dict, key: str | None) -> dict:
        key = check_idempotency_key(key)
        require(key, '缺少 Idempotency-Key')
        require(self.settings.recommendations_configured, '助理尚未配置', 503)
        question = text_field(payload.get('question'), '提问', 2000, required=True)
        parent = text_field(payload.get('threadId', ''), '对话 ID', 100)
        with self.ask_lock:
            recent = self.recent_messages()
            with self.message_lock:
                row = self.messages.get(key)
            if not row:
                history = [m for m in reversed(recent) if m['threadId'] == parent][:5] if parent else []
                require(not parent or history, '对话已过期，请开启新对话', 404)
                try:
                    reply = self._ask(question, history)
                except RemoteError as exc:
                    raise ApiError(502, str(exc)) from None
                except ApiError:
                    raise ApiError(502, '助理答复未能核对，请稍后再试') from None
                row = reply | {'_id': new_id('msg'), 'threadId': parent or new_id('chat'), 'question': question,
                               'parent': parent, 'createdAt': utcnow()}
                # Keep an interrupted profile change replayable in this process only.
                with self.message_lock:
                    self.messages[key] = row
            require(row['question'] == question and row['parent'] == parent, '该请求已用于不同的提问', 409)
            if 'profilePlan' in row:
                row = self.state.feedback.learning.apply_chat(row)
                with self.message_lock:
                    self.messages[key] = row
        return {'message': self._messages([row])[0]}

    def _messages(self, rows: list[dict]) -> list[dict]:
        return [{'id': m['_id'], 'threadId': m['threadId'], 'createdAt': iso(m['createdAt']),
                 'expiresAt': iso(m['createdAt'] + timedelta(days=1)),
                 'question': m['question'], 'answer': m['answer'], 'sources': m['sources'],
                 'profileChanges': m.get('profileChanges', [])}
                for m in with_sources(self.db, rows)]

    def overview(self) -> dict:
        enabled = self.settings.recommendations_configured
        message = ''
        if not enabled:
            message = '配置好模型和 AAE 项目后即可向助理提问。'
        elif self.memory_backoff > monotonic() or self.db.document_recommendations.find_one(
                {'syncError': True}, {'_id': 1}):
            message = 'AAE 长期记忆暂不可用。可继续用原始记录、项目和日程问答，待同步内容会自动重试。'
        elif self.db.profile_items.find_one({'syncError': True}, {'_id': 1}):
            message = '个人画像已在本机生效，正在重试同步到 AAE。'
        elif self.db.document_recommendations.find_one({'kind': {'$in': ['day', 'week', 'answer']},
                                                       'state': 'retrying'}, {'_id': 1}):
            message = '有整理任务暂未完成，正在后台重试。'
        rows = self.recent_messages()[-60:]
        return {'enabled': enabled, 'message': message, 'messages': self._messages(rows),
                'reviews': self.state.review_list(), 'projects': self.state.project_list(),
                'tasks': self.state.task_list()}
