"""Read-only Google Calendar transport and conversion to Memory records."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Iterator
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials

from ..core import require


class GoogleCalendar:
    def __init__(self, credentials: str):
        fields = json.loads(Path(credentials).read_text())
        if fields.get('type') == 'service_account':
            require(fields.get('token_uri') == 'https://oauth2.googleapis.com/token', '服务账号令牌地址无效')
            account = Credentials.from_service_account_info(
                fields, scopes=['https://www.googleapis.com/auth/calendar.readonly'])
            account.refresh(Request())
            self.token = account.token
            return
        response = requests.post('https://oauth2.googleapis.com/token', timeout=20, allow_redirects=False,
                                 data={'grant_type': 'refresh_token', **{
                                     k: fields[k] for k in ('client_id', 'client_secret', 'refresh_token')}})
        require(response.status_code == 200, 'Google 授权失败，请检查凭据或重新授权', 502)
        self.token = response.json()['access_token']

    def pages(self, path: str, **params: str) -> Iterator[dict]:
        while True:
            response = requests.get('https://www.googleapis.com/calendar/v3/' + path,
                                    headers={'Authorization': 'Bearer ' + self.token},
                                    params=params, timeout=20, allow_redirects=False)
            if response.status_code == 410 and 'syncToken' in params:
                raise ExpiredCursor
            require(response.status_code == 200, f'Google 日历读取失败（HTTP {response.status_code}）', 502)
            page = response.json()
            yield page
            if not page.get('nextPageToken'):
                return
            params['pageToken'] = page['nextPageToken']

    def calendars(self, calendar_id: str) -> Iterator[dict]:
        if calendar_id:
            yield from self.pages(f'calendars/{quote(calendar_id, safe="")}')
            return
        for page in self.pages('users/me/calendarList', minAccessRole='reader', showHidden='true'):
            yield from page.get('items', [])

    def events(self, calendar_id: str, **params: str) -> Iterator[dict]:
        return self.pages(f'calendars/{quote(calendar_id, safe="")}/events', **params)


class ExpiredCursor(Exception):
    pass


def record(event: dict, name: str, zone: ZoneInfo) -> tuple[str, dict]:
    def local(field: dict) -> str:
        if 'date' in field:
            return field['date']
        value = datetime.fromisoformat(field['dateTime'].replace('Z', '+00:00'))
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo(field['timeZone']))
        return value.astimezone(zone).isoformat(timespec='seconds')

    start = local(event['start'])
    all_day = 'date' in event['start']
    target = {'precision': 'day' if all_day else 'minute', 'value': start[:10] if all_day else start[:16]}
    lines = [event.get('summary') or '（无标题）', f'日历：{name}', f'开始：{start}']
    if event.get('end'):
        suffix = '（不含当日）' if all_day else ''
        lines.append(f"结束：{local(event['end'])}{suffix}")
    for field, label in [('location', '地点'), ('hangoutLink', '会议'), ('description', '说明'),
                         ('htmlLink', '日程')]:
        if event.get(field):
            lines.append(f'{label}：{event[field]}')
    return '\n'.join(lines), target
