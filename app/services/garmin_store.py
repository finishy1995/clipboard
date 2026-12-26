"""Immutable Garmin responses and archives, separate from the document timeline."""
from __future__ import annotations

import hashlib
import json
from typing import BinaryIO
from zipfile import ZipFile

from pymongo import ReturnDocument
from pymongo.database import Database

from ..core import new_id, require, utcnow
from ..filestore import FileStore

SOURCE = 'garmin'
ARCHIVE_LIMIT = 100 * 1024 * 1024


class GarminStore:
    def __init__(self, db: Database, files: FileStore):
        self.db, self.files = db, files

    def ensure(self) -> None:
        self.files.ensure()
        by_day = [('source', 1), ('date', 1)]
        self.db.health_raw.create_index(by_day + [('kind', 1), ('part', 1), ('sha256', 1)], unique=True)
        self.db.health_daily.create_index(by_day, unique=True)
        self.db.health_metrics.create_index(by_day + [('metric', 1)], unique=True)
        self.db.health_files.create_index([('source', 1), ('kind', 1), ('key', 1)], unique=True)

    def raw(self, day: str, kind: str, payload: dict | list, part: str = '') -> str:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
        key = dict(source=SOURCE, date=day, kind=kind, part=part, sha256=hashlib.sha256(data.encode()).hexdigest())
        row = self.db.health_raw.find_one_and_update(
            key, {'$setOnInsert': {'_id': new_id('raw'), 'fetchedAt': utcnow(), 'payload': payload}},
            projection={'_id': 1}, upsert=True, return_document=ReturnDocument.AFTER)
        return row['_id']

    def project(self, day: str, daily: dict, metrics: dict, refs: dict) -> None:
        """Publish only received measurements. A sparse refresh cannot clear other fields."""
        key = dict(source=SOURCE, date=day)
        changes = {f'rawIds.{kind}': ref for kind, ref in refs.items()}
        if daily.keys() - {'sourceOffsetMinutes'}:
            for field, value in daily.items():
                if isinstance(value, dict):
                    changes.update({f'{field}.{name}': item for name, item in value.items()})
                else:
                    changes[field] = value
            self.db.health_daily.update_one(key, {'$set': changes, '$setOnInsert': {'_id': new_id('day')}},
                                            upsert=True)
        # Day buckets keep a unique key and a regular BSON dump on MongoDB 8.0.
        # Retain earlier samples (including higher-frequency FIT points) when Garmin
        # returns a sparse day. A correction replaces readings at the same instant.
        for metric, samples in metrics.items():
            if not samples:
                continue
            origin = 'spo2' if metric == 'spo2Hourly' else metric
            ref = refs.get(origin) or refs['export']
            series = {**key, 'metric': metric}
            previous = self.db.health_metrics.find_one(series, {'samples': 1})
            if previous:
                times = {point['at'] for point in samples}
                retained = [point for point in previous['samples'] if point['at'] not in times]
                samples = sorted(retained + samples, key=lambda point: point['at'])
            self.db.health_metrics.update_one(
                series, {'$set': {'samples': samples}, '$addToSet': {'rawIds': ref},
                 '$setOnInsert': {'_id': new_id('series')}}, upsert=True)

    def archive_exists(self, kind: str, key: str) -> bool:
        row = self.db.health_files.find_one({'source': SOURCE, 'kind': kind, 'key': key, 'state': 'committed'})
        if not row:
            return False
        path = self.files.final_path(row['_id'])
        require(path.is_file() and path.stat().st_size == row['size'] and self.files.sha256(path) == row['sha256'],
                'Garmin 原始文件缺失或校验失败', 500)
        return True

    def archive(self, kind: str, key: str, stream: BinaryIO) -> str:
        # Reserve an id first. A retry after rename and before MongoDB commit reuses the same bytes.
        row = self.db.health_files.find_one_and_update(
            {'source': SOURCE, 'kind': kind, 'key': key},
            {'$setOnInsert': {'_id': new_id('gfile'), 'state': 'pending', 'createdAt': utcnow()}},
            upsert=True, return_document=ReturnDocument.AFTER)
        file_id = row['_id']
        if row['state'] == 'committed':
            self.archive_exists(kind, key)
            return file_id
        path = self.files.final_path(file_id)
        if path.is_file():
            size, digest = path.stat().st_size, self.files.sha256(path)
        else:
            require(self.files.free_bytes() > 1024 ** 3 + ARCHIVE_LIMIT, '热层存储空间不足', 507)
            tmp = self.files.tmp_path(file_id)
            tmp.unlink(missing_ok=True)
            size, digest = self.files.write_stream(file_id, stream, ARCHIVE_LIMIT)
            try:
                with ZipFile(tmp) as archive:
                    expanded = sum(item.file_size for item in archive.infolist() if not item.is_dir())
                    require(0 < expanded <= 4 * ARCHIVE_LIMIT, 'Garmin 原始文件为空或过大', 502)
                    require(archive.testzip() is None, 'Garmin 原始文件校验失败', 502)
                self.files.commit(file_id)
            finally:
                tmp.unlink(missing_ok=True)
        self.db.health_files.update_one({'_id': file_id, 'state': 'pending'}, {'$set': {
            'state': 'committed', 'sha256': digest, 'size': size, 'hotPath': str(path), 'committedAt': utcnow()}})
        return file_id
