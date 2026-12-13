"""Off-site backup worker: optional mongodump plus one encrypted restic snapshot in S3-compatible storage.

Runs in the backup container (backup/Dockerfile) without stopping writes. Files exist before their
metadata is attached. Backups verify local paths in the snapshot and OSS objects in the replica.
Every run, successful or not, is appended to the `backup_runs` collection.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import bson
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.core import ApiError, iso, new_id, utcnow
from app.db import connect
from app.filestore import FileStore
from app.oss import OssConfig, OssStore

# A file row is inserted before any version references it, so dumping documents before files
# guarantees every referenced row is in the dump. Other collections follow in name order.
FIRST_COLLECTIONS = ('documents', 'files')
RESTIC_PARTIAL = 3
SCHEDULER_TICK = 30

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


class BackupError(Exception):
    pass


def run_command(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, '').strip().lower()
    return default if raw == '' else raw in ('1', 'true', 'yes', 'on')


def _last_line(text: str | None) -> str:
    lines = [line for line in (text or '').strip().splitlines() if line.strip()]
    if not lines:
        return '未知错误'
    try:
        # restic --json reports fatal errors as {"message_type": "exit_error", "message": ...}.
        message = json.loads(lines[-1])
    except ValueError:
        return lines[-1]
    return str(message.get('message', lines[-1])).strip() if isinstance(message, dict) else lines[-1]


@dataclass(frozen=True)
class Config:
    mongo_uri: str = ''
    include_db: bool = True
    backup_time: str = '03:25'
    timezone: str = 'Asia/Shanghai'
    data_paths: tuple[Path, ...] = (Path('/data/hot/files'), Path('/data/uploads'))
    work_dir: Path = Path('/work')
    restic_options: tuple[str, ...] = ()
    check_weekday: int = 6
    read_data_subset: str = '5%'
    host: str = 'memory'
    oss_replica: OssConfig | None = None

    @classmethod
    def from_env(cls) -> 'Config':
        paths = os.environ.get('BACKUP_PATHS', '/data/hot/files,/data/uploads')
        return cls(
            mongo_uri=os.environ.get('MONGO_URI', ''),
            include_db=_flag('BACKUP_INCLUDE_DB', True),
            backup_time=os.environ.get('BACKUP_TIME', '03:25'),
            timezone=os.environ.get('TIMEZONE', 'Asia/Shanghai'),
            data_paths=tuple(Path(p.strip()) for p in paths.split(',') if p.strip()),
            work_dir=Path(os.environ.get('BACKUP_WORK_DIR', '/work')),
            restic_options=tuple(shlex.split(os.environ.get('BACKUP_RESTIC_OPTIONS', ''))),
            check_weekday=int(os.environ.get('BACKUP_CHECK_WEEKDAY', '6')),
            read_data_subset=os.environ.get('BACKUP_READ_DATA_SUBSET', '5%'),
            host=os.environ.get('BACKUP_HOST', 'memory'),
            oss_replica=OssConfig.from_env('BACKUP_OSS'),
        )


def ordered_collections(names: Sequence[str]) -> list[str]:
    rest = sorted(n for n in names if n not in FIRST_COLLECTIONS and not n.startswith('system.'))
    return [n for n in FIRST_COLLECTIONS if n in names] + rest


def next_run(now: datetime, at: str, tz: ZoneInfo) -> datetime:
    hour, minute = (int(part) for part in at.split(':'))
    local = now.astimezone(tz)
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > local else target + timedelta(days=1)


def check_kind(day: datetime, check_weekday: int, frequency: str = 'weekly') -> str | None:
    """Keep the monthly data sample on the first selected weekday at every frequency."""
    if day.weekday() == check_weekday and day.day <= 7:
        return 'read-data'
    if frequency == 'daily' or (frequency == 'weekly' and day.weekday() == check_weekday):
        return 'check'
    return None


def _json_default(value: object) -> object:
    if isinstance(value, datetime):
        return iso(value)
    return str(value)


def oss_problem(row: dict, replica: OssStore | None) -> str | None:
    if replica is None:
        return '未配置 OSS 校验桶'
    if not row.get('objectKey') or not row.get('objectETag'):
        return '缺少 OSS 对象路径或 ETag'
    try:
        found = replica.head(row['objectKey'])
    except ApiError as exc:
        return exc.message
    if found is None:
        return 'missing'
    if found.size != row['size'] or found.etag != row['objectETag']:
        return 'OSS 对象大小或 ETag 不符'
    return None


class OffsiteBackup:
    def __init__(self, config: Config, db: Database | None, runner: Runner = run_command, *,
                 replica: OssStore | None = None, sleep: Callable[[float], None] = time.sleep):
        self.config, self.db, self.runner = config, db, runner
        self.replica = replica if replica is not None else OssStore(config.oss_replica) if config.oss_replica else None
        self.sleep = sleep

    @property
    def dump_root(self) -> Path:
        return self.config.work_dir / 'dump'

    def restic(self, *args: str) -> subprocess.CompletedProcess:
        result = self.runner(['restic', *self.config.restic_options, *args])
        if result.returncode == RESTIC_PARTIAL and args[0] == 'backup':
            raise BackupError('restic backup 有文件无法读取，快照不完整：' + _last_line(result.stderr))
        if result.returncode:
            raise BackupError(f'restic {args[0]} 失败：' + _last_line(result.stderr))
        return result

    def dump(self) -> dict[str, int]:
        """mongodump one collection at a time in a fixed order; returns documents per collection."""
        if self.db is None:
            raise BackupError('BACKUP_INCLUDE_DB 为 true 时必须设置 MONGO_URI')
        names = ordered_collections(self.db.list_collection_names())
        expected = self.db.documents.count_documents({}) if 'documents' in names else 0
        shutil.rmtree(self.dump_root, ignore_errors=True)
        self.dump_root.mkdir(parents=True)
        # The URI goes in a 0600 config file so the password never shows up in a process listing.
        config_file = self.config.work_dir / 'mongodump.yaml'
        fd = os.open(config_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write('uri: ' + json.dumps(self.config.mongo_uri) + '\n')
        try:
            for name in names:
                result = self.runner(['mongodump', f'--config={config_file}', f'--collection={name}',
                                      f'--out={self.dump_root}', '--quiet'])
                if result.returncode:
                    raise BackupError(f'mongodump {name} 失败：' + _last_line(result.stderr))
        finally:
            config_file.unlink(missing_ok=True)

        counts = {}
        for name in names:
            path = self.dump_root / self.db.name / f'{name}.bson'
            if not path.is_file():
                raise BackupError(f'mongodump 没有生成 {name}.bson')
            try:
                with path.open('rb') as f:
                    counts[name] = sum(1 for _ in bson.decode_file_iter(f))
            except Exception as e:
                raise BackupError(f'{name}.bson 无法解析：{e}') from None
        # Versions are never deleted, so the dump can only have more than the count taken before it.
        if counts.get('documents', 0) < expected:
            raise BackupError(f"documents 导出 {counts.get('documents', 0)} 条，少于导出前的 {expected} 条")
        return counts

    def snapshot(self, paths: Sequence[Path]) -> dict:
        excludes = [f'--exclude={p / ".tmp"}' for p in self.config.data_paths]
        result = self.restic('backup', '--json', f'--host={self.config.host}', '--tag=daily',
                             *excludes, *(str(p) for p in paths))
        for line in result.stdout.splitlines():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if message.get('message_type') == 'summary' and message.get('snapshot_id'):
                return message
        raise BackupError('restic backup 没有返回快照 ID')

    def referenced_files(self, dump_counts: dict[str, int] | None) -> list[dict]:
        if self.db is None:
            if self.replica is not None:
                raise BackupError('校验 OSS 附件需要设置 MONGO_URI')
            return []
        if dump_counts is None:
            documents = self.db.documents.find({}, {'fileIds': 1})
            files = self.db.files.find({'state': 'committed', 'docId': {'$ne': None}})
            ids = {fid for doc in documents for fid in doc.get('fileIds', [])}
            rows = {row['_id']: row for row in files if row['_id'] in ids}
        else:
            root = self.dump_root / self.db.name
            ids = set()
            if 'documents' in dump_counts:
                with (root / 'documents.bson').open('rb') as stream:
                    ids = {fid for doc in bson.decode_file_iter(stream) for fid in doc.get('fileIds', [])}
            rows = {}
            if ids and 'files' in dump_counts:
                with (root / 'files.bson').open('rb') as stream:
                    rows = {row['_id']: row for row in bson.decode_file_iter(stream)
                            if row['_id'] in ids and row['state'] == 'committed' and row.get('docId')}
        if missing := sorted(ids - rows.keys()):
            raise BackupError(f'备份缺少 {len(missing)} 条已挂载文件元数据，例如 ' + '、'.join(missing[:5]))
        return list(rows.values())

    def verify(self, snapshot_id: str, dump_counts: dict[str, int] | None) -> dict:
        """Verify each referenced attachment in the dump against its backup location."""
        listed = set()
        for line in self.restic('ls', '--json', snapshot_id).stdout.splitlines():
            try:
                node = json.loads(line)
            except ValueError:
                continue
            if isinstance(node, dict) and 'path' in node:
                listed.add(node['path'])
        missing_dump = [name for name in dump_counts or {}
                        if str(self.dump_root / self.db.name / f'{name}.bson') not in listed]
        if missing_dump:
            raise BackupError('快照缺少数据库导出：' + '、'.join(missing_dump))
        rows = self.referenced_files(dump_counts)
        remote = [row for row in rows if row.get('storageTier') == 'oss']
        missing = [row.get('hotPath') or row['_id'] for row in rows
                   if row.get('storageTier') != 'oss' and row.get('hotPath') not in listed]
        if missing:
            raise BackupError(f'快照缺少 {len(missing)} 个已挂载文件，例如 ' + '、'.join(missing[:5]))
        self.verify_replica(remote)
        return {'attachedFiles': len(rows), 'ossFiles': len(remote), 'listedPaths': len(listed)}

    def verify_replica(self, rows: list[dict]) -> None:
        pending = rows
        for delay in (0, 5, 15, 30):
            if not pending:
                return
            if delay:
                self.sleep(delay)
            missing = []
            for row in pending:
                problem = oss_problem(row, self.replica)
                if problem == 'missing':
                    missing.append(row)
                elif problem:
                    raise BackupError(f'OSS 副本校验失败（{row["_id"]}）：{problem}')
            pending = missing
        if pending:
            raise BackupError(f'OSS 副本缺少 {len(pending)} 个已挂载对象，例如 '
                              + '、'.join(row['_id'] for row in pending[:5]))

    def backup(self) -> dict:
        record = dict(_id=new_id('bkp'), kind='backup', startedAt=utcnow(), finishedAt=None, ok=False,
                      includeDb=self.config.include_db, snapshotId=None, dump=None, summary=None,
                      checks=None, error=None)
        try:
            paths = []
            if self.config.include_db:
                record['dump'] = self.dump()
                paths.append(self.dump_root)
            paths += [p for p in self.config.data_paths if p.is_dir()]
            if not any(p != self.dump_root for p in paths):
                raise BackupError('找不到要备份的文件目录：' + '、'.join(str(p) for p in self.config.data_paths))
            summary = self.snapshot(paths)
            record['snapshotId'] = summary['snapshot_id']
            record['summary'] = {key: summary.get(key) for key in (
                'files_new', 'files_changed', 'files_unmodified', 'data_added', 'data_added_packed',
                'total_files_processed', 'total_bytes_processed', 'total_duration')}
            record['checks'] = self.verify(summary['snapshot_id'], record['dump'])
            record['ok'] = True
        except BackupError as e:
            record['error'] = str(e)
        except Exception as e:
            record['error'] = f'备份异常：{type(e).__name__}: {e}'
        finally:
            shutil.rmtree(self.dump_root, ignore_errors=True)
            record['finishedAt'] = utcnow()
        self.record(record)
        return record

    def check(self, read_data: bool = False) -> dict:
        args = ['check'] + ([f'--read-data-subset={self.config.read_data_subset}'] if read_data else [])
        record = dict(_id=new_id('bkp'), kind='check', startedAt=utcnow(), finishedAt=None, ok=False,
                      readDataSubset=self.config.read_data_subset if read_data else None, error=None)
        try:
            self.restic(*args)
            record['ok'] = True
        except BackupError as e:
            record['error'] = str(e)
        except Exception as e:
            record['error'] = f'检查异常：{type(e).__name__}: {e}'
        record['finishedAt'] = utcnow()
        self.record(record)
        return record

    def record(self, record: dict) -> None:
        """Append-only run log; falls back to a file when MongoDB cannot be written."""
        line = json.dumps(record, default=_json_default, ensure_ascii=False)
        print(line, flush=True)
        try:
            if self.db is None:
                raise RuntimeError('未设置 MONGO_URI')
            self.db.backup_runs.insert_one(dict(record))
        except Exception as e:
            print(f'写入 backup_runs 失败：{e}', file=sys.stderr, flush=True)
            self.config.work_dir.mkdir(parents=True, exist_ok=True)
            (self.config.work_dir / 'last-run.json').write_text(line + '\n', encoding='utf-8')


def verify_restore(db: Database, store: FileStore, oss: OssStore | None = None, *,
                   expected_documents: int | None = None) -> dict:
    """Read-only check of a restored copy: attached files match their sha256, every record has a current version."""
    report = dict(documents=0, expectedDocuments=expected_documents, files=0,
                  missingFiles=[], sizeMismatches=[], sha256Mismatches=[],
                  missingFileRows=[], rootsWithoutActive=[], pendingVersions=[], ossFiles=0, ossErrors={})
    active_roots, roots, ids = set(), set(), set()
    for doc in db.documents.find({}, {'rootId': 1, 'status': 1, 'fileIds': 1}):
        report['documents'] += 1
        root = doc.get('rootId', doc['_id'])
        roots.add(root)
        ids.update(doc.get('fileIds', []))
        if doc.get('status') == 'active':
            active_roots.add(root)
        elif doc.get('status') == 'pending':
            report['pendingVersions'].append(doc['_id'])
    for row in db.files.find({'docId': {'$ne': None}, 'state': 'committed'}):
        file_id = row['_id']
        if file_id not in ids:
            continue
        ids.remove(file_id)
        report['files'] += 1
        if row.get('storageTier') == 'oss':
            report['ossFiles'] += 1
            if problem := oss_problem(row, oss):
                report['ossErrors'][file_id] = '缺少 OSS 对象' if problem == 'missing' else problem
            continue
        path = store.final_path(file_id)
        if not path.is_file():
            report['missingFiles'].append(file_id)
        elif path.stat().st_size != row['size']:
            report['sizeMismatches'].append(file_id)
        elif row.get('sha256') and FileStore.sha256(path) != row['sha256']:
            report['sha256Mismatches'].append(file_id)
    report['missingFileRows'] = sorted(ids)
    report['rootsWithoutActive'] = sorted(roots - active_roots)
    # Pending versions are rolled forward by the app on startup, so they are reported but not fatal.
    counts_match = expected_documents is None or report['documents'] == expected_documents
    report['ok'] = counts_match and not any(report[key] for key in (
        'missingFiles', 'sizeMismatches', 'sha256Mismatches', 'missingFileRows', 'rootsWithoutActive', 'ossErrors'))
    return report


def serve(config: Config, worker: OffsiteBackup, sleep: Callable[[float], None] = time.sleep) -> None:
    tz = ZoneInfo(config.timezone)
    plan = {}
    previous = utcnow()
    target = None
    last_day = None
    while True:
        if worker.db is not None:
            try:
                plan = worker.db.task_settings.find_one({'_id': 'backup'}) or {}
            except PyMongoError:
                print('无法读取备份设置，沿用上次计划', flush=True)
        schedule = plan.get('schedule', config.backup_time)
        # Keep an absolute deadline across host sleep. Recalculate from the previous poll on changes.
        if target is None or schedule != target.strftime('%H:%M'):
            target = next_run(previous, schedule, tz)
            if target.date() == last_day:
                target += timedelta(days=1)
            print(f'下次备份：{target.isoformat()}', flush=True)
        previous = utcnow()
        remaining = (target - previous).total_seconds()
        if remaining > 0:
            sleep(min(remaining, SCHEDULER_TICK))
            continue
        worker.backup()
        kind = check_kind(target, plan.get('checkWeekday', config.check_weekday), plan.get('checkFrequency', 'weekly'))
        if kind:
            worker.check(read_data=kind == 'read-data')
        last_day = target.date()
        previous = utcnow()
        target = None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Memory 异地备份（mongodump + restic）')
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='常驻，每天按 BACKUP_TIME 备份')
    run.add_argument('--once', action='store_true', help='立即备份一次后退出')
    check = sub.add_parser('check', help='restic check')
    check.add_argument('--read-data', action='store_true', help='同时抽查 BACKUP_READ_DATA_SUBSET 比例的数据')
    restore = sub.add_parser('verify-restore', help='校验恢复后的数据库与文件（只读）')
    restore.add_argument('--expected-documents', type=int, help='所选备份的 dump.documents 条数')
    restore.add_argument('--hot-root', required=True, type=Path, help='恢复出来的 hot/files 目录')
    restore.add_argument('--mongo-uri', default=os.environ.get('MONGO_URI', ''), help='恢复后的数据库 URI')
    args = parser.parse_args(argv)

    if args.command == 'verify-restore':
        config = OssConfig.from_env('BACKUP_OSS')
        report = verify_restore(connect(args.mongo_uri), FileStore(args.hot_root), OssStore(config) if config else None,
                                expected_documents=args.expected_documents)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report['ok'] else 1

    config = Config.from_env()
    worker = OffsiteBackup(config, connect(config.mongo_uri) if config.mongo_uri else None)
    if args.command == 'check':
        return 0 if worker.check(read_data=args.read_data)['ok'] else 1
    if args.once:
        return 0 if worker.backup()['ok'] else 1
    serve(config, worker)
    return 0


if __name__ == '__main__':
    sys.exit(main())
