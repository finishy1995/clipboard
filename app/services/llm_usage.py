"""Owner-only OpenAI organization reports. Never infer a bill from model output."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock
from time import monotonic
from typing import Iterator

import requests

from ..config import Settings
from ..core import ApiError, iso, utcnow

ROOT = 'https://api.openai.com/v1/organization/'
CATEGORIES = ('input', 'output', 'cacheRead', 'cacheWrite')
TOKEN_TYPES = {'input': 'input', 'output': 'output', 'input_cached': 'cacheRead',
               'input_cache_write_30m': 'cacheWrite', 'input_cache_write_12h': 'cacheWrite',
               'input_cache_write': 'cacheWrite'}


def _count(row: dict, key: str, default: int | None = None) -> int:
    n = row.get(key, default)
    if type(n) is not int or n < 0:
        raise ValueError
    return n


def _tokens(row: dict) -> dict:
    total = _count(row, 'input_tokens')
    read = _count(row, 'input_cached_tokens', 0)
    if 'input_cache_write_tokens' in row:
        write = _count(row, 'input_cache_write_tokens')
    else:
        write = (row.get('input_cache_write_30m_tokens') or 0) + _count(row, 'input_cache_write_12h_tokens', 0)
    if type(write) is not int or write < 0 or read + write > total:
        raise ValueError
    return {'calls': _count(row, 'num_model_requests'), 'input': total - read - write,
            'cacheRead': read, 'cacheWrite': write, 'output': _count(row, 'output_tokens')}


def _cost(row: dict) -> dict:
    amount = row['amount']
    if amount['currency'].lower() != 'usd':
        raise ApiError(502, 'OpenAI 费用币种不是美元，无法合并统计')
    value = Decimal(str(amount['value']))
    if not value.is_finite() or abs(value) > 10 ** 15:
        raise ValueError
    # Include non-token services and credits in the total without mislabelling them.
    category = TOKEN_TYPES.get(row.get('token_type'), 'other')
    return {'cost': value, category + 'Cost': value}


def _point(counts: Counter) -> dict:
    return {'calls': counts['calls'], 'tokens': sum(counts[k] for k in CATEGORIES)}


class ModelUsage:
    def __init__(self, settings: Settings):
        self._key = settings.openai_admin_key
        self._filters = {}
        if settings.openai_usage_project_id:
            self._filters['project_ids'] = settings.openai_usage_project_id
        if settings.openai_usage_api_key_id:
            self._filters['api_key_ids'] = settings.openai_usage_api_key_id
        self._lock = Lock()
        self._cached: dict | None = None
        self._fetched = 0.

    def _buckets(self, path: str, start: datetime, end: datetime, hourly: bool = False) -> Iterator[dict]:
        params = {'start_time': int(start.timestamp()), 'end_time': int(end.timestamp()),
                  'bucket_width': '1h' if hourly else '1d', 'limit': 24 if hourly else 30, **self._filters}
        if path == 'costs':
            params['group_by'] = 'line_item'
        seen = set()
        while True:
            try:
                result = requests.get(ROOT + path, params=params.copy(), timeout=(4, 12), allow_redirects=False,
                                      headers={'Authorization': 'Bearer ' + self._key})
                if result.status_code in (401, 403):
                    raise ApiError(502, 'OpenAI 统计授权失败，请检查服务器管理密钥和组织用量读取权限')
                if result.status_code != 200:
                    raise ApiError(502, f'OpenAI 统计请求失败（HTTP {result.status_code}），请检查筛选设置或稍后重试')
                page = result.json()
            except (requests.RequestException, ValueError):
                raise ApiError(502, '无法读取 OpenAI 统计，请稍后重试') from None
            if not isinstance(page['data'], list):
                raise ValueError
            yield from page['data']
            cursor = page.get('next_page')
            if not cursor and not page.get('has_more'):
                return
            if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 30:
                raise ValueError
            seen.add(cursor)
            params['page'] = cursor

    def _fill(self, path: str, points: dict[datetime, Counter], end: datetime, hourly: bool = False) -> None:
        for bucket in self._buckets(path, next(iter(points)), end, hourly):
            start = datetime.fromtimestamp(_count(bucket, 'start_time'), timezone.utc)
            if start not in points or not isinstance(bucket['results'], list):
                raise ValueError
            for row in bucket['results']:
                points[start].update(_cost(row) if path == 'costs' else _tokens(row))

    def _fetch(self, now: datetime) -> dict:
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        this_hour = now.replace(minute=0, second=0, microsecond=0)
        days = {today - timedelta(days=i): Counter() for i in range(29, -1, -1)}
        hours = {this_hour - timedelta(hours=i): Counter() for i in range(23, -1, -1)}
        # OpenAI accepts exclusive Unix-second boundaries. Include the current partial bucket.
        end = now.replace(microsecond=0) + timedelta(seconds=1)
        self._fill('usage/completions', days, end)
        self._fill('costs', days, end)
        total = Counter()
        for point in days.values():
            total.update(point)
        try:
            self._fill('usage/completions', hours, end, hourly=True)
        except (ApiError, KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
            hours = {}  # Never discard a valid daily bill because the optional hourly view failed.
        scope = '指定密钥' if 'api_key_ids' in self._filters else '指定项目' if self._filters else '整个组织'
        return {
            'configured': True, 'scope': scope, 'timezone': 'UTC', 'fetchedAt': iso(now),
            'total': _point(total) | {'costUsd': float(total['cost']) if 'cost' in total else None},
            'categories': {key: {'tokens': total[key], 'costUsd': float(total[key + 'Cost'])
                                 if key + 'Cost' in total else None} for key in CATEGORIES},
            'otherCostUsd': float(total['otherCost']),
            'days': [{'label': day.date().isoformat(), **_point(counts),
                      'costUsd': (float(counts['cost']) if 'cost' in counts or
                                  ('cost' in total and not counts['calls']) else None)}
                     for day, counts in days.items()],
            'hours': [{'label': hour.strftime('%m-%d %H:%M'), **_point(counts)} for hour, counts in hours.items()],
        }

    def report(self, *, refresh: bool = False) -> dict:
        if not self._key:
            return {'configured': False}
        requested = monotonic()
        with self._lock:
            now = utcnow().astimezone(timezone.utc)
            if (self._cached and self._cached['days'][-1]['label'] == now.date().isoformat()
                    and (self._fetched >= requested or (not refresh and requested - self._fetched < 300))):
                return self._cached
            try:
                self._cached = self._fetch(now)
            except (KeyError, TypeError, AttributeError, ValueError, OSError, OverflowError, InvalidOperation):
                raise ApiError(502, 'OpenAI 统计响应不完整，暂时无法展示') from None
            self._fetched = monotonic()
            return self._cached
