from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import bson
import pytest

from app.filestore import FileStore
from app.oss import ObjectInfo
from conftest import upload
from scripts.offsite_backup import Config, OffsiteBackup, check_kind, next_run, ordered_collections, verify_restore

SHANGHAI = ZoneInfo('Asia/Shanghai')


class FakeTools:
    """Plays mongodump (writes real bson from the mongomock db) and restic (snapshots real paths)."""

    def __init__(self, db):
        self.db, self.calls, self.snapshot, self.fail = db, [], [], {}
        self.drop_from_snapshot: set[str] = set()

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        tool = args[0] if args[0] == 'mongodump' else next(a for a in args if a in ('backup', 'ls', 'check'))
        if tool in self.fail:
            return subprocess.CompletedProcess(args, self.fail[tool], '', f'{tool} boom\n')
        if tool == 'mongodump':
            opts = dict(a[2:].split('=', 1) for a in args[1:] if '=' in a)
            out = Path(opts['out']) / self.db.name
            out.mkdir(parents=True, exist_ok=True)
            with (out / f"{opts['collection']}.bson").open('wb') as f:
                for doc in self.db[opts['collection']].find():
                    f.write(bson.encode(doc))
            return subprocess.CompletedProcess(args, 0, '', '')
        if tool == 'backup':
            roots = [Path(a) for a in args[args.index('backup') + 1:] if not a.startswith('-')]
            self.snapshot = [str(p) for root in roots for p in root.rglob('*')
                             if '.tmp' not in p.parts and str(p) not in self.drop_from_snapshot]
            lines = [{'message_type': 'status', 'percent_done': 1},
                     {'message_type': 'summary', 'snapshot_id': 'snap123', 'files_new': len(self.snapshot)}]
            return subprocess.CompletedProcess(args, 0, '\n'.join(json.dumps(x) for x in lines), '')
        if tool == 'ls':
            lines = [{'message_type': 'snapshot', 'paths': ['/']}] + [{'path': p} for p in self.snapshot]
            return subprocess.CompletedProcess(args, 0, '\n'.join(json.dumps(x) for x in lines), '')
        return subprocess.CompletedProcess(args, 0, '', '')

    def tool_calls(self, name):
        return [c for c in self.calls if (c[0] == name or name in c[1:])]


@pytest.fixture
def stored(client, settings):
    """Two records with attached files plus one unattached upload, written through the real API."""
    a = upload(client, b'alpha', 'a.txt')
    b = upload(client, b'bravo', 'b.txt')
    upload(client, b'orphan', 'o.txt')
    for content, fid in (('一', a['id']), ('二', b['id'])):
        assert client.post('/api/ingest', json={'content': content, 'fileIds': [fid]}).status_code == 201
    return settings.hot_root, [a, b]


def make_worker(db, tmp_path, hot_root, **overrides):
    config = Config(mongo_uri='mongodb://unused/memory_test', data_paths=(hot_root, tmp_path / 'uploads'),
                    work_dir=tmp_path / 'work', restic_options=('-o', 's3.bucket-lookup=dns'), **overrides)
    tools = FakeTools(db)
    return OffsiteBackup(config, db, tools), tools


def test_backup_dumps_in_order_snapshots_and_records(db, tmp_path, stored):
    hot_root, files = stored
    db.entries.insert_one({'_id': 1, 'content': 'v51'})
    worker, tools = make_worker(db, tmp_path, hot_root)
    record = worker.backup()

    assert record['ok'], record['error']
    dumped = [next(a for a in c if a.startswith('--collection=')).split('=')[1] for c in tools.tool_calls('mongodump')]
    assert dumped[:2] == ['documents', 'files'] and set(dumped) >= {'entries', 'upload_sessions'}
    assert record['dump']['documents'] == 2 and record['dump']['files'] == 3
    assert record['checks']['attachedFiles'] == 2 and record['snapshotId'] == 'snap123'
    backup_call = tools.tool_calls('backup')[0]
    assert backup_call[:3] == ['restic', '-o', 's3.bucket-lookup=dns']
    assert str(tmp_path / 'work' / 'dump') in backup_call and str(hot_root) in backup_call
    assert str(tmp_path / 'uploads') not in backup_call  # missing legacy dir is skipped
    assert f'--exclude={hot_root / ".tmp"}' in backup_call
    # The URI never reaches the command line, and the temporary config and dump are cleaned up.
    assert not any('mongodb://' in a for c in tools.calls for a in c)
    assert not (tmp_path / 'work' / 'dump').exists() and not (tmp_path / 'work' / 'mongodump.yaml').exists()

    saved = db.backup_runs.find_one({'_id': record['_id']})
    assert saved['kind'] == 'backup' and saved['ok'] and saved['includeDb'] and saved['finishedAt']


