"""Version-bound assistant projections. These never modify source documents."""
from __future__ import annotations

from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from ..core import ApiError, new_id, require, text_field, text_terms, utcnow
from .evidence import identity, source_map, with_sources
from .feedback import FeedbackService
from .project_profiles import ProjectProfiles, checked_profile, membership, project_names, version_projects
from .profile_updates import proposals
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
        'observations': proposals(result.get('observations'), packet),
        'resolved': [qid for qid in text_terms(result['resolved'], '已解决的问题') if qid in pending],
    }
    directory = {p['name'].casefold(): p for p in packet['projects']}
    selected = {p['id'] for p in packet.get('projectDetails', [])}
    seen = set()
    for row in _records(result['projects']):
        name, ids = _name(row['name']), _refs(row, versions)
        project = directory.get(name.casefold())
        # An unexamined name is not a positive match. Keep the other useful work
        # even if a large daily review mentioned more projects than it inspected.
        if not name or not ids or (project and project['id'] not in selected):
            continue
        require(name.casefold() not in seen, '同一项目请合并来源后再提交')
        seen.add(name.casefold())
        updates['projects'].append(checked_profile(row) | {
            'name': project['name'] if project else name, 'sourceIds': ids,
            'projectId': project['id'] if project else ''})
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
            'sourceIds': _refs(row, versions), 'options': text_terms(row.get('options', []), '选项')[:4],
            'context': text_field(row['context'], '背景', 1000)})
    return updates


