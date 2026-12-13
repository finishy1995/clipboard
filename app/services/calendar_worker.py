"""One in-process calendar scheduler for the single uvicorn worker."""
from __future__ import annotations

import hashlib
import json
import logging
from calendar import monthrange
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

import regex
from pymongo.database import Database

from ..config import Settings
from ..core import ApiError, iso, require, text_terms, utcnow, validate_schedule
from .analysis import AnalysisService
from .google_calendar import ExpiredCursor, GoogleCalendar, legacy_record, record
from .ingest import IngestService


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def two_months_before(day: datetime) -> datetime:
    year, month = divmod(day.year * 12 + day.month - 3, 12)
    month += 1
    return day.replace(year=year, month=month, day=min(day.day, monthrange(year, month)[1]))


class Paused(Exception):
    pass


class CalendarWorker:
    def __init__(self, db: Database, settings: Settings, ingest: IngestService, analysis: AnalysisService):
        self.credentials = settings.google_calendar_credentials
        self.calendar_id = settings.google_calendar_id
        self.zone = ZoneInfo(settings.timezone)
        self.state = db.calendar_worker
        self.links = db.calendar_events
        self.ingest, self.analysis = ingest, analysis
        self.stop = Event()
        self.wake = Event()
        self.lock = Lock()
        self.thread = Thread(target=self._loop, name='google-calendar', daemon=True)

    def _backfill_sources(self) -> None:
        # Upgrade only the link, using the last synced text even if a local edit followed.
        for link in self.links.find({'calendarName': {'$exists': False}}):
            doc = self.ingest.documents.find_one(
                {'rootId': link['rootId'], 'source.kind': 'google_calendar',
                 'status': {'$in': ['active', 'superseded']}}, sort=[('version', -1)])
            if not doc or digest(doc['content']) != link['fingerprint']:
                continue
            if legacy := legacy_record(doc):
                content, metadata = legacy
                self.links.update_one({'_id': link['_id'], 'fingerprint': link['fingerprint']},
                                      {'$set': {**metadata, 'fingerprint': digest(content)}})

    def start(self) -> None:
        self._backfill_sources()
        if self.credentials:
            self.thread.start()

    def close(self) -> None:
        self.stop.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join()

    def status(self) -> dict:
        row = self.state.find_one({'_id': 'settings'}) or {}
        return dict(configured=bool(self.credentials), running=self.lock.locked(),
                    paused=row.get('paused', False), excludePatterns=row.get('excludePatterns', []),
                    timezone=self.zone.key, schedule=row.get('schedule', '02:20'), lastSuccess=iso(row.get('lastSuccess')),
                    lastAttempt=iso(row.get('lastAttempt')), error=row.get('error'), counts=row.get('counts'))

    def configure(self, payload: dict) -> dict:
        require(payload and payload.keys() <= {'paused', 'excludePatterns', 'schedule'}, '请提供有效的日历设置')
        if 'schedule' in payload:
            validate_schedule(payload['schedule'])
        if 'paused' in payload:
            require(type(payload['paused']) is bool, 'paused 必须为布尔值')
        if 'excludePatterns' in payload:
            patterns = text_terms(payload['excludePatterns'], 'excludePatterns')
            try:
                for pattern in patterns:
                    regex.compile(pattern)
            except (regex.error, OverflowError, RecursionError):
                raise ApiError(400, '日历过滤正则无效')
            payload['excludePatterns'] = patterns
        self.state.update_one({'_id': 'settings'}, {'$set': payload}, upsert=True)
        self.wake.set()
        return self.status()

    def _loop(self) -> None:
        while not self.stop.is_set():
            self.wake.clear()
            try:
                self.tick(utcnow())
            except Exception:
                logging.getLogger(__name__).error('Google 日历调度失败，稍后重试')
            self.wake.wait(30)

    def tick(self, now: datetime) -> None:
        local = now.astimezone(self.zone)
        row = self.state.find_one({'_id': 'settings'}) or {}
        if local.strftime('%H:%M') < row.get('schedule', '02:20'):
            return
        if row.get('paused') or row.get('successDay') == local.date().isoformat():
            return
        if row.get('error') and now - row['lastAttempt'] < timedelta(minutes=15):
            return
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.state.update_one({'_id': 'settings'}, {'$set': {'lastAttempt': now}}, upsert=True)
            counts = {'created': 0, 'updated': 0, 'excluded': 0}
            try:
                self._sync(local, counts)
            except Paused:
                return
            except Exception as exc:
                # HTTP exceptions can include URLs and private calendar identifiers.
                error = exc.message if isinstance(exc, ApiError) else '日历同步失败，请检查网络、凭据和存储'
                result = {'error': error, 'counts': counts}
            else:
                result = {'error': None, 'counts': counts, 'lastSuccess': utcnow(),
                          'successDay': local.date().isoformat()}
            self.state.update_one({'_id': 'settings'}, {'$set': result})
        finally:
            self.lock.release()

    def _check(self) -> None:
        if self.stop.is_set() or self.wake.is_set():
            raise Paused

    def _sync(self, local: datetime, counts: dict) -> None:
        self._check()
        patterns = [regex.compile(p) for p in self.status()['excludePatterns']]
        google = GoogleCalendar(self.credentials)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        failure = None
        found = False
        for calendar in google.calendars(self.calendar_id):
            found = True
            self._check()
            name = calendar.get('summaryOverride') or calendar['summary']
            if any(pattern.search(name, timeout=0.05) for pattern in patterns):
                counts['excluded'] += 1
                continue
            try:
                self._calendar(google, calendar['id'], name, midnight, counts)
            except Paused:
                raise
            except Exception as exc:
                failure = exc
        require(found, '没有可读取的日历，请检查共享权限或配置 GOOGLE_CALENDAR_ID', 502)
        if failure:
            raise failure

    def _calendar(self, google: GoogleCalendar, cid: str, name: str, today: datetime, counts: dict) -> None:
        key = {'_id': digest(cid)}
        row = self.state.find_one(key) or {}
        since = row.get('since', two_months_before(today).isoformat())
        if not row:
            self.state.update_one(key, {'$setOnInsert': {'since': since}}, upsert=True)
        token = row.get('token')
        while True:
            next_token = None
            params = {'syncToken': token} if token else {'timeMin': since}
            try:
                for page in google.events(cid, showDeleted='true', **params):
                    self._check()
                    for event in page.get('items', []):
                        if event.get('status') == 'cancelled':
                            # Google may send only the deleted series ID.
                            series = digest(cid, event['id'])
                            for link in self.links.find({'series': series, 'cancelled': False}):
                                self._apply(cid, name, event, counts, identity=link['_id'])
                        if not event.get('recurrence'):
                            self._apply(cid, name, event, counts)
                    next_token = page.get('nextSyncToken')
                require(next_token, '日历同步游标缺失', 502)
                break
            except ExpiredCursor:
                if not token:
                    raise
                token = None

        # Expand only a finite window of recurring instances, including missed days.
        start = row.get('lastDay', since)
        end = (today + timedelta(days=30)).isoformat()
        for page in google.events(cid, singleEvents='true', timeMin=start, timeMax=end):
            self._check()
            for event in page.get('items', []):
                if event.get('recurringEventId'):
                    self._apply(cid, name, event, counts)
        self.state.update_one(key, {'$set': {'since': since, 'token': next_token,
                                             'lastDay': today.isoformat()}}, upsert=True)

    def _apply(self, cid: str, name: str, event: dict, counts: dict, *,
               identity: str | None = None) -> None:
        self._check()
        if event.get('status') != 'cancelled' and event.get('summary') == 'Home' and 'date' in event.get('start', {}):
            return
        identity = identity or digest(cid, event['id'])
        link = self.links.find_one({'_id': identity})
        # A crash can leave the first document committed before its target or link.
        if not link and (first := self.ingest.existing('gcal:' + identity)):
            require(first['source']['kind'] == 'google_calendar', '日历记录标识冲突', 409)
            link = {'rootId': first['rootId'], 'title': first['content'].splitlines()[0], 'fingerprint': None}
        metadata = {'calendarName': name, 'eventUrl': event.get('htmlLink')}
        if event.get('status') == 'cancelled':
            if not link or link.get('cancelled'):
                return
            metadata['eventUrl'] = link.get('eventUrl')
            title = link['title']
            content, target = '已取消：' + title, None
        else:
            title = event.get('summary') or '（无标题）'
            content, target = record(event, self.zone)
        fingerprint = digest(content)
        if link and link['fingerprint'] == fingerprint:
            if any(link.get(k) != v for k, v in metadata.items()):
                self.links.update_one({'_id': identity}, {'$set': metadata})
            return

        source = {'kind': 'google_calendar', 'channel': 'google_calendar'}
        if not link:
            doc, created = self.ingest.ingest(content, [], key='gcal:' + identity, **source)
            action = 'created'
        else:
            root = link['rootId']
            self.ingest.finish_pending(root)
            current = self.ingest.documents.find_one({'rootId': root, 'status': 'active'})
            require(current, '日历关联记录不存在', 409)
            key = 'gcal:' + digest(identity, current['_id'], fingerprint)
            doc, created = self.ingest.revise(root, content, current['_id'], key=key, **source)
            action = 'updated'
        self.analysis.put_target_time(doc['rootId'], {'versionId': doc['_id'], 'targetTime': target})
        fields = dict(rootId=doc['rootId'], fingerprint=fingerprint, title=title, cancelled=target is None, **metadata)
        if event.get('recurringEventId'):
            fields['series'] = digest(cid, event['recurringEventId'])
        self.links.replace_one({'_id': identity}, fields, upsert=True)
        if created:
            counts[action] += 1
