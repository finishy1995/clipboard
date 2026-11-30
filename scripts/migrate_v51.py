#!/usr/bin/env python3
"""One-off migration from the v51 `entries` collection to MVP `documents` + `files`.

Old data is only read: files are copied (never moved) into the hot tier, and old
collections are left untouched. Ids are derived from the old entry id, so the script
is safe to rerun; already migrated entries are skipped.

    python scripts/migrate_v51.py --uploads /data/uploads --dry-run
    python scripts/migrate_v51.py --uploads /data/uploads --report /data/migrate-v51.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import utcnow  # noqa: E402
from app.db import connect, ensure_indexes  # noqa: E402
from app.filestore import FileStore  # noqa: E402
from app.services.uploads import clean_filename, clean_mime_type  # noqa: E402

CHANNEL = 'memory_v51'


def parse_time(value) -> datetime | None:
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def legacy_files(entry: dict) -> list[dict]:
    """Files of an old entry, in display order."""
    if entry.get('images'):
        return list(entry['images'])
    if entry.get('stored_name') and entry.get('entry_type') in ('image', 'file'):
        return [{k: entry.get(k) for k in ('stored_name', 'filename', 'mime_type', 'size_bytes', 'sha256')}]
    return []


def legacy_content(entry: dict) -> str:
    if entry.get('entry_type') == 'todo':
        return '\n'.join(f"- [Stage {item.get('stage', 1)}] {item.get('content', '')}"
                         for item in entry.get('items', []))
    return entry.get('content') or ''


def doc_id(entry_id: int) -> str:
    return f'doc_v51_{entry_id:06d}'


def file_id(entry_id: int, index: int) -> str:
    return 'file_m' + hashlib.sha256(f'v51:{entry_id}:{index}'.encode()).hexdigest()[:24]


def migrate(source, target, store: FileStore, uploads: Path, dry_run: bool = False) -> dict:
    report = {'dryRun': dry_run, 'entries': 0, 'imported': 0, 'skippedExisting': 0, 'files': 0, 'bytes': 0,
              'byType': Counter(), 'missingFiles': [], 'sha256Mismatches': [], 'sizeMismatches': []}
    if not dry_run:
        store.ensure()
        ensure_indexes(target)
    for entry in source.find({}).sort('_id', 1):
        entry_id = int(entry['_id'])
        report['entries'] += 1
        report['byType'][entry.get('entry_type', 'text')] += 1
        if target.documents.find_one({'legacy.id': entry_id}, {'_id': 1}):
            report['skippedExisting'] += 1
            continue

        did, file_ids, names = doc_id(entry_id), [], []
        for index, old in enumerate(legacy_files(entry)):
            stored = old.get('stored_name') or ''
            src = uploads / stored
            if not stored or Path(stored).name != stored or not src.is_file():
                report['missingFiles'].append({'entry': entry_id, 'storedName': stored})
                continue
            fid = file_id(entry_id, index)
            if dry_run:
                size, digest = src.stat().st_size, FileStore.sha256(src)
            else:
                existing = target.files.find_one({'_id': fid})
                final = store.final_path(fid)
                if existing and final.is_file() and FileStore.sha256(final) == existing['sha256']:
                    size, digest = existing['size'], existing['sha256']
                else:
                    store.discard(fid)
                    size, digest = store.import_copy(fid, src)
            if old.get('sha256') and old['sha256'] != digest:
                report['sha256Mismatches'].append({'entry': entry_id, 'storedName': stored,
                                                   'expected': old['sha256'], 'actual': digest})
            if old.get('size_bytes') is not None and old['size_bytes'] != size:
                report['sizeMismatches'].append({'entry': entry_id, 'storedName': stored,
                                                 'expected': old['size_bytes'], 'actual': size})
            name = clean_filename(old.get('filename'), stored)
            created = parse_time(entry.get('created_at')) or utcnow()
            if not dry_run:
                target.files.replace_one({'_id': fid}, dict(
                    _id=fid, docId=did, originalName=name, mimeType=clean_mime_type(old.get('mime_type')),
                    size=size, sha256=digest, version=1, role='attachment', storageTier='hot',
                    hotPath=str(store.final_path(fid)), state='committed', createdAt=created,
                    lastAccessedAt=None, legacy={'entryId': entry_id, 'storedName': stored}), upsert=True)
            file_ids.append(fid)
            names.append(name)
            report['files'] += 1
            report['bytes'] += size

        created = parse_time(entry.get('created_at')) or utcnow()
        doc = dict(
            _id=did, title=None, contentType='text/plain', content=legacy_content(entry), fileIds=file_ids,
            fileNames=names, capturedAt=created, createdAt=created, updatedAt=utcnow(), lastAccessedAt=None,
            pinnedAt=parse_time(entry.get('pinned_at')), status='active',
            rootId=did, version=1, previousVersionId=None, revisedAt=created,
            source=dict(kind='import', channel=CHANNEL, clientRequestId=None),
            legacy=dict(id=entry_id, entryType=entry.get('entry_type', 'text'),
                        updatedAt=parse_time(entry.get('updated_at'))),
            userTags=[], derived=dict(summary=None, tags=[], entities=[], confidence=None,
                                      understandingStatus='disabled', lastUnderstoodAt=None, version=0))
        if not dry_run:
            target.documents.insert_one(doc)
        report['imported'] += 1
    report['byType'] = dict(report['byType'])
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--mongo-uri', default=os.environ.get('MONGO_URI', ''), help='默认读取 MONGO_URI')
    parser.add_argument('--source-collection', default='entries')
    parser.add_argument('--uploads', type=Path, default=Path('/data/uploads'), help='旧附件目录')
    parser.add_argument('--hot-root', type=Path, default=Path(os.environ.get('HOT_ROOT', '/data/hot/files')))
    parser.add_argument('--dry-run', action='store_true', help='只读取和校验，不写入')
    parser.add_argument('--report', type=Path, help='把报告另存为 JSON 文件')
    args = parser.parse_args()

    db = connect(args.mongo_uri)
    report = migrate(db[args.source_collection], db, FileStore(args.hot_root), args.uploads, args.dry_run)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.report:
        args.report.write_text(text + '\n')
    problems = report['missingFiles'] or report['sha256Mismatches'] or report['sizeMismatches']
    return 1 if problems else 0


if __name__ == '__main__':
    raise SystemExit(main())
