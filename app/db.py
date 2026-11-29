"""MongoDB connection and index definitions."""
from __future__ import annotations

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection
from pymongo.database import Database


def connect(uri: str) -> Database:
    if not uri:
        raise RuntimeError('MONGO_URI is required')
    client = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000,
                         connectTimeoutMS=3000, socketTimeoutMS=10000)
    return client.get_default_database()


def _index(collection: Collection, name: str, keys: list, **options) -> None:
    if name not in collection.index_information():
        collection.create_index(keys, name=name, **options)


def ensure_indexes(db: Database) -> None:
    documents = db.documents
    _index(documents, 'timeline_pinned', [('pinnedAt', DESCENDING), ('capturedAt', DESCENDING), ('_id', DESCENDING)])
    _index(documents, 'captured_at', [('capturedAt', DESCENDING)])
    _index(documents, 'client_request_id', [('source.clientRequestId', ASCENDING)], unique=True,
           partialFilterExpression={'source.clientRequestId': {'$type': 'string'}})
    _index(documents, 'legacy_id', [('legacy.id', ASCENDING)], unique=True,
           partialFilterExpression={'legacy.id': {'$type': 'number'}})
    _index(db.files, 'doc_state', [('docId', ASCENDING), ('state', ASCENDING)])
    _index(db.upload_sessions, 'status_expires', [('status', ASCENDING), ('expiresAt', ASCENDING)])
