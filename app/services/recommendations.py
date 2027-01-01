"""Durable, version-scoped recommendations. Only accept() may request a new version."""
from __future__ import annotations

import logging
from datetime import timedelta
from itertools import batched
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import PyMongoError

from ..config import Settings
from ..core import new_id, require, utcnow
from ..filestore import FileStore
from .ingest import IngestService
from .memory_providers import AtlasMemory, Mem0, RemoteError, recall_context
from .recommendation_model import RecommendationModel, image_inputs

ACTIVE = {'status': 'active', 'source.kind': 'manual', 'source.channel': 'web',
          'manualProcessing': {'$in': ['recommend', 'remember']}}
RETRIES = (10, 60, 300)
LEASE = timedelta(minutes=6)
STALE = '记忆已更新，请刷新后查看当前版本'


class LostLease(Exception):
    pass


class Recommendations:
    def __init__(self, db: Database, store: FileStore, settings: Settings):
        self.db, self.store, self.settings = db, store, settings
        self.jobs = db.document_recommendations
        self.model = RecommendationModel(settings.openai_api_key, settings.max_content_bytes)
        self.aae = AtlasMemory(settings)
        self.mem0 = Mem0(settings)
        self.stop = Event()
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
        if not any(thread.is_alive() for thread in self.threads):
            self.mem0.close()

    def _enqueue(self, version_id: str) -> None:
        self.jobs.update_one({'_id': version_id}, {'$setOnInsert': {
            'state': 'queued', 'attempts': 0, 'dueAt': utcnow()}}, upsert=True)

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

    def _loop(self, repair: bool) -> None:
        next_repair = 0.0
        busy = repair
        while not self.stop.is_set():
            try:
                if repair and monotonic() >= next_repair:
                    self.reconcile()
                    next_repair = monotonic() + 300
                try:
                    version_id = self.inbox.get(timeout=0 if busy else 3)
                    if version_id:
                        self._enqueue(version_id)
                except Empty:
                    pass
                busy = not self.stop.is_set() and self.process_one()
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
            result = self._process(job)
        except LostLease:
            return True
        except PyMongoError:
            raise  # Recover by lease expiry after loss of database connectivity.
        except Exception as exc:
            known = isinstance(exc, RemoteError)
            message = str(exc) if known else '本地记忆或图片处理失败'
            result = {'state': 'failed', 'message': message}
            if (not known or exc.retry) and job['attempts'] <= len(RETRIES):
                result.update(state='retrying', dueAt=utcnow() + timedelta(seconds=RETRIES[job['attempts'] - 1]))
        if not self.stop.is_set():
            unset = {'lease': ''}
            if 'dueAt' not in result:
                unset.update(dueAt='', context='')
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
        current = ACTIVE | {'_id': job['_id']}
        doc = self.db.documents.find_one(current)
        if not doc:
            return {'state': 'stale'}
        recommending = doc['manualProcessing'] == 'recommend'
        if recommending and 'imageText' not in job:
            images, skipped = image_inputs(self.db, self.store, doc)
            description = self.model.describe(images) if images else ''
            self._checkpoint(job, imageText=description, skippedImages=skipped)
        text, image_text = doc.get('content', ''), job.get('imageText', '')
        source = '\n'.join(filter(None, (text.strip(), '图片识别\n' + image_text if image_text else '')))
        if not source:
            return {'state': 'skipped', 'message': '没有可整理的文字或可识别的图片'}
        if recommending and 'context' not in job:
            query = source
            if len(source) > 1800 and text.strip() and image_text:
                query = text.strip()[:1000] + '\n' + image_text[:799]
            context = recall_context(self.db, self.aae, self.mem0, doc, query)
            self._checkpoint(job, context=context, recallCount=len(context))
        if not self.db.documents.find_one(current, {'_id': 1}):
            return {'state': 'stale'}
        # Recall before writing. Each provider can resume independently after a partial failure.
        if not job.get('aaeSaved'):
            self.aae.add(doc, source)
            self._checkpoint(job, aaeSaved=True)
        if not job.get('mem0Saved'):
            self.mem0.add(doc, source)
            self._checkpoint(job, mem0Saved=True)
        if not recommending:
            return {'state': 'remembered'}
        items = self.model.recommend(text, image_text, job['context'])
        if not self.db.documents.find_one(current, {'_id': 1}):
            return {'state': 'stale'}
        if not items:
            return {'state': 'unchanged', 'message': '暂时没有比原文更合适的整理方式'}
        return {'state': 'ready', 'documentId': doc['rootId'], 'recommendations': items}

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
        if not self.settings.recommendations_configured and job['state'] in ('queued', 'running', 'retrying', 'failed'):
            missing = 'AAE Memory' if self.settings.openai_api_key else 'OpenAI'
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

    def accept(self, ingest: IngestService, doc_id: str, payload: dict, key: str | None) -> tuple[dict, bool]:
        require(payload.keys() == {'recommendationId', 'baseVersionId'}, '请仅提交原版本和推荐编号')
        base, selected = payload['baseVersionId'], payload['recommendationId']
        require(isinstance(base, str) and isinstance(selected, str) and base and selected, '请选择有效的整理推荐')
        job = self.jobs.find_one({'_id': base, 'documentId': doc_id, 'state': 'ready'})
        require(job, '当前没有可采用的推荐', 409)
        item = next((item for item in job['recommendations'] if item['id'] == selected), None)
        require(item, '请选择该版本的整理推荐', 409)
        # revise() handles optimistic concurrency, ambiguous commits, and duplicate requests.
        doc, created = ingest.revise(doc_id, item['content'], base, key=key or f'accept:{selected}',
                                     kind='manual', channel='web', recommendation_id=selected)
        require(doc.get('status') == 'active' and doc['source'].get('recommendationId') == selected, STALE, 409)
        return doc, created
