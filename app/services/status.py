"""System status for the home page: live checks plus alerts that stay until acknowledged on any device.

Alert ids are stable. Backup alerts are derived from `backup_runs`; database and storage incidents are opened
in memory (MongoDB may be the thing that is down) and copied to `status_incidents` once it is reachable.
Acknowledgements are append-only rows in `alert_acks`, keyed by alert id.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from .. import __version__
from ..config import Settings
from ..core import check_idempotency_key, iso, require, utcnow
from ..filestore import FileStore
from .calendar_worker import CalendarWorker
from .llm_usage import balance

ALERT_WINDOW = timedelta(days=30)
MAX_INCIDENTS = 50
MAX_FAILED_RUNS = 20
MAX_ACK_IDS = 100
MAX_ALERT_ID_LENGTH = 200
GB = 1024 ** 3
MB = 1024 ** 2

INCIDENTS = {
    'database': ('error', '数据库连接失败', '这段时间内记录可能无法保存或读取。'),
    'storage': ('error', '文件存储不可用', '文件目录不可写或磁盘已满，这段时间内新记录无法保存。'),
    'disk-low': ('warning', '磁盘空间不足', ''),
}


def _size(n: int) -> str:
    return f'{n / GB:.1f} GB' if n >= GB else f'{n / MB:.0f} MB'


def _check(key: str, label: str, level: str, summary: str, at: datetime | None = None,
           at_label: str | None = None) -> dict:
    return {'key': key, 'label': label, 'level': level, 'summary': summary, 'at': iso(at), 'atLabel': at_label}


def _run_time(run: dict) -> datetime:
    return run.get('finishedAt') or run['startedAt']


def _incident_alert(doc: dict) -> dict:
    return {'id': doc['_id'], 'level': doc['level'], 'title': doc['title'], 'detail': doc['detail'],
            'at': iso(doc['at']), 'resolvedAt': iso(doc.get('resolvedAt'))}


class StatusService:
    def __init__(self, db: Database, store: FileStore, settings: Settings, calendar: CalendarWorker):
        self.db, self.store, self.settings = db, store, settings
        self.calendar = calendar
        # Open incidents, plus resolved ones not yet copied to MongoDB.
        self.incidents: list[dict] = []
        self.lock = threading.Lock()

    def open_incident(self, key: str, detail: str | None = None, now: datetime | None = None) -> None:
        level, title, default_detail = INCIDENTS[key]
        with self.lock:
            if any(i['key'] == key and i['resolvedAt'] is None for i in self.incidents):
                return
            now = now or utcnow()
            self.incidents.append({'id': f'{key}:{iso(now)}', 'key': key, 'level': level, 'title': title,
                                   'detail': detail or default_detail, 'at': now, 'resolvedAt': None})
            del self.incidents[:-MAX_INCIDENTS]

    def resolve_incident(self, key: str, now: datetime | None = None) -> None:
        with self.lock:
            for incident in self.incidents:
                if incident['key'] == key and incident['resolvedAt'] is None:
                    incident['resolvedAt'] = now or utcnow()

    def report(self) -> dict:
        now = utcnow()
        alerts: list[dict] = []
        mongo = self._ping()
        checks = [self._database(mongo, now), self._storage(now), *self._backups(mongo, now, alerts),
                  self._analysis(mongo, now), *self._balance(mongo), self._calendar(mongo, now)]
        try:
            if not mongo:
                raise PyMongoError('ping failed')
            self._persist_incidents(now)
            alerts += [_incident_alert(doc) for doc in self.db.status_incidents.find(
                {'$or': [{'at': {'$gte': now - ALERT_WINDOW}}, {'resolvedAt': None}]})]
            acked = {row['_id'] for row in self.db.alert_acks.find(
                {'_id': {'$in': [alert['id'] for alert in alerts]}}, {'_id': 1})}
            alerts = [alert for alert in alerts if alert['id'] not in acked]
        except PyMongoError:
            # Without MongoDB acknowledgements cannot be read, so every known incident is shown.
            with self.lock:
                alerts += [_incident_alert({**i, '_id': i['id']}) for i in self.incidents]
        alerts.sort(key=lambda alert: alert['at'], reverse=True)
        return {'checkedAt': iso(now), 'version': __version__, 'checks': checks, 'alerts': alerts}

    def _balance(self, mongo: bool) -> list[dict]:
        if not self.settings.api_token_hashes:
            return []
        unknown = _check('balance', '模型余额', 'unknown', '数据库不可用，无法读取余额')
        if not mongo:
            return [unknown]
        try:
            info = balance(self.db)
        except PyMongoError:
            return [unknown]
        if info['quotaBlocked']:
            return [_check('balance', '模型额度', 'error', '模型服务报告额度不足，请核对账户余额和限额')]
        if info['estimatedUsd'] is None:
            return []
        summary = f"估算剩余 ${info['estimatedUsd']:.2f}，告警阈值 ${info['lowBalanceUsd']:.2f}"
        return [_check('balance', '模型余额', info['level'], summary)]

    def _calendar(self, mongo: bool, now: datetime) -> dict:
        unknown = _check('calendar', '日历同步', 'unknown', '数据库不可用，无法读取同步记录')
        if not mongo:
            return unknown
        try:
            info = self.calendar.status()
        except PyMongoError:
            return unknown
        counts = info['counts'] or {}
        if not info['configured']:
            level, detail = 'disabled', '未配置 Google 日历凭据'
        elif info['paused']:
            level, detail = 'disabled', '已关闭自动同步'
        elif info['running']:
            level, detail = 'running', '正在同步 Google 日历'
        elif info['error']:
            level, detail = 'error', info['error']
        elif not info['lastSuccess']:
            level, detail = 'unknown', '等待首次同步'
        elif info['lastSuccess'] <= iso(now - timedelta(days=2)):
            level, detail = 'warning', '已满 2 天未成功同步'
        else:
            level = 'ok'
            detail = (f"新增 {counts.get('created', 0)} 条，更新 {counts.get('updated', 0)} 条，"
                      f"排除 {counts.get('excluded', 0)} 个日历")
        return _check('calendar', '日历同步', level, detail) | {
            'at': info['lastAttempt'], 'atLabel': '上次尝试', 'lastSuccess': info['lastSuccess'],
            'schedule': info['schedule'], 'timezone': info['timezone']}

    def record_analysis_run(self, ok: object, key: str | None) -> dict:
        require(isinstance(ok, bool), 'ok 必须是布尔值')
        run_id = check_idempotency_key(key)
        require(run_id is not None, '需要 Idempotency-Key')
        runs = self.db.analysis_runs
        row = {'_id': run_id, 'ok': ok, 'finishedAt': utcnow()}
        try:
            runs.insert_one(row)
        except DuplicateKeyError:
            row = runs.find_one({'_id': run_id})
            require(row is not None and row['ok'] == ok, '同一 Idempotency-Key 已记录不同的整理结果', 409)
        return {'ok': row['ok'], 'finishedAt': iso(row['finishedAt'])}

    def _analysis(self, mongo: bool, now: datetime) -> dict:
        unknown = _check('analysis', 'AI 助理', 'unknown', '数据库不可用，无法读取整理记录')
        if not mongo:
            return unknown
        runs = self.db.analysis_runs
        newest = [('finishedAt', DESCENDING)]
        try:
            latest = runs.find_one(sort=newest)
            if latest is None:
                return _check('analysis', 'AI 助理', 'unknown', '还没有整理执行记录')
            last_ok = latest if latest['ok'] else runs.find_one({'ok': True}, sort=newest)
            reference = last_ok or runs.find_one(sort=[('finishedAt', ASCENDING)])
        except PyMongoError:
            return unknown

        age = now - reference['finishedAt']
        if age >= timedelta(days=7):
            level, summary = 'error', '已满 7 天未成功整理'
        elif age >= timedelta(days=2):
            level, summary = 'warning', '已满 2 天未成功整理'
        elif last_ok is None:
            level, summary = 'unknown', '还没有成功整理'
        else:
            level, summary = 'ok', '最近两天内有成功整理'
        if not latest['ok']:
            summary += '，上次执行失败'
        return _check('analysis', 'AI 助理', level, summary, latest['finishedAt'], '上次执行')

    def acknowledge(self, ids: object) -> int:
        require(isinstance(ids, list) and 0 < len(ids) <= MAX_ACK_IDS, f'ids 必须是 1 到 {MAX_ACK_IDS} 个告警 ID')
        require(all(isinstance(i, str) and 0 < len(i) <= MAX_ALERT_ID_LENGTH for i in ids), '告警 ID 无效')
        now = utcnow()
        unique = list(dict.fromkeys(ids))
        for alert_id in unique:
            self.db.alert_acks.update_one({'_id': alert_id}, {'$setOnInsert': {'ackedAt': now}}, upsert=True)
        return len(unique)

    def _persist_incidents(self, now: datetime) -> None:
        with self.lock:
            snapshot = [dict(i) for i in self.incidents]
        incidents = self.db.status_incidents
        for i in snapshot:
            incidents.update_one({'_id': i['id']}, {
                '$setOnInsert': {key: i[key] for key in ('key', 'level', 'title', 'detail', 'at')},
                '$set': {'resolvedAt': i['resolvedAt']}}, upsert=True)
        # Incidents left open by a previous process are closed once their check passes here.
        open_keys = [i['key'] for i in snapshot if i['resolvedAt'] is None]
        incidents.update_many({'resolvedAt': None, 'key': {'$nin': open_keys}}, {'$set': {'resolvedAt': now}})
        saved = {i['id'] for i in snapshot if i['resolvedAt'] is not None}
        with self.lock:
            self.incidents = [i for i in self.incidents if i['id'] not in saved]

    def _ping(self) -> bool:
        try:
            self.db.command('ping')
            return True
        except PyMongoError:
            return False

    def _database(self, mongo: bool, now: datetime) -> dict:
        if not mongo:
            self.open_incident('database', now=now)
            return _check('database', '数据库', 'error', '无法连接 MongoDB')
        self.resolve_incident('database', now)
        return _check('database', '数据库', 'ok', '连接正常')

    def _storage(self, now: datetime) -> dict:
        try:
            writable = self.store.writable()
            free = self.store.free_bytes() if writable else 0
        except OSError:
            writable, free = False, 0
        if not writable or free <= 0:
            self.open_incident('storage', now=now)
            return _check('storage', '文件存储', 'error', '文件目录不可写' if not writable else '磁盘已满')
        self.resolve_incident('storage', now)
        minimum = self.settings.hot_disk_min_free_bytes
        if free < minimum:
            self.open_incident('disk-low', f'剩余 {_size(free)}，低于 {_size(minimum)}。', now)
            return _check('storage', '文件存储', 'warning', f'剩余 {_size(free)}，低于 {_size(minimum)}')
        self.resolve_incident('disk-low', now)
        return _check('storage', '文件存储', 'ok', f'剩余 {_size(free)}')

    def _backups(self, mongo: bool, now: datetime, alerts: list[dict]) -> list[dict]:
        unknown = [_check('backup', '异地备份', 'unknown', '数据库不可用，无法读取备份记录'),
                   _check('backup-check', '备份完整性检查', 'unknown', '数据库不可用，无法读取检查记录')]
        if not mongo:
            return unknown
        runs = self.db.backup_runs
        newest = [('startedAt', DESCENDING)]
        try:
            latest = runs.find_one({'kind': 'backup'}, sort=newest)
            last_ok = runs.find_one({'kind': 'backup', 'ok': True}, sort=newest)
            last_check = runs.find_one({'kind': 'check'}, sort=newest)
            last_check_ok = runs.find_one({'kind': 'check', 'ok': True}, sort=newest)
            failed = list(runs.find({'ok': False, 'startedAt': {'$gte': now - ALERT_WINDOW}},
                                    sort=newest, limit=MAX_FAILED_RUNS))
        except PyMongoError:
            return unknown

        for run in failed:
            fixed_by = last_ok if run.get('kind') == 'backup' else last_check_ok
            fixed = fixed_by is not None and fixed_by['startedAt'] > run['startedAt']
            alerts.append({'id': run['_id'], 'level': 'error',
                           'title': '异地备份失败' if run.get('kind') == 'backup' else '备份完整性检查失败',
                           'detail': run.get('error') or '未知错误', 'at': iso(_run_time(run)),
                           'resolvedAt': iso(_run_time(fixed_by)) if fixed else None})

        hours = self.settings.backup_max_age_hours
        max_age = timedelta(hours=hours)
        if latest is None:
            backup = _check('backup', '异地备份', 'unknown', '还没有备份记录')
        else:
            stale = last_ok is None or _run_time(last_ok) < now - max_age
            if stale:
                alerts.append({'id': f"backup-stale:{last_ok['_id'] if last_ok else 'never'}", 'level': 'warning',
                               'title': f'超过 {hours} 小时没有成功的异地备份',
                               'detail': '请检查 memory-backup 容器是否在运行，以及最近的备份记录。',
                               'at': iso(_run_time(last_ok) + max_age if last_ok else latest['startedAt']),
                               'resolvedAt': None})
            if not latest.get('ok'):
                backup = _check('backup', '异地备份', 'error', latest.get('error') or '最近一次备份失败',
                                _run_time(latest), '失败于')
            elif stale:
                backup = _check('backup', '异地备份', 'warning', f'超过 {hours} 小时没有成功的备份',
                                _run_time(last_ok), '最近成功')
            else:
                backup = _check('backup', '异地备份', 'ok', '最近一次备份成功', _run_time(latest), '完成于')

        if last_check is None:
            check = _check('backup-check', '备份完整性检查', 'unknown', '还没有检查记录')
        elif last_check.get('ok'):
            check = _check('backup-check', '备份完整性检查', 'ok', '最近一次检查通过', _run_time(last_check), '完成于')
        else:
            check = _check('backup-check', '备份完整性检查', 'error', last_check.get('error') or '最近一次检查失败',
                           _run_time(last_check), '失败于')
        return [backup, check]
