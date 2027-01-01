"""Owner-facing settings for the existing, independently scheduled tasks."""
from __future__ import annotations

from pymongo.database import Database

from ..config import Settings
from ..core import require, utcnow, validate_schedule
from .calendar_worker import CalendarWorker


class TaskSettings:
    def __init__(self, db: Database, calendar: CalendarWorker, config: Settings):
        self.db, self.calendar, self.config = db, calendar, config
        self.settings = db.task_settings

    def _analysis_time(self) -> str:
        row = self.settings.find_one({'_id': 'analysis'}) or {}
        return row.get('schedule', '02:30')

    def analysis_due(self) -> dict:
        local = utcnow().astimezone(self.calendar.zone)
        schedule = self._analysis_time()
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        due = (not self.config.recommendations_configured and local.strftime('%H:%M') >= schedule and
               self.db.analysis_runs.find_one({'finishedAt': {'$gte': midnight}}, {'_id': 1}) is None)
        return {'due': due, 'schedule': schedule}

    def read(self) -> dict:
        backup = self.settings.find_one({'_id': 'backup'}) or {}
        zone = self.calendar.zone.key
        return {
            'backup': {'schedule': backup.get('schedule', self.config.backup_time),
                       'timezone': zone,
                       'checkFrequency': backup.get('checkFrequency', 'weekly'),
                       'checkWeekday': backup.get('checkWeekday', self.config.backup_check_weekday)},
            'analysis': {'schedule': self._analysis_time(), 'timezone': zone},
            'calendar': self.calendar.status(),
        }

    def configure(self, task: str, payload: dict) -> dict:
        if task == 'calendar':
            return self.calendar.configure(payload)
        require(task in ('backup', 'analysis'), '后台任务不存在', 404)
        fields = {'schedule'}
        if task == 'backup':
            fields.update({'checkFrequency', 'checkWeekday'})
        require(payload and payload.keys() <= fields, '请提供有效的任务设置，备份和记忆整理必须开启')
        if 'schedule' in payload:
            validate_schedule(payload['schedule'])
        if 'checkFrequency' in payload:
            require(payload['checkFrequency'] in ('daily', 'weekly', 'monthly'), '检查频次须为每天、每周或每月')
        if 'checkWeekday' in payload:
            day = payload['checkWeekday']
            require(type(day) is int and 0 <= day <= 6, '检查星期须为 0 到 6')
        self.settings.update_one({'_id': task}, {'$set': payload}, upsert=True)
        return self.read()[task]