def test_backup_without_database_skips_dump(db, tmp_path, stored):
    hot_root, _ = stored
    worker, tools = make_worker(db, tmp_path, hot_root, include_db=False)
    record = worker.backup()
    assert record['ok'], record['error']
    assert not tools.tool_calls('mongodump') and record['dump'] is None
    assert str(tmp_path / 'work' / 'dump') not in tools.tool_calls('backup')[0]
    assert record['checks']['attachedFiles'] == 2


def test_snapshot_missing_an_attached_file_fails(db, tmp_path, stored):
    hot_root, files = stored
    worker, tools = make_worker(db, tmp_path, hot_root)
    missing = db.files.find_one({'_id': files[0]['id']})['hotPath']
    tools.drop_from_snapshot.add(missing)
    record = worker.backup()
    assert not record['ok'] and '缺少 1 个已挂载文件' in record['error'] and missing in record['error']
    assert db.backup_runs.find_one({'_id': record['_id']})['ok'] is False


def test_failures_are_recorded(db, tmp_path, stored):
    hot_root, _ = stored
    worker, tools = make_worker(db, tmp_path, hot_root)
    tools.fail['mongodump'] = 1
    record = worker.backup()
    assert not record['ok'] and record['error'].startswith('mongodump documents 失败')
    assert not tools.tool_calls('backup')

    tools.fail = {'backup': 3}
    record = worker.backup()
    assert '快照不完整' in record['error']
    assert db.backup_runs.count_documents({'ok': False}) == 2

    fatal = json.dumps({'message_type': 'exit_error', 'code': 10, 'message': 'Fatal: repository does not exist'})
    worker.runner = lambda args: subprocess.CompletedProcess(args, 10, '', fatal) if 'backup' in args else tools(args)
    assert worker.backup()['error'] == 'restic backup 失败：Fatal: repository does not exist'


def test_record_falls_back_to_file_without_database(tmp_path):
    config = Config(include_db=False, data_paths=(tmp_path,), work_dir=tmp_path / 'work')
    worker = OffsiteBackup(config, None, FakeTools(None))
    record = worker.check()
    assert record['ok']
    saved = json.loads((tmp_path / 'work' / 'last-run.json').read_text())
    assert saved['_id'] == record['_id'] and saved['kind'] == 'check'


def test_check_and_read_data_subset(db, tmp_path, stored):
    hot_root, _ = stored
    worker, tools = make_worker(db, tmp_path, hot_root)
    assert worker.check()['ok']
    assert worker.check(read_data=True)['readDataSubset'] == '5%'
    assert tools.calls[-1][-2:] == ['check', '--read-data-subset=5%']
    tools.fail['check'] = 1
    assert not worker.check()['ok']
    assert db.backup_runs.count_documents({'kind': 'check'}) == 3


def test_schedule():
    tz = SHANGHAI
    before = datetime(2026, 12, 3, 3, 0, tzinfo=tz)
    assert next_run(before, '03:25', tz) == datetime(2026, 12, 3, 3, 25, tzinfo=tz)
    after = datetime(2026, 12, 3, 3, 25, tzinfo=tz)
    assert next_run(after, '03:25', tz) == datetime(2026, 12, 4, 3, 25, tzinfo=tz)
    utc = datetime(2026, 12, 2, 20, 0, tzinfo=ZoneInfo('UTC'))  # 04:00 in Shanghai
    assert next_run(utc, '03:25', tz) == datetime(2026, 12, 4, 3, 25, tzinfo=tz)

    assert check_kind(datetime(2026, 12, 6, tzinfo=tz), 6) == 'read-data'  # first Sunday
    assert check_kind(datetime(2026, 12, 13, tzinfo=tz), 6) == 'check'
    assert check_kind(datetime(2026, 12, 7, tzinfo=tz), 6) is None


def test_ordered_collections():
    names = ['upload_sessions', 'files', 'entries', 'documents', 'system.views', 'backup_runs']
    assert ordered_collections(names) == ['documents', 'files', 'backup_runs', 'entries', 'upload_sessions']


