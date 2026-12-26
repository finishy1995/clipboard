"""Read-only Garmin Connect Personal API transport for one China account."""
from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from typing import BinaryIO, Iterator

import requests
from urllib3.exceptions import HTTPError

from ..core import require, utcnow

BASE = 'https://personal.connectapi.garmin.cn'
TOKEN = '/personalapitoken-service/personal-api/personal-api-key/token'
PAGE_SIZE = 50


class GarminError(Exception):
    """Keep response bodies, request headers and URLs out of the worker's logs."""

    def __init__(self, status: int = 0, retry_after: int = 0):
        self.status, self.retry_after = status, retry_after
        super().__init__(f'Garmin 请求失败（HTTP {status}）' if status else 'Garmin 连接失败或响应无效')


def _check_activity(activity_id: int | None) -> None:
    require(isinstance(activity_id, int) and not isinstance(activity_id, bool) and activity_id > 0,
            'Garmin 运动编号无效')


def _body(response: requests.Response, limit: int) -> bytearray:
    body = bytearray()
    for chunk in response.iter_content(65536):
        if len(body) + len(chunk) > limit:
            raise GarminError()
        body.extend(chunk)
    return body


def _retry_after(response: requests.Response) -> int:
    header = response.headers.get('Retry-After', '')
    try:
        if header.isdecimal():
            delay = int(header)
        elif header:
            delay = int((parsedate_to_datetime(header) - utcnow()).total_seconds()) + 1
        elif response.status_code == 429:
            delay = int(json.loads(_body(response, 65536))['retryInSeconds'])
        else:
            return 0
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError, GarminError, requests.RequestException):
        return 0
    return max(0, min(delay, 7 * 86400))


class GarminApi:
    """One sequential caller. All requests, including token exchange, share a rate limit."""

    def __init__(self, key: str, session: requests.Session | None = None):
        self._key = key.strip()
        require(self._key and self._key.isascii() and self._key.isprintable(), '请检查 GARMIN_API_KEY')
        self._session = session or requests.Session()
        self._session.trust_env = False
        self._token = ''
        self._refresh_at = self._next_request = 0.0

    def close(self) -> None:
        self._session.close()

    def _request(self, path: str, params: dict | None = None, *, archive: bool = False) -> requests.Response:
        delay = self._next_request - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next_request = time.monotonic() + 1
        headers = {'Authorization': 'ApiKey ' + self._key if path == TOKEN else 'Bearer ' + self._token}
        if archive:
            headers.update({'Accept': 'application/zip, application/x-zip-compressed, application/octet-stream',
                            'Accept-Encoding': 'identity'})
        return self._session.request('POST' if path == TOKEN else 'GET', BASE + path, params=params,
                                     headers=headers, timeout=(10, 30), allow_redirects=False, stream=True)

    def _refresh(self) -> None:
        with self._request(TOKEN) as response:
            if response.status_code != 200:
                raise GarminError(response.status_code, _retry_after(response))
            token = _body(response, 65536).strip()
            if not re.fullmatch(rb'[\w-]+\.[\w-]+\.[\w-]+', token):
                raise GarminError()
            self._token = token.decode('ascii')
            self._refresh_at = time.monotonic() + 23 * 3600

    @contextmanager
    def _get(self, path: str, params: dict | None = None, *, archive: bool = False) -> Iterator[requests.Response]:
        try:
            for attempt in range(2):
                if not self._token or time.monotonic() >= self._refresh_at:
                    self._refresh()
                with self._request(path, params, archive=archive) as response:
                    status = response.status_code
                    if status == 401:
                        self._token = ''
                        if not attempt:
                            continue
                    if status not in (200, 204) and not (archive and status == 404):
                        raise GarminError(status, _retry_after(response))
                    yield response
                    return
        except (requests.RequestException, HTTPError):
            raise GarminError() from None

    def read(self, kind: str, day: str, *, start: int = 0, activity_id: int | None = None) -> dict | list | None:
        require(re.fullmatch(r'\d{4}-\d{2}-\d{2}', day), 'Garmin 日期格式无效')
        if kind == 'activity':
            _check_activity(activity_id)
        interval = {'startDate': day, 'endDate': day}
        endpoints = {
            'summary': ('/usersummary-service/usersummary/daily', {'calendarDate': day}),
            'heartRate': ('/wellness-service/wellness/dailyHeartRate', {'date': day}),
            'hrv': (f'/hrv-service/hrv/{day}', {}),
            'sleep': ('/sleep-service/sleep/dailySleep', {'date': day}),
            'spo2': (f'/wellness-service/wellness/daily/spo2acclimation/{day}', {}),
            'bodyBattery': ('/wellness-service/wellness/bodyBattery/reports/daily', {**interval, 'chunks': 1440}),
            'vo2Max': (f'/metrics-service/metrics/maxmet/daily/{day}/{day}', {}),
            'activities': ('/activitylist-service/activities/search/activities',
                           {**interval, 'start': start, 'limit': PAGE_SIZE}),
            'activity': (f'/activity-service/activity/{activity_id}', {}),
        }
        path, params = endpoints[kind]
        with self._get(path, params) as response:
            if response.status_code == 204:
                return None
            content = _body(response, 8 * 1024 * 1024)
            if not content.strip():
                return None
            try:
                body = json.loads(content)
            except (ValueError, RecursionError):
                raise GarminError() from None
        if body is None or body == [] or body == {}:
            return body
        if kind in ('activities', 'bodyBattery', 'vo2Max'):
            if not isinstance(body, list) or not all(isinstance(row, dict) for row in body):
                raise GarminError()
        elif not isinstance(body, dict) or 'error' in body:
            raise GarminError()
        return body

    @contextmanager
    def download(self, activity_id: int) -> Iterator[BinaryIO | None]:
        _check_activity(activity_id)
        with self._get(f'/download-service/files/activity/{activity_id}', archive=True) as response:
            yield response.raw if response.status_code == 200 else None
