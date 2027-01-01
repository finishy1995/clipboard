"""Version-bound assistant projections. These never modify source documents."""
from __future__ import annotations

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..core import ApiError, new_id, require, text_field, text_terms, utcnow
from .evidence import identity, source_map, with_sources
from .feedback import FeedbackService
from .reviews import ReviewService

STATUSES = ('open', 'waiting', 'paused', 'done', 'cancelled')


def _name(value: object) -> str:
    name = text_field(value, '项目名称', 80)
    require('\x00' not in name and '\n' not in name, '项目名称无效')
    return name


def _records(value: object) -> list[dict]:
    require(isinstance(value, list) and len(value) <= 100 and all(isinstance(v, dict) for v in value),
            '助理返回的条目无效')
    return value


def _refs(row: dict, available: set[str]) -> list[str]:
    ids = text_terms(row.get('sourceIds', []), '引用')
    require(all(vid in available for vid in ids), '助理引用了未读取的记录')
    return ids[:12]


def checked_updates(result: dict, packet: dict) -> dict:
    """Validate model references against this execution, before any write or retry checkpoint."""
    versions = {n['id'] for n in packet['notes'] + packet['schedule']}
    task_ids = {t['id'] for t in packet['tasks']}
    pending = {q['id'] for q in packet['pending']}
    updates = {
        'summary': text_field(result.get('summary'), '概述', 6000),
        'sourceIds': _refs(result, versions),
        'suggestions': [text_field(s, '建议', 1000) for s in result['suggestions'][:8]],
        'projects': [], 'tasks': [], 'questions': [],
        'observations': FeedbackService._result({
            'analysis': None, 'observations': result['observations']})['observations'],
        'resolved': [qid for qid in text_terms(result['resolved'], '已解决的问题') if qid in pending],
    }
    for row in _records(result['projects']):
        name, ids = _name(row['name']), _refs(row, versions)
        if name and ids:
            updates['projects'].append({'name': name, 'sourceIds': ids,
                                        'summary': text_field(row['summary'], '项目进展', 2000)})
    for row in _records(result['tasks']):
        ids = _refs(row, versions)
        key = text_field(row['id'], '事项 ID', 100)
        require(not key or key in task_ids, '助理引用了未知事项')
        require(row['status'] in STATUSES, '助理返回的事项状态无效')
        if ids:
            updates['tasks'].append({'id': key, 'sourceIds': ids, 'project': _name(row['project']),
                                     'title': text_field(row['title'], '行动事项', 300, required=True),
                                     'reason': text_field(row['reason'], '理由', 1000), 'status': row['status']})
    for row in _records(result['questions']):
        updates['questions'].append({
            'question': text_field(row['question'], '问题', 1000, required=True),
            'sourceIds': _refs(row, versions), 'options': text_terms(row['options'], '选项'),
            'context': text_field(row['context'], '背景', 1000)})
    return updates