def test_verify_restore(db, stored, settings):
    hot_root, files = stored
    store = FileStore(hot_root)
    assert verify_restore(db, store)['ok']
    assert not verify_restore(db, store, expected_documents=3)['ok']

    store.final_path(files[0]['id']).write_bytes(b'ALPHA')
    store.final_path(files[1]['id']).unlink()
    root = db.documents.find_one({'content': '一'})['_id']
    db.documents.update_one({'_id': root}, {'$set': {'status': 'superseded'}})
    db.documents.insert_one({'_id': 'doc_pending', 'rootId': 'doc_other', 'status': 'pending', 'fileIds': []})
    report = verify_restore(db, store)
    assert not report['ok']
    assert report['sha256Mismatches'] == [files[0]['id']] and report['missingFiles'] == [files[1]['id']]
    assert report['rootsWithoutActive'] == sorted([root, 'doc_other'])
    assert report['pendingVersions'] == ['doc_pending']
    assert hashlib.sha256(b'alpha').hexdigest() == db.files.find_one({'_id': files[0]['id']})['sha256']


def test_backup_verifies_oss_in_dump_and_retries_replication(db, tmp_path, stored):
    hot_root, _ = stored
    worker, tools = make_worker(db, tmp_path, hot_root)
    key = 'attachments/file_remote'
    db.files.insert_one({'_id': 'file_remote', 'docId': 'doc_old', 'state': 'committed',
                         'storageTier': 'oss', 'objectKey': key, 'objectETag': 'content-etag', 'size': 17})
    # Cover attachments referenced only from a historical version.
    db.documents.insert_many([
        {'_id': 'doc_old', 'rootId': 'doc_old', 'status': 'superseded', 'fileIds': ['file_remote'], 'version': 1},
        {'_id': 'doc_recent', 'rootId': 'doc_old', 'status': 'active', 'fileIds': [], 'version': 2},
    ])

    class Replica:
        result = None

        def head(self, object_key):
            assert object_key == key
            return self.result

    worker.replica = Replica()
    waits = []

    def replicate(delay):
        waits.append(delay)
        worker.replica.result = ObjectInfo(17, 'content-etag')

    worker.sleep = replicate
    record = worker.backup()
    assert record['ok'], record['error']
    assert waits == [5] and record['checks']['ossFiles'] == 1 and record['checks']['attachedFiles'] == 3
    assert verify_restore(db, FileStore(hot_root), worker.replica)['ok']
    assert not verify_restore(db, FileStore(hot_root))['ok']

    worker.replica.result = ObjectInfo(17, 'wrong-etag')
    mismatch = worker.backup()
    assert not mismatch['ok'] and 'ETag 不符' in mismatch['error']
    assert 'file_remote' in verify_restore(db, FileStore(hot_root), worker.replica)['ossErrors']

    def write_after_dump(args):
        if args[0] == 'restic' and 'backup' in args:
            db.documents.update_one({'_id': 'doc_recent'}, {'$set': {'fileIds': ['file_after_dump']}})
        return tools(args)

    worker.runner = write_after_dump
    worker.replica.result = None
    worker.sleep = waits.append
    missing = worker.backup()
    assert not missing['ok'] and 'OSS 副本缺少' in missing['error']
    assert waits == [5, 5, 15, 30]
    assert db.backup_runs.find_one({'_id': missing['_id']})['ok'] is False
    assert worker.backup()['error'].startswith('备份缺少 1 条已挂载文件元数据')


def test_live_schedule_and_check_frequency(db, monkeypatch):
    from datetime import timedelta
    from scripts import offsite_backup

    now = datetime(2026, 12, 7, 3, 0, tzinfo=SHANGHAI)
    assert check_kind(now, 6, 'daily') == 'check'
    assert check_kind(now, 0, 'monthly') == 'read-data'
    assert check_kind(now + timedelta(days=7), 0, 'monthly') is None
    assert check_kind(now + timedelta(days=7), 0, 'weekly') == 'check'
    worker = OffsiteBackup(Config(), db)
    calls = []
    monkeypatch.setattr(offsite_backup, 'utcnow', lambda: now)
    monkeypatch.setattr(worker, 'backup', lambda: calls.append(now))
    monkeypatch.setattr(worker, 'check', lambda read_data: calls.append(read_data))

    def sleep(seconds):
        nonlocal now
        if calls:
            raise StopIteration
        now += timedelta(seconds=seconds)
        db.task_settings.update_one({'_id': 'backup'}, {'$set': {
            'schedule': '03:01', 'checkFrequency': 'daily', 'checkWeekday': 6}}, upsert=True)
        assert now.minute <= 1

    with pytest.raises(StopIteration):
        offsite_backup.serve(worker.config, worker, sleep)
    assert calls == [datetime(2026, 12, 7, 3, 1, tzinfo=SHANGHAI), False]
