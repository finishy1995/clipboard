"""Daily incremental collection for a single Garmin account. No web or analysis APIs."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from zipfile import BadZipFile
from zoneinfo import ZoneInfo

from ..core import ApiError, require, utcnow
from .garmin_api import PAGE_SIZE, GarminApi, GarminError
from .garmin_metrics import normalize
from .garmin_store import SOURCE, GarminStore

ZONE = ZoneInfo('Asia/Shanghai')
KINDS = ('summary', 'heartRate', 'hrv', 'sleep', 'spo2', 'bodyBattery', 'vo2Max')
PROFILE_FIELDS = ('userProfileId', 'userProfilePK', 'userProfilePk')
LOG = logging.getLogger(__name__)


def _profile(data: dict) -> str | None:
    return next((str(data[k]) for k in PROFILE_FIELDS if data.get(k) is not None), None)


def due_days(now: datetime, state: dict) -> tuple[str, list[str]]:
    local = now.astimezone(ZONE)
    today = local.date()
    cycle = (local - timedelta(hours=2)).date()
    last = date.fromisoformat(state['scheduledThrough']) if state.get('scheduledThrough') else None
    pending = set(state.get('pending', []))
    if last is not None and last >= cycle:
        return last.isoformat(), sorted(pending, reverse=True)

    # A missed Sunday still triggers the weekly check. Never cross the activation boundary.
    sunday = cycle - timedelta(days=(cycle.weekday() + 1) % 7)
    first = cycle - timedelta(days=2)
    if last is not None:
        first = min(first, last + timedelta(days=1))
        if sunday > last:
            first = min(first, sunday - timedelta(days=29))
    first = max(first, date.fromisoformat(state['startDate']) if state else today)
    pending.update((today - timedelta(days=i)).isoformat() for i in range((today - first).days + 1))
    return cycle.isoformat(), sorted(pending, reverse=True)


def _pause_batch(exc: Exception) -> bool:
    if isinstance(exc, GarminError):
        return exc.status in (0, 401, 403, 429) or bool(exc.retry_after)
    if isinstance(exc, ApiError):
        return exc.status in (409, 507)
    return not isinstance(exc, BadZipFile)


class GarminSync:
    def __init__(self, api: GarminApi, store: GarminStore):
        self.api, self.store = api, store
        self.state = store.db.health_sync
        self.stage = 'schedule'
        # A replacement key must belong to the same account as the prior collection.
        prior = store.db.health_raw.find_one(
            {'source': SOURCE, 'kind': {'$in': ['summary', 'heartRate', 'hrv', 'sleep', 'spo2']},
             '$or': [{f'payload.{field}': {'$ne': None}} for field in PROFILE_FIELDS]},
            {f'payload.{field}': 1 for field in PROFILE_FIELDS})
        self.profile = _profile(prior['payload']) if prior else None

    def _activities(self, day: str) -> None:
        seen = set()
        start = 0
        while True:
            self.stage = 'activities'
            rows = self.api.read('activities', day, start=start)
            if rows is None:
                return
            self.store.raw(day, 'activities', rows, str(start))
            for item in rows:
                activity_id = item.get('activityId')
                require(type(activity_id) is int and activity_id > 0 and activity_id not in seen,
                        'Garmin 运动列表编号异常或分页重复', 502)
                seen.add(activity_id)
                self.stage = 'activity'
                detail = self.api.read('activity', day, activity_id=activity_id)
                if detail:
                    require(detail.get('activityId') == activity_id, 'Garmin 运动编号不匹配', 502)
                    self.store.raw(day, 'activity', detail, str(activity_id))
                self.stage = 'archive'
                if not self.store.archive_exists('activity', str(activity_id)):
                    with self.api.download(activity_id) as stream:
                        if stream is not None:
                            self.store.archive('activity', str(activity_id), stream)
            if len(rows) < PAGE_SIZE:
                break
            start += len(rows)

    def sync_day(self, day: str) -> None:
        payloads, refs = {}, {}
        failure = None
        for kind in KINDS:
            self.stage = kind
            try:
                data = self.api.read(kind, day)
            except GarminError as exc:
                if _pause_batch(exc):
                    raise
                failure = kind, exc
                continue
            if data is None:
                continue
            if isinstance(data, dict):
                require(data.get('calendarDate') in (None, day), 'Garmin 返回了其他日期的数据', 502)
                profile = _profile(data)
                if profile is not None:
                    require(self.profile in (None, profile), 'Garmin 账号与历史数据不一致', 409)
                    self.profile = profile
            refs[kind] = self.store.raw(day, kind, data)
            payloads[kind] = data
        self.stage = 'normalize'
        daily, metrics = normalize(day, payloads)
        self.store.project(day, daily, metrics, refs)
        self._activities(day)
        if failure:
            self.stage, error = failure
            raise error

    def tick(self, now: datetime) -> None:
        key = {'_id': SOURCE}
        state = self.state.find_one(key) or {}
        if state.get('retryAt') and now < state['retryAt']:
            return
        cycle, pending = due_days(now, state)
        if not pending:
            return
        # Persist the queue and its watermark together before doing any I/O with Garmin.
        self.state.update_one(key, {
            '$setOnInsert': {'startDate': now.astimezone(ZONE).date().isoformat()},
            '$set': {'scheduledThrough': cycle, 'pending': pending, 'lastAttempt': now}}, upsert=True)
        remaining = pending.copy()
        for day in pending:
            try:
                self.sync_day(day)
            except Exception as exc:
                # Never persist/log exceptions: HTTP and database errors may include private data.
                status = exc.status if isinstance(exc, GarminError) else None
                delay = max(900, exc.retry_after) if isinstance(exc, GarminError) else 900
                failure = {'stage': self.stage, 'date': day, 'status': status, 'type': type(exc).__name__}
                self.state.update_one(key, {'$set': {'error': failure, 'retryAt': utcnow() + timedelta(seconds=delay)}})
                LOG.warning('Garmin 增量采集未完成，稍后重试 %s', failure)
                if _pause_batch(exc):
                    return
                continue
            remaining.remove(day)
            changes = {'pending': remaining}
            if not remaining:
                changes.update(lastSuccess=utcnow(), error=None, retryAt=None)
            self.state.update_one(key, {'$set': changes})
        if not remaining:
            LOG.info('Garmin 增量采集完成，核对 %d 天', len(pending))