class AssistantState:
    def __init__(self, db: Database, feedback: FeedbackService, reviews: ReviewService):
        self.db, self.feedback, self.reviews = db, feedback, reviews
        self.labels, self.tasks = db.assistant_labels, db.assistant_tasks
        self.projects = ProjectProfiles(db)

    def _canonical(self, name: str) -> dict | None:
        for item in self.db.review_projects.find({}, {'name': 1}):
            if item['name'].casefold() == name.casefold():
                return {'id': item['_id'], 'name': item['name']}
        return None

    def _project(self, name: str) -> dict:
        if existing := self._canonical(name):
            return existing
        return self.reviews.create_project({'name': name, 'keywords': [name]},
                                           'auto:' + identity(name.casefold()))['project']

    def classify(self, payload: dict) -> dict:
        version = text_field(payload.get('versionId'), '版本 ID', 200, required=True)
        multiple = 'projects' in payload
        if multiple:
            raw = payload['projects']
            require('project' not in payload and isinstance(raw, list) and len(raw) <= 100, '请提交项目名称列表')
            names = [_name(value) for value in raw]
            require(all(names), '项目名称不能为空')
        else:
            name = _name(payload.get('project'))
            names = [name] if name else []
        doc = self.db.documents.find_one({'_id': version, 'status': 'active'}, {'rootId': 1})
        require(doc, '记录已发生变化，请刷新后重试', 409)
        unique = {}
        for name in names:
            if name.casefold() not in unique:
                unique[name.casefold()] = self._project(name)['name']
        fields = membership(list(unique.values()))
        self.labels.update_one({'_id': version}, {'$set': fields | {
            'manual': True, 'rootId': doc['rootId'], 'updatedAt': utcnow()}}, upsert=True)
        require(self.db.documents.find_one({'_id': version, 'status': 'active'}, {'_id': 1}),
                '记录已发生变化，请刷新后重试', 409)
        return fields if multiple else {'project': fields['project']}

    def assign_projects(self, rows: list[dict], sources: dict, started, *, keep_existing: bool = False) -> None:
        # A single write per version prevents later rows from replacing earlier memberships.
        if not rows:
            return
        directory = {p['name'].casefold(): p['name'] for p in self.db.review_projects.find({}, {'name': 1})}
        rows = [row | {'name': directory.get(row['name'].casefold(), row['name'])} for row in rows]
        by_version = {}
        for row in rows:
            for vid in row['sourceIds']:
                if vid in sources:
                    by_version.setdefault(vid, []).append(row['name'])
        assigned = {}
        for vid, names in by_version.items():
            root = sources[vid]['documentId']
            manual = self.labels.find_one({'rootId': root, 'manual': True}, sort=[('updatedAt', -1)])
            if manual:
                self.labels.update_one({'_id': vid}, {'$setOnInsert': membership(project_names(manual)) | {
                    'rootId': root, 'manual': True, 'updatedAt': manual['updatedAt']}}, upsert=True)
            elif keep_existing:
                # Reprocessing an accepted rewrite may fill a gap, but must not reclassify it.
                self.labels.update_one({'_id': vid}, {'$setOnInsert': membership(names) | {
                    'rootId': root, 'updatedAt': started}}, upsert=True)
            else:
                try:
                    self.labels.update_one({'_id': vid, 'manual': {'$ne': True}, 'updatedAt': {'$not': {'$gt': started}}},
                                           {'$set': membership(names) | {'rootId': root, 'updatedAt': started}},
                                           upsert=True)
                except DuplicateKeyError:
                    pass  # A newer run or manual correction won.
            current = project_names(self.labels.find_one({'_id': vid}) or {})
            for name in names:
                if name in current:
                    assigned.setdefault(name, []).append(vid)
        for row in rows:
            if ids := assigned.get(row['name']):
                project_id = row.get('projectId') or self._project(row['name'])['id']
                self.projects.maintain(project_id, row, ids, started)

    @staticmethod
    def _task(row: dict) -> dict:
        return {'id': row['_id'], **{k: row[k] for k in ('title', 'status', 'project', 'reason', 'sourceIds')}}

    def set_status(self, task_id: str, payload: dict) -> dict:
        status = payload.get('status')
        require(status in STATUSES, '请选择有效的事项状态')
        saved = self.tasks.find_one_and_update(
            {'_id': task_id}, {'$set': {'status': status, 'manual': True, 'weekly': False, 'updatedAt': utcnow()}},
            return_document=ReturnDocument.AFTER)
        require(saved, '找不到该事项', 404)
        return {'task': with_sources(self.db, [self._task(saved)])[0]}

    def _apply_task(self, row: dict, started, *, insert_only: bool = False, weekly: bool = False) -> None:
        # Corrected statuses are authoritative. A retry, older job or subsequent inference
        # cannot reset a pause, completion or cancellation selected by the owner.
        signature = identity(row['project'].casefold(), ''.join(row['title'].casefold().split()))
        query = {'_id': row['id']} if row['id'] else {'identity': signature}
        fields = {k: row[k] for k in ('title', 'status', 'project', 'reason', 'sourceIds')}
        if insert_only:
            self.tasks.update_one({'identity': signature}, {'$setOnInsert': fields | {
                '_id': new_id('task'), 'updatedAt': started}}, upsert=True)
            return
        if row['id']:
            fields['identity'] = signature
        update = {'$set': fields | {'updatedAt': started, 'weekly': weekly}, '$setOnInsert': {'_id': new_id('task')}}
        try:
            self.tasks.update_one(query | {'manual': {'$ne': True}, 'updatedAt': {'$not': {'$gt': started}}},
                                  update, upsert=not row['id'])
        except DuplicateKeyError:
            if not self.tasks.find_one({'identity': signature}):
                raise

    def apply(self, result: dict, kind: str, started, *, keep_projects: bool = False) -> None:
        ids = [vid for part in ('projects', 'tasks', 'questions') for row in result[part] for vid in row['sourceIds']]
        sources = source_map(self.db, ids)
        if result.get('weeklyReview'):
            # A dossier review cannot assign or remove any membership, even on retry.
            links = version_projects(self.db, list(sources))
            for row in result['projects']:
                if all(row['name'] in links.get(v, []) for v in row['sourceIds']):
                    self.projects.maintain(row['projectId'], row, row['sourceIds'], started)
        else:
            self.assign_projects(result['projects'], sources, started, keep_existing=keep_projects)
        for row in result['tasks']:
            if all(v in sources for v in row['sourceIds']):
                self._apply_task(row, started, weekly=kind == 'week')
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
                if 'topic' in obs:  # Old retry checkpoints did not contain verifiable observation sources.
                    self.feedback.learning.learn(obs, kind, started)

    def project_list(self) -> list[dict]:
        return self.projects.overview()

    def task_list(self, *, unfinished: bool = False, week: dict | None = None) -> list[dict]:
        active = self.tasks.find({'status': {'$in': ['open', 'waiting', 'paused']}}).sort('updatedAt', -1)
        if week:
            records = list(active)
            records.extend(self.tasks.find({'status': 'done', 'updatedAt': week}).sort('updatedAt', -1))
            rows = [self._task(r) | {'updatedAt': r['updatedAt'], 'manual': r.get('manual', False),
                                     'weekly': r.get('weekly', False)} for r in records if r.get('sourceIds')]
        else:
            rows = [self._task(row) for row in (active if unfinished else active.limit(100))]
        if not unfinished:
            closed = self.tasks.find({'status': {'$in': ['done', 'cancelled']}}).sort('updatedAt', -1).limit(20)
            rows.extend(self._task(row) for row in closed)
        if unfinished:
            # The briefing needs only live IDs for follow-up tools, never an
            # excerpt of every outstanding task's original note.
            ids = {vid for row in rows for vid in row['sourceIds']}
            live = set(self.db.documents.distinct('_id', {
                '_id': {'$in': list(ids)}, 'status': 'active', 'source.kind': {'$ne': 'garmin'}})) if ids else set()
            for row in rows:
                row['sources'] = [{'versionId': vid} for vid in row['sourceIds'] if vid in live]
        else:
            rows = with_sources(self.db, rows)
        tasks = [row for row in rows if row['sources']]
        versions = [task['sources'][0]['versionId'] for task in tasks if len(task['sources']) == 1]
        corrected = {row['_id']: project_names(row) for row in self.labels.find(
            {'_id': {'$in': versions}, 'manual': True})}
        for task in tasks:
            if len(task['sources']) == 1 and task['sources'][0]['versionId'] in corrected:
                names = corrected[task['sources'][0]['versionId']]
                if task['project'] not in names:
                    task['project'] = names[0] if names else ''
        return tasks

    def review_list(self) -> list[dict]:
        rows = []
        for kind, size in [('day', 7), ('week', 4)]:
            rows.extend(self.db.assistant_reviews.find({'kind': kind}, {'_id': 0, 'startedAt': 0}).sort('date', -1).limit(size))
        weeks = {r['date']: r for r in rows if r['kind'] == 'week'}
        if weeks:
            # Resolve only live, applied changes so corrections and disabled items disappear immediately.
            query = {'origin': 'week', 'weekPeriod': {'$in': list(weeks)}, 'status': 'confirmed',
                     '$or': [{'validUntil': None}, {'validUntil': {'$gt': utcnow()}}]}
            fields = {'weekPeriod': 1, 'context': 1, 'value': 1, 'sourceIds': 1, 'basis': 1}
            for item in with_sources(self.db, list(self.db.profile_items.find(query, fields))):
                if len(item['sources']) == len(item['sourceIds']):
                    weeks[item['weekPeriod']].setdefault('profileChanges', []).append({
                        'id': item['_id'], 'basis': item['basis'], 'context': item['context'],
                        'value': item['value'], 'sources': item['sources']})
        return with_sources(self.db, sorted(rows, key=lambda row: row['date'], reverse=True))
