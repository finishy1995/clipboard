"""Read-only Google Calendar transport and conversion to Memory records."""
from __future__ import annotations

import json
import re
from datetime import date, datetime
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


def record(event: dict, zone: ZoneInfo) -> tuple[str, dict]:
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
    lines = [event.get('summary') or '（无标题）', f'开始：{start}']
    if event.get('end'):
        suffix = '（不含当日）' if all_day else ''
        lines.append(f"结束：{local(event['end'])}{suffix}")
    if event.get('location'):
        lines.append(f"地点：{event['location']}")
    return '\n'.join(lines), target


def legacy_record(doc: dict) -> tuple[str, dict] | None:
    """Split only the old worker template. Never interpret labels in a user's own edits."""
    if doc.get('source', {}).get('kind') != 'google_calendar':
        return None
    content = doc['content']
    title, marker, body = content.partition('\n日历：')
    if not marker or '\n开始：' in title:
        return None
    name, start, rest = body.partition('\n开始：')
    if not start:
        if title.startswith('已取消：'):
            return title, {'calendarName': name, 'eventUrl': None}
        return None
    # A description can span many lines and can itself contain field labels.
    visible = re.split(r'\n(?:会议|说明|日程)：', rest, maxsplit=1)[0]
    last = rest.rsplit('\n', 1)[-1]
    url = last.removeprefix('日程：') if last.startswith('日程：') else None
    return title + start + visible, {'calendarName': name, 'eventUrl': url}


def document_content(doc: dict) -> str:
    legacy = legacy_record(doc)
    return legacy[0] if legacy else doc.get('content') or ''


def calendar_event_time(doc: dict) -> dict | None:
    """Read the worker's original local start, independent of any personal reminder."""
    if doc.get('source', {}).get('kind') != 'google_calendar':
        return None
    values = re.findall(r'^开始：([^\n]+)$', document_content(doc), re.MULTILINE)
    if len(values) != 1:
        return None
    value = values[0]
    try:
        if len(value) == 10:
            return {'precision': 'day', 'value': date.fromisoformat(value).isoformat()}
        if re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}', value):
            start = datetime.fromisoformat(value)
            return {'precision': 'minute', 'value': start.isoformat(timespec='minutes')[:16]}
    except ValueError:
        return None
    return None