class AssistantState:
    def __init__(self, db: Database, feedback: FeedbackService, reviews: ReviewService):
        self.db, self.feedback, self.reviews = db, feedback, reviews
        self.labels, self.tasks = db.assistant_labels, db.assistant_tasks

    def _canonical(self, name: str) -> str:
        for item in self.db.review_projects.find({}, {'name': 1}):
            if item['name'].casefold() == name.casefold():
                return item['name']
        return ''

    def _project(self, name: str) -> str:
        if existing := self._canonical(name):
            return existing
        created = self.reviews.create_project({'name': name, 'keywords': [name]},
                                              'auto:' + identity(name.casefold()))
        return created['project']['name']

    def classify(self, payload: dict) -> dict:
        version = text_field(payload.get('versionId'), '版本 ID', 200, required=True)
        name = _name(payload.get('project'))
        doc = self.db.documents.find_one({'_id': version, 'status': 'active'}, {'rootId': 1})
        require(doc, '记录已发生变化，请刷新后重试', 409)
        if name:
            name = self._project(name)
        self.labels.update_one({'_id': version}, {'$set': {'project': name, 'manual': True,
                                                          'rootId': doc['rootId'], 'updatedAt': utcnow()}}, upsert=True)
        return {'project': name}

    def assign_project(self, row: dict, sources: dict, started) -> None:
        ids = [v for v in row['sourceIds'] if v in sources]
        if not ids:
            return
        name = self._canonical(row['name']) or row['name']
        assigned = []
        for vid in ids:
            doc_id = sources[vid]['documentId']
            previous = self.labels.find_one({'rootId': doc_id, 'manual': True}, sort=[('updatedAt', -1)])
            if previous and previous['project'].casefold() != name.casefold():
                continue
            try:
                self.labels.update_one({'_id': vid, 'manual': {'$ne': True}, 'updatedAt': {'$not': {'$gt': started}}},
                                       {'$set': {'project': name, 'rootId': doc_id, 'updatedAt': started}},
                                       upsert=True)
            except DuplicateKeyError:
                if not self.labels.find_one({'_id': vid, 'project': name}):
                    continue
            assigned.append(vid)
        if assigned:
            name = self._project(name)
            self.db.review_projects.update_one({'name': name, 'assistantAt': {'$not': {'$gt': started}}},
                                               {'$set': {'assistantSummary': row['summary'],
                                                         'sourceIds': assigned, 'assistantAt': started}})

    @staticmethod
    def _task(row: dict) -> dict:
        return {'id': row['_id'], **{k: row[k] for k in ('title', 'status', 'project', 'reason', 'sourceIds')}}

    def set_status(self, task_id: str, payload: dict) -> dict:
        status = payload.get('status')
        require(status in STATUSES, '请选择有效的事项状态')
        saved = self.tasks.find_one_and_update(
            {'_id': task_id}, {'$set': {'status': status, 'manual': True, 'updatedAt': utcnow()}},
            return_document=ReturnDocument.AFTER)
        require(saved, '找不到该事项', 404)
        return {'task': with_sources(self.db, [self._task(saved)])[0]}

    def _apply_task(self, row: dict, started) -> None:
        # Corrected statuses are authoritative. A retry, older job or subsequent inference
        # cannot reset a pause, completion or cancellation selected by the owner.
        signature = identity(row['project'].casefold(), ''.join(row['title'].casefold().split()))
        query = {'_id': row['id']} if row['id'] else {'identity': signature}
        fields = {k: row[k] for k in ('title', 'status', 'project', 'reason', 'sourceIds')}
        if row['id']:
            fields['identity'] = signature
        update = {'$set': fields | {'updatedAt': started}, '$setOnInsert': {'_id': new_id('task')}}
        try:
            self.tasks.update_one(query | {'manual': {'$ne': True}, 'updatedAt': {'$not': {'$gt': started}}},
                                  update, upsert=not row['id'])
        except DuplicateKeyError:
            if not self.tasks.find_one({'identity': signature}):
                raise

    def apply(self, result: dict, kind: str, started) -> None:
        ids = [vid for part in ('projects', 'tasks', 'questions') for row in result[part] for vid in row['sourceIds']]
        sources = source_map(self.db, ids)
        for row in result['projects']:
            self.assign_project(row, sources, started)
        for row in result['tasks']:
            if all(v in sources for v in row['sourceIds']):
                self._apply_task(row, started)
        for question in result['questions']:
            if all(v in sources for v in question['sourceIds']):
                try:
                    self.feedback.create(question)
                except ApiError as exc:
                    if exc.status != 409:
                        raise
        if result['resolved']:
            self.db.assistant_questions.update_many({'_id': {'$in': result['resolved']}, 'status': 'pending'},
                                                    {'$set': {'status': 'resolved', 'resolvedAt': utcnow()}})
        if kind != 'answer':
            for obs in result['observations']:
                self.feedback.learning.create({'kind': 'observation', 'context': obs['context'], 'value': obs['value']},
                                              'observed:' + identity(obs['context'], obs['value']))

    def project_list(self) -> list[dict]:
        rows = list(self.db.review_projects.find().sort([('assistantAt', -1), ('_id', -1)]).limit(60))
        by_name = {row['name']: [] for row in rows}
        # Manual changes are authoritative, including a move to a project with no summary yet.
        labels = self.labels.find({'project': {'$in': list(by_name)}}, {'project': 1}).sort('updatedAt', -1)
        for label in labels:
            latest = by_name[label['project']]
            if len(latest) < 12:
                latest.append(label['_id'])
        projects = []
        for row in rows:
            projects.append({'name': row['name'], 'summary': row.get('assistantSummary', ''),
                             'sourceIds': by_name[row['name']]})
        projects = with_sources(self.db, projects)
        for row, project in zip(rows, projects):
            if not any(source['versionId'] in row.get('sourceIds', []) for source in project['sources']):
                project['summary'] = ''
            project.pop('sourceIds')
        return projects

    def task_list(self) -> list[dict]:
        active = self.tasks.find({'status': {'$in': ['open', 'waiting', 'paused']}}).sort('updatedAt', -1).limit(100)
        closed = self.tasks.find({'status': {'$in': ['done', 'cancelled']}}).sort('updatedAt', -1).limit(20)
        rows = [self._task(row) for row in [*active, *closed]]
        tasks = [row for row in with_sources(self.db, rows) if row['sources']]
        versions = [task['sources'][0]['versionId'] for task in tasks if len(task['sources']) == 1]
        corrected = {row['_id']: row['project'] for row in self.labels.find(
            {'_id': {'$in': versions}, 'manual': True}, {'project': 1})}
        for task in tasks:
            if len(task['sources']) == 1 and task['sources'][0]['versionId'] in corrected:
                task['project'] = corrected[task['sources'][0]['versionId']]
        return tasks

    def review_list(self) -> list[dict]:
        rows = []
        for kind, size in [('day', 7), ('week', 4)]:
            rows.extend(self.db.assistant_reviews.find({'kind': kind}, {'_id': 0}).sort('date', -1).limit(size))
        return with_sources(self.db, sorted(rows, key=lambda row: row['date'], reverse=True))
