"""MongoDB connection and index definitions."""
from __future__ import annotations

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection
from pymongo.database import Database

ACTIVE = {'status': 'active'}
LEGACY_INDEXES = ('timeline_pinned', 'captured_at')


def connect(uri: str) -> Database:
    if not uri:
        raise RuntimeError('MONGO_URI is required')
    client = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000,
                         connectTimeoutMS=3000, socketTimeoutMS=10000)
    return client.get_default_database()


def _index(collection: Collection, name: str, keys: list, **options) -> None:
    if name not in collection.index_information():
        collection.create_index(keys, name=name, **options)


def backfill_versions(documents: Collection) -> int:
    """Documents written before versioning become version 1 of their own chain."""
    count = 0
    for doc in documents.find({'rootId': {'$exists': False}}, {'capturedAt': 1}):
        documents.update_one({'_id': doc['_id'], 'rootId': {'$exists': False}}, {'$set': {
            'rootId': doc['_id'], 'version': 1, 'previousVersionId': None, 'revisedAt': doc['capturedAt']}})
        count += 1
    return count


def ensure_indexes(db: Database) -> None:
    documents = db.documents
    backfill_versions(documents)
    _index(documents, 'active_per_root', [('rootId', ASCENDING)], unique=True, partialFilterExpression=ACTIVE)
    _index(documents, 'root_version', [('rootId', ASCENDING), ('version', ASCENDING)], unique=True)
    _index(documents, 'active_timeline', [('pinnedAt', DESCENDING), ('revisedAt', DESCENDING), ('_id', DESCENDING)],
           partialFilterExpression=ACTIVE)
    _index(documents, 'active_captured', [('capturedAt', DESCENDING)], partialFilterExpression=ACTIVE)
    _index(documents, 'active_created', [('createdAt', DESCENDING)], partialFilterExpression=ACTIVE)
    _index(db.calendar_events, 'calendar_series', [('series', ASCENDING)], sparse=True)
    _index(db.document_target_times, 'target_value', [('targetTime.value', ASCENDING)], sparse=True)
    _index(db.document_target_times, 'plan_value', [('planTime.value', ASCENDING)], sparse=True)
    _index(db.document_target_times, 'calendar_event_time', [('eventTime.value', ASCENDING)], sparse=True)
    _index(documents, 'active_revised', [('revisedAt', DESCENDING), ('_id', DESCENDING)],
           partialFilterExpression=ACTIVE)
    _index(documents, 'active_pinned_revised', [('revisedAt', DESCENDING), ('_id', DESCENDING)],
           partialFilterExpression=ACTIVE | {'pinnedAt': {'$type': 'date'}})
    _index(documents, 'client_request_id', [('source.clientRequestId', ASCENDING)], unique=True,
           partialFilterExpression={'source.clientRequestId': {'$type': 'string'}})
    _index(documents, 'legacy_id', [('legacy.id', ASCENDING)], unique=True,
           partialFilterExpression={'legacy.id': {'$type': 'number'}})
    existing = documents.index_information()
    for name in LEGACY_INDEXES:
        if name in existing:
            documents.drop_index(name)
    _index(db.files, 'doc_state', [('docId', ASCENDING), ('state', ASCENDING)])
    _index(db.upload_sessions, 'status_expires', [('status', ASCENDING), ('expiresAt', ASCENDING)])
    _index(db.document_analysis_notes, 'analysis_note_key', [('idempotencyKey', ASCENDING)], unique=True)
    _index(db.document_analysis_notes, 'analysis_notes_version', [('versionId', ASCENDING), ('_id', DESCENDING)])
    _index(documents, 'manual_processing', [('manualProcessing', ASCENDING), ('_id', ASCENDING)],
           partialFilterExpression=ACTIVE | {'manualProcessing': {'$exists': True}})
    _index(db.document_recommendations, 'recommendation_due', [('dueAt', ASCENDING)], sparse=True)
    _index(db.document_recommendations, 'memory_sync_due', [('syncDueAt', ASCENDING)], sparse=True)
    _index(db.document_recommendations, 'memory_source_hash', [('sourceHash', ASCENDING)], sparse=True)
    _index(db.document_recommendations, 'period_jobs', [('kind', ASCENDING), ('key', DESCENDING)])
    # Older questions keep their ids and answers. An individual version can now
    # contribute to many questions, including ones shared across several notes.
    _index(db.assistant_questions, 'question_identity', [('identity', ASCENDING)], unique=True, sparse=True)
    if 'question_version' in db.assistant_questions.index_information():
        db.assistant_questions.drop_index('question_version')
    _index(db.assistant_questions, 'question_source', [('versionId', ASCENDING), ('question', ASCENDING)])
    _index(db.assistant_questions, 'question_status', [('status', ASCENDING), ('_id', DESCENDING)])
    # Only installations with pre-0.19 conversations need the one-day TTL.
    if db.assistant_messages.find_one({}, {'_id': 1}):
        _index(db.assistant_messages, 'expire_legacy_chats', [('createdAt', ASCENDING)], expireAfterSeconds=86400)
    _index(db.assistant_labels, 'label_names', [('projects', ASCENDING)])
    _index(db.assistant_labels, 'label_name', [('project', ASCENDING)])
    _index(db.assistant_labels, 'label_root', [('rootId', ASCENDING), ('updatedAt', DESCENDING)])
    _index(db.assistant_tasks, 'task_identity', [('identity', ASCENDING)], unique=True)
    _index(db.assistant_tasks, 'task_status', [('status', ASCENDING), ('updatedAt', DESCENDING)])
    _index(db.assistant_reviews, 'review_period', [('kind', ASCENDING), ('date', DESCENDING)], unique=True)
    _index(db.profile_items, 'profile_request_id', [('requestId', ASCENDING)], unique=True, sparse=True)
    _index(db.profile_items, 'profile_sync_due', [('syncAt', ASCENDING)], sparse=True)
    _index(db.profile_items, 'profile_key', [('key', ASCENDING)])
    _index(db.review_projects, 'project_request_id', [('idempotencyKey', ASCENDING)], unique=True)
    _index(db.project_entries, 'entry_request_id', [('idempotencyKey', ASCENDING)], unique=True)
    _index(db.project_entries, 'project_timeline', [('projectId', ASCENDING), ('createdAt', DESCENDING)])
    _index(db.project_entries, 'review_timeline', [('createdAt', DESCENDING)])
    _index(db.project_entries, 'entry_source', [('versionId', ASCENDING), ('projectId', ASCENDING)])
    _index(db.analysis_runs, 'analysis_run_time', [('finishedAt', DESCENDING)])
    _index(db.analysis_runs, 'successful_analysis_run_time', [('ok', ASCENDING), ('finishedAt', DESCENDING)])
