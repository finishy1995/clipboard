"""Assistant worker. Durable note, answer, memory and period jobs. Only accept() may request a new version."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from itertools import batched
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from ..config import Settings
from ..core import ApiError, new_id, require, text_field, text_terms, utcnow
from ..filestore import FileStore
from .ingest import IngestService
from .assistant_state import checked_updates
from .copilot import Copilot
from .daily_repair import DailyRepair
from .daily_review import DailyReview, MAX_REPAIRS
from .evidence import identity, source_map
from .memory_providers import RemoteError
from .profile_updates import profile_clues
from .project_profiles import membership, project_names
from .recommendation_model import image_inputs
from .status import StatusService
from .target_time import parse_target_time
from .weekly_review import WeeklyReview

ACTIVE = {'status': 'active', 'source.kind': 'manual', 'source.channel': 'web',
          'manualProcessing': {'$in': ['recommend', 'remember']}}
NIGHTLY = {'status': 'active', 'source.kind': {'$in': ['manual', 'api']},
           'manualProcessing': {'$exists': False}}
RETRIES = (10, 60, 300)
LEASE = timedelta(minutes=6)
STALE = '记忆已更新，请刷新后查看当前版本'


def _image_text(images: list[dict]) -> str:
    # Give every attachment space even if the first few contain pages of text.
    parts = [im['ocrText'] for im in images if im['ocrText']]
    if not parts:
        return ''
    budget = (60000 - len(parts) + 1) // len(parts)
    return '\n'.join(text[:budget] for text in parts)


class LostLease(Exception):
    pass


class Recommendations:
    def __init__(self, db: Database, store: FileStore, settings: Settings, copilot: Copilot,
                 status: StatusService):
        self.db, self.store, self.settings = db, store, settings
        self.jobs = db.document_recommendations
        self.copilot, self.status = copilot, status
        self.model, self.aae = copilot.model, copilot.aae
        self.stop = Event()
        self.decision_lock = Lock()
        self.inbox: Queue[str] = Queue(maxsize=256)
        self.threads: list[Thread] = []

    def notify(self, version_id: str) -> None:
        # The queue is a wake-up hint. The immutable insert is the durable request.
        if self.settings.recommendations_configured:
            try:
                self.inbox.put_nowait(version_id)
            except Full:
                pass  # reconcile() also covers dropped notifications and ambiguous inserts.

    def start(self) -> None:
        if self.settings.recommendations_configured:
            for i in range(2):
                thread = Thread(target=self._loop, args=(i == 0,), name=f'recommendations-{i}', daemon=True)
                self.threads.append(thread)
                thread.start()

    def close(self) -> None:
        self.stop.set()
        for _ in self.threads:
            self.notify('')
        for thread in self.threads:
            thread.join(timeout=1)

    def _enqueue(self, version_id: str, kind: str = 'note', key: str = '') -> None:
        self.jobs.update_one({'_id': version_id}, {'$setOnInsert': {
            'kind': kind, 'key': key, 'state': 'queued', 'attempts': 0, 'dueAt': utcnow()}}, upsert=True)

    def reconcile(self) -> None:
        # Scan only opted-in current versions. Avoid loading any source text or old results.
        with self.db.documents.find(ACTIVE, {'_id': 1}) as cursor:
            for rows in batched(cursor, 256):
                ids = [row['_id'] for row in rows]
                saved = {row['_id'] for row in self.jobs.find({'_id': {'$in': ids}}, {'_id': 1})}
                for version_id in ids:
                    if self.stop.is_set():
                        return
                    if version_id not in saved:
                        self._enqueue(version_id)
        # Older projects and user-created projects get one initial pass once
        # there is evidence. Later maintenance belongs to the normal review jobs.
        for project_id in self.copilot.state.projects.missing():
            self._enqueue('project:' + project_id, 'project', project_id)
        # The external nightly runner stands down when this worker is enabled. Retain
        # per-version search and goal indexing for API notes and restored versions.
        for job in self.jobs.find({'kind': 'day', 'indexesQueued': {'$ne': True}}, {'key': 1}):
            self._index_period(date.fromisoformat(job['key']))
            self.jobs.update_one({'_id': job['_id']}, {'$set': {'indexesQueued': True}})

    def _index_period(self, day: date) -> None:
        start = datetime.combine(day, time.min, self.copilot.zone)
        bounds = {'$gte': start, '$lt': start + timedelta(days=1)}
        query = NIGHTLY | {'$or': [{'revisedAt': bounds}, {'createdAt': bounds}]}
        for rows in batched(self.db.documents.find(query, {'_id': 1}), 256):
            ids = [doc['_id'] for doc in rows]
            by_id = {'_id': {'$in': ids}}
            indexed = {r['_id'] for r in self.db.document_analysis.find(by_id, {'_id': 1})}
            dated = {r['_id'] for r in self.db.document_target_times.find(by_id, {'_id': 1})}
            for vid in ids:
                if vid not in indexed or vid not in dated:
                    self._enqueue('index:' + vid, 'index', vid)

    def schedule(self) -> None:
        self.copilot.recent_messages()  # Expire idle conversations even without an open page.
        unanswered = {'status': 'answered', 'processedAt': {'$exists': False}}
        for row in self.db.assistant_questions.find(unanswered, {'_id': 1}):
            self._enqueue('answer:' + row['_id'], 'answer', row['_id'])
        local = utcnow().astimezone(self.copilot.zone)
        config = self.db.task_settings.find_one({'_id': 'analysis'}) or {}
        today, clock = local.date(), local.strftime('%H:%M')
        daily = config.get('schedule', '02:30')
        if clock >= daily:
            yesterday = today - timedelta(days=1)
            previous = self.jobs.find_one({'kind': 'day'}, {'key': 1}, sort=[('key', -1)])
            start = date.fromisoformat(previous['key']) + timedelta(days=1) if previous else yesterday
            for offset in range(min((yesterday - start).days + 1, 8)):
                day = (start + timedelta(days=offset)).isoformat()
                self._enqueue('day:' + day, 'day', day)

        # Trigger day and time can move independently. The key is always the
        # Monday of the completed week, including after downtime or a schedule edit.
        weekday = config.get('weeklyWeekday', 0)
        monday = today - timedelta(days=today.weekday())
        latest = monday - timedelta(weeks=1)
        if today.weekday() < weekday or (today.weekday() == weekday and clock < config.get('weeklySchedule', daily)):
            latest -= timedelta(weeks=1)
        previous = self.jobs.find_one({'kind': 'week'}, {'key': 1}, sort=[('key', -1)])
        if previous:
            start = date.fromisoformat(previous['key']) + timedelta(weeks=1)
        else:
            first = self.jobs.find_one({'kind': 'day'}, {'key': 1}, sort=[('key', 1)])
            initial = date.fromisoformat(first['key']) + timedelta(days=1) if first else today
            trigger = initial + timedelta(days=(weekday - initial.weekday()) % 7)
            start = trigger - timedelta(days=weekday + 7)
        for offset in range(min((latest - start).days // 7 + 1, 8)):
            week = (start + timedelta(weeks=offset)).isoformat()
            self._enqueue('week:' + week, 'week', week)

    def _loop(self, repair: bool) -> None:
        next_repair = next_schedule = 0.0
        busy = repair
        while not self.stop.is_set():
            try:
                if repair and monotonic() >= next_schedule:
                    self.schedule()
                    next_schedule = monotonic() + 30
                if repair and monotonic() >= next_repair:
                    self.reconcile()
                    next_repair = monotonic() + 300
                try:
                    version_id = self.inbox.get(timeout=0 if busy else 3)
                    if version_id:
                        if version_id.startswith('answer:'):
                            self._enqueue(version_id, 'answer', version_id[7:])
                        else:
                            self._enqueue(version_id)
                except Empty:
                    pass
                busy = not self.stop.is_set() and (
                    self.process_one() or (not repair and (self.sync_profile_one() or self.sync_one())))
            except Exception:
                # Drivers may include content or credentials in exceptions. Never log them.
                logging.getLogger(__name__).error('实时整理调度失败，稍后重试')
                self.stop.wait(3)

    def process_one(self) -> bool:
        now = utcnow()
        job = self.jobs.find_one_and_update(
            {'dueAt': {'$lte': now}},
            {'$set': {'state': 'running', 'lease': new_id('lease'), 'dueAt': now + LEASE},
             '$inc': {'attempts': 1}, '$unset': {'message': ''}},
            sort=[('dueAt', 1)], return_document=ReturnDocument.AFTER)
        if not job:
            return False
        try:
            if 'startedAt' not in job:
                self._checkpoint(job, startedAt=now)
            result = self._process(job)
        except LostLease:
            return True
        except PyMongoError:
            raise  # Recover by lease expiry after loss of database connectivity.
        except Exception as exc:
            known = isinstance(exc, RemoteError)
            message = str(exc) if known else '整理结果校验或图片处理失败'
            result = {'state': 'failed', 'message': message}
            if (not known or exc.retry) and job['attempts'] <= len(RETRIES):
                result.update(state='retrying', dueAt=utcnow() + timedelta(seconds=RETRIES[job['attempts'] - 1]))
            elif job.get('kind', 'note') not in ('note', 'repair'):
                result.update(state='retrying', dueAt=utcnow() + timedelta(hours=1))
            if isinstance(exc, ApiError) and exc.status == 409 and job.get('kind') in ('note', 'index', 'repair'):
                result = {'state': 'stale'}
        if not self.stop.is_set():
            if job.get('kind') in ('day', 'week') and result['state'] != 'queued':
                self.status.record_analysis_run(result['state'] in ('completed', 'empty'),
                                                f"copilot:{job['_id']}:{job['attempts']}")
            unset = {'lease': ''}
            if 'dueAt' not in result:
                unset.update(dueAt='', context='', plan='', reviewStages='')
            self.jobs.update_one({'_id': job['_id'], 'lease': job['lease']},
                                 {'$set': result | {'updatedAt': utcnow()}, '$unset': unset})
        return True

    def _checkpoint(self, job: dict, **fields) -> None:
        if self.stop.is_set():
            raise LostLease
        saved = self.jobs.update_one({'_id': job['_id'], 'lease': job['lease']},
                                     {'$set': fields | {'dueAt': utcnow() + LEASE}})
        if not saved.matched_count:
            raise LostLease
        job.update(fields)

    def _process(self, job: dict) -> dict:
        kind = job.get('kind', 'note')
        if kind in ('note', 'index'):
            return self._note(job)
        if kind == 'answer':
            return self._answer(job)
        if kind == 'project':
            return self._project(job)
        if kind == 'repair':
            return self._repair(job)
        return self._review(job)

    def _project(self, job: dict) -> dict:
        key = job['key']
        profiles = self.copilot.state.projects
        if 'plan' not in job:
            packet = {'kind': 'project', 'projectId': key, 'now': utcnow().astimezone(self.copilot.zone).isoformat(),
                      'context': ['本次仅补充项目档案，项目 id 为 ' + key], 'projects': profiles.directory(),
                      'notes': [], 'tasks': [], 'pending': [], 'schedule': []}
            output = self.copilot.run(packet)
            projects = checked_updates(output, packet)['projects']
            if not packet['notes']:
                return {'state': 'empty'}
            require(len(projects) == 1 and projects[0]['projectId'] == key, '未能匹配需要补充的项目档案')
            self._checkpoint(job, plan=projects[0])
        # Initializing an existing project must never relabel a source or create
        # tasks, questions or new projects, even when a model suggests them.
        plan = job['plan']
        current = {s['versionId'] for s in profiles.detail(key)['sources']}
        if not current.issuperset(plan['sourceIds']):
            return {'state': 'stale'}
        profiles.maintain(key, plan, plan['sourceIds'], job['startedAt'])
        return {'state': 'completed'}

    def _note(self, job: dict) -> dict:
        indexing = job.get('kind') == 'index'
        current = NIGHTLY | {'_id': job['key']} if indexing else ACTIVE | {'_id': job['_id']}
        doc = self.db.documents.find_one(current)
        if not doc:
            return {'state': 'stale'}
        recommending = doc.get('manualProcessing') == 'recommend'
        accepted = doc.get('manualProcessing') == 'remember'
        text = doc.get('content', '')
        if 'images' not in job:
            previous_id = doc.get('previousVersionId')
            previous = self.jobs.find_one({'_id': {'$in': [previous_id, 'index:' + previous_id]}},
                                          {'images': 1, 'skippedImages': 1}) if previous_id else None
            if previous and 'images' in previous:
                # Versions inherit the exact same immutable attachments.
                self._checkpoint(job, images=previous['images'], skippedImages=previous['skippedImages'])
            else:
                skipped = 0
                images = job.get('processedImages', [])
                done = {image['fileId'] for image in images}
                for file_id, part in image_inputs(self.db, self.store, doc, done):
                    if part is None:
                        skipped += 1
                        continue
                    self._checkpoint(job)
                    description = self.model.describe([part], text)
                    images.append({'fileId': file_id, 'ocrText': description[:30000], 'description': ''})
                    self._checkpoint(job, processedImages=images)
                self._checkpoint(job, images=images, skippedImages=skipped, processedImages=[])
        image_text = _image_text(job['images'])
        if not text.strip() and not image_text:
            return {'state': 'skipped', 'message': '没有可整理的文字或可识别的图片'}
        if 'plan' not in job:
            context = []
            if not indexing:
                query = '\n'.join([text[:1800], image_text[:1000]]).strip()
                context, _ = self.copilot.recall(query, doc['rootId'])
            note = {'id': doc['_id'], 'text': text, 'imageText': image_text,
                    'capturedAt': doc['capturedAt'].astimezone(self.copilot.zone).isoformat()}
            manual = self.db.assistant_labels.find_one({'rootId': doc['rootId'], 'manual': True},
                                                       sort=[('updatedAt', -1)])
            if manual:
                names = project_names(manual)
                note.update(membership(names))
                context.insert(0, '用户明确指定的项目归属：' + ('、'.join(names) or '无项目'))
            elif accepted:
                inherited = self.db.assistant_labels.find_one({'_id': doc['_id']})
                if inherited:
                    note.update(membership(project_names(inherited)))
            packet = self.copilot.packet('note', [note], context) | {'recommend': recommending}
            self._checkpoint(job, recallCount=len(context))
            output = self.copilot.run(packet)
            plan = checked_updates(output, packet)
            plan['observations'] = [obs for obs in plan['observations']
                                    if obs['sourceIds'] == [doc['_id']] and obs['value'] in text]
            plan['recommendations'] = self.model.candidates(text, output) if recommending else []
            plan['targetTime'] = parse_target_time(output['targetTime'])
            meta = output['analysis']
            # Private, version-bound catalog fields. Never rewrite a document or publish these via analysis APIs.
            title = text_field(meta.get('title', ''), '短标题', 40)
            plan['analysis'] = {'title': ' '.join(title.split()) or text.strip()[:40] or '附件记录',
                                'profileClues': profile_clues(output.get('profileClues'), doc['_id'], text),
                                'summary': plan['summary'][:120],
                                'tags': text_terms(meta['tags'], '标签'), 'aliases': text_terms(meta['aliases'], '别名'),
                                'description': text_field(meta['description'], '描述', 2000)}
            self._checkpoint(job, plan=plan)
        if not self.db.documents.find_one(current, {'_id': 1}):
            return {'state': 'stale'}
        plan = job['plan']
        analysis = self.copilot.state.feedback.analysis
        analysis.index_once(doc['rootId'], doc['_id'], plan['analysis'], job['images'])
        analysis.put_target_time(doc['rootId'], {'versionId': doc['_id'], 'targetTime': plan['targetTime'],
                                                 'onlyIfPending': True})
        if indexing:
            self.copilot.state.assign_projects(plan['projects'], source_map(self.db, [doc['_id']]), job['startedAt'])
            return {'state': 'completed'}
        self.copilot.state.apply(plan, 'note', job['startedAt'], keep_projects=accepted)
        result = {'documentId': doc['rootId'], 'syncDueAt': utcnow()}
        if not recommending:
            return result | {'state': 'pending_sync', 'message': '已整理，等待同步长期记忆。'}
        if not plan['recommendations']:
            return result | {'state': 'unchanged', 'message': '已整理，原文可以保留。'}
        return result | {'state': 'ready', 'recommendations': plan['recommendations']}

    def _answer(self, job: dict) -> dict:
        feedback = self.copilot.state.feedback
        row = feedback.questions.find_one({'_id': job['key'], 'status': 'answered'})
        if not row:
            return {'state': 'stale'}
        if 'plan' not in job and 'processedAt' not in row:
            packet = self.copilot.answer(row)
            output = self.copilot.run(packet)
            plan = checked_updates(output, packet)
            # Only an unambiguous single current source can receive a search correction.
            meta = output.get('analysis') if len(packet['notes']) == 1 and len(row.get('sourceIds', [])) <= 1 else None
            plan['analysis'] = feedback._result({'analysis': meta, 'observations': []})['analysis']
            self._checkpoint(job, plan=plan)
        if 'plan' in job:
            self.copilot.state.apply(job['plan'], 'answer', job['startedAt'])
            feedback.process(job['key'], job['plan'], validated=True)
        elif 'processedAt' in row and not row.get('profileAppliedAt'):
            feedback.learning.from_answer(row)
        return {'state': 'completed', 'syncDueAt': utcnow()}

    def _repair(self, job: dict) -> dict:
        repair = DailyRepair(self.copilot, job)
        if 'plan' not in job:
            now = utcnow()
            packet = repair.packet(now)
            if not packet:
                return {'state': 'stale'}
            if not repair.reserve(now):
                return {'state': 'skipped', 'message': '已达到当天重整上限'}
            self._checkpoint(job, plan=repair.check(self.copilot.run(packet), packet))
        return {'state': repair.apply(job['plan'])}

    def _review(self, job: dict) -> dict:
        kind, period = job['kind'], job['key']
        if 'plan' not in job:
            start = date.fromisoformat(period)
            if kind == 'day':
                dependencies = ['day:' + (start - timedelta(days=1)).isoformat()]
                review = DailyReview(self.copilot, start, utcnow())
            else:
                dependencies = ['day:' + (start + timedelta(days=i)).isoformat() for i in range(7)]
                dependencies.append('week:' + (start - timedelta(days=7)).isoformat())
                review = WeeklyReview(self.copilot, start, utcnow())
            if self.jobs.find_one({'_id': {'$in': dependencies}, 'state': {'$in': ['queued', 'running']}}, {'_id': 1}):
                return {'state': 'queued', 'attempts': job['attempts'] - 1, 'dueAt': utcnow() + timedelta(seconds=15)}
            plan = review.run(lambda: self._checkpoint(job), completed=job.get('reviewStages'),
                              save=lambda stages: self._checkpoint(job, reviewStages=stages.copy()))
            if plan is None:
                return {'state': 'empty'}
            self._checkpoint(job, plan=plan)
        plan = job['plan']
        if (kind == 'day' and 'repairs' not in plan) or (kind == 'week' and not plan.get('weeklyReview')):
            # Never replay automatic edits from superseded review protocols.
            plan = plan | {'projects': [], 'tasks': [], 'observations': []}
        self.copilot.state.apply(plan, kind, job['startedAt'])
        fields = {k: plan[k] for k in ('summary', 'suggestions', 'sourceIds')}
        fields['startedAt'] = job['startedAt']
        self.db.assistant_reviews.update_one({'kind': kind, 'date': period}, {'$setOnInsert': fields}, upsert=True)
        if kind == 'day':
            for request in plan.get('repairs', [])[:MAX_REPAIRS]:
                vid = request['versionId']
                self.jobs.update_one({'_id': f'repair:{period}:{vid}'}, {'$setOnInsert': {
                    'kind': 'repair', 'key': vid, 'period': period, 'request': request,
                    'state': 'queued', 'attempts': 0, 'dueAt': utcnow()}}, upsert=True)
        return {'state': 'completed'}

    def sync_profile_one(self) -> bool:
        """The current profile revision is its own durable, coalescing outbox."""
        if monotonic() < self.copilot.memory_backoff:
            return False
        items = self.db.profile_items
        now, lease = utcnow(), new_id('lease')
        row = items.find_one_and_update({'syncAt': {'$lte': now}},
                                        {'$set': {'syncLease': lease, 'syncAt': now + LEASE}},
                                        sort=[('syncAt', 1)], return_document=ReturnDocument.AFTER)
        if not row:
            return False
        key = {'_id': row['_id'], 'revision': row['revision'], 'syncLease': lease}
        unset = {'syncLease': ''}
        try:
            if self.aae.sync_profile(row):
                values = {'cloudRevision': row['revision']}
                unset.update(syncAt='', syncError='', syncCheck='')
            elif row.get('syncCheck', 0) < 6:
                attempt = row.get('syncCheck', 0) + 1
                values = {'syncCheck': attempt, 'syncAt': utcnow() + timedelta(seconds=5 * attempt)}
            else:
                unset['syncCheck'] = ''
                values = {'syncError': True, 'syncAt': utcnow() + timedelta(minutes=3)}
        except RemoteError:
            values = {'syncError': True, 'syncAt': utcnow() + timedelta(minutes=3)}
        items.update_one(key, {'$set': values, '$unset': unset})
        return True

    def sync_one(self) -> bool:
        """An independent outbox. A failed memory write must never re-run a model or hide its results."""
        if monotonic() < self.copilot.memory_backoff:
            return False
        lease = new_id('sync')
        now = utcnow()
        row = self.jobs.find_one_and_update(
            {'syncDueAt': {'$lte': now}}, {'$set': {'syncLease': lease, 'syncDueAt': now + LEASE}},
            sort=[('syncDueAt', 1)], return_document=ReturnDocument.AFTER)
        if not row:
            return False
        key = {'_id': row['_id'], 'syncLease': lease}
        saved = False
        try:
            if row.get('kind') == 'answer':
                answer = self.db.assistant_questions.find_one({'_id': row['key'], 'status': 'answered'})
                if answer:
                    reply = ' · '.join(filter(None, (answer['answer'].get('option'), answer['answer'].get('text'))))
                    text = '问题：' + answer['question'] + '\n我的回答：' + reply
                    self.aae.remember(row['key'], row['_id'], text, {'question_id': row['key']})
                    saved = True
            else:
                doc = self.db.documents.find_one(ACTIVE | {'_id': row['_id']})
                if doc:
                    ocr = _image_text(row.get('images', []))
                    text = '\n'.join(filter(None, (doc['content'].strip(), '图片识别\n' + ocr if ocr else '')))
                    self.aae.remember(doc['_id'], doc['_id'], text, {
                        'document_id': doc['rootId'], 'version_id': doc['_id'], 'version': doc['version']})
                    saved = True
        except RemoteError:
            self.copilot.memory_backoff = monotonic() + 180
            self.jobs.update_one(key, {'$set': {'syncError': True, 'syncDueAt': now + timedelta(minutes=3)},
                                       '$unset': {'syncLease': ''}})
            return True
        fields = {'aaeSaved': saved}
        if saved:
            fields['sourceHash'] = identity(text)
        if row['state'] == 'pending_sync':
            fields.update(state='remembered' if saved else 'stale', message='记忆已同步。' if saved else STALE)
        self.jobs.update_one(key, {'$set': fields, '$unset': {'syncDueAt': '', 'syncLease': '', 'syncError': ''}})
        return True

    def _current(self, doc_id: str) -> dict:
        doc = self.db.documents.find_one({'rootId': doc_id, 'status': 'active'}, {'manualProcessing': 1})
        require(doc, '这条记忆不存在或正在切换版本', 404)
        return doc

    def get(self, doc_id: str) -> dict:
        doc = self._current(doc_id)
        result = {'versionId': doc['_id'], 'state': 'disabled', 'recommendations': []}
        if not doc.get('manualProcessing'):
            return result
        job = self.jobs.find_one({'_id': doc['_id']}, {'context': 0, 'imageText': 0}) or {'state': 'queued'}
        if job['state'] == 'rejected':
            return result | {'state': 'rejected', 'message': '已保留原文。'}
        if not self.settings.recommendations_configured and job['state'] in ('queued', 'running', 'retrying', 'failed'):
            missing = 'AAE Memory' if self.settings.providers else '模型服务'
            return result | {'state': 'unconfigured', 'message': f'等待服务器配置 {missing}'}
        return result | {k: job[k] for k in ('state', 'message', 'skippedImages', 'recallCount', 'recommendations')
                         if k in job}

    def retry(self, doc_id: str, payload: dict) -> dict:
        doc = self._current(doc_id)
        require(doc['_id'] == payload.get('baseVersionId') and doc.get('manualProcessing'), STALE, 409)
        require(self.settings.recommendations_configured, '实时整理尚未配置', 503)
        updated = self.jobs.update_one({'_id': doc['_id'], 'state': 'failed'},
                                       {'$set': {'state': 'queued', 'attempts': 0, 'dueAt': utcnow()},
                                        '$unset': {'message': ''}})
        require(updated.modified_count, '当前状态无需重试', 409)
        self.notify(doc['_id'])
        return self.get(doc_id)

    def reject(self, doc_id: str, payload: dict) -> dict:
        require(payload.keys() == {'baseVersionId'}, '请仅提交原版本编号')
        # Serialize the decision with accept() across the job and version collections.
        with self.decision_lock:
            doc = self._current(doc_id)
            require(doc['_id'] == payload['baseVersionId'] and doc.get('manualProcessing') == 'recommend', STALE, 409)
            query = {'_id': doc['_id'], 'documentId': doc_id, 'state': {'$in': ['ready', 'rejected']}}
            saved = self.jobs.update_one(query, {'$set': {'state': 'rejected'}})
            require(saved.matched_count, '当前没有待确认的推荐', 409)
            return {'versionId': doc['_id'], 'state': 'rejected'}

    def accept(self, ingest: IngestService, doc_id: str, payload: dict, key: str | None) -> tuple[dict, bool]:
        required = {'recommendationId', 'baseVersionId'}
        require(required <= payload.keys() <= required | {'editedContent'}, '请提交原版本、推荐编号和可选的修改稿')
        base, selected = payload['baseVersionId'], payload['recommendationId']
        require(isinstance(base, str) and isinstance(selected, str) and base and selected, '请选择有效的整理推荐')
        with self.decision_lock:
            job = self.jobs.find_one({'_id': base, 'documentId': doc_id, 'state': 'ready'})
            require(job, '当前没有可采用的推荐', 409)
            item = next((item for item in job['recommendations'] if item['id'] == selected), None)
            require(item, '请选择该版本的整理推荐', 409)
            content = payload.get('editedContent', item['content'])
            require(isinstance(content, str) and content.strip(), '整理稿不能为空')
            # revise() handles optimistic concurrency, ambiguous commits, and duplicate requests.
            doc, created = ingest.revise(doc_id, content, base, key=key or f'accept:{selected}',
                                         kind='manual', channel='web', recommendation_id=selected)
            require(doc['_id'] != base, '整理稿与原文相同，请选择「保留原文」')
            require(doc.get('status') == 'active' and doc['source'].get('recommendationId') == selected, STALE, 409)
            return doc, created
