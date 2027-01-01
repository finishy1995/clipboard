"""Source links for assistant output. Only the current version can yield an excerpt."""
from __future__ import annotations

import hashlib
import json

from pymongo.database import Database

from ..core import iso
from .google_calendar import document_content


def identity(*fields) -> str:
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def excerpt(value: str, size: int, terms: list[str]) -> str:
    if len(value) <= size:
        return value
    for term in terms:
        offset = value.casefold().find(term.casefold())
        if offset >= 0:
            start = max(0, offset - size // 3)
            return ('…' if start else '') + value[start:start + size] + '…'
    return value[:size // 2] + '…' + value[-size // 2:]


def source_map(db: Database, versions: list[str]) -> dict[str, dict]:
    if not versions:
        return {}
    sources = {}
    for doc in db.documents.find({'status': 'active', '_id': {'$in': list(set(versions))}},
                                 {'rootId': 1, 'capturedAt': 1, 'content': 1, 'source.kind': 1}):
        text = ' '.join(document_content(doc)[:500].split())
        sources[doc['_id']] = {'documentId': doc['rootId'], 'versionId': doc['_id'],
                               'excerpt': text[:160], 'capturedAt': iso(doc['capturedAt'])}
    missing = [key for key, source in sources.items() if not source['excerpt']]
    if missing:
        for row in db.document_analysis.find({'_id': {'$in': missing}}, {'description': 1}):
            sources[row['_id']]['excerpt'] = row.get('description', '')[:160]
    return sources


def with_sources(db: Database, rows: list[dict]) -> list[dict]:
    evidence = source_map(db, [vid for row in rows for vid in row.get('sourceIds', [])])
    return [row | {'sources': [evidence[vid] for vid in row.get('sourceIds', []) if vid in evidence]}
            for row in rows]
