"""Read-only Poe account history. Keep only aggregate API usage in memory."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal
from time import monotonic
from typing import Iterator

import requests

from ..core import ApiError

HISTORY = 'https://api.poe.com/usage/points_history'
TOKEN_COUNT = re.compile(r'\((\d{1,3}(?:,\d{3})+|\d+)\s+tokens?\)', re.I)


def _tokens(breakdown: dict, name: str) -> int | None:
    match = TOKEN_COUNT.search(str(breakdown.get(name, '')))
    return int(match[1].replace(',', '')) if match else None


def _counts(row: dict) -> dict:
    values = {'calls': 1}
    amount = row.get('cost_usd')
    if amount in (None, ''):
        values['missingCost'] = 1
    else:
        cost = Decimal(str(amount))
        if not cost.is_finite() or abs(cost) > 10 ** 15:
            raise ValueError
        values['cost'] = cost
    points = row.get('cost_points')
    if type(points) is int:
        values['points'] = points

    # Poe includes both cache read and cache write tokens in its Input line.
    parts = row.get('cost_breakdown_in_points') or {}
    total, output = _tokens(parts, 'Input'), _tokens(parts, 'Output')
    read = _tokens(parts, 'Cache discount') if 'Cache discount' in parts else _tokens(parts, 'Cache read')
    write = _tokens(parts, 'Cache write')
    if (total is None or output is None or (read is None and ('Cache discount' in parts or 'Cache read' in parts))
            or (write is None and 'Cache write' in parts)):
        values['missingTokens'] = 1
    total, read, write = total or 0, read or 0, write or 0
    if read + write > total:
        # An inconsistent cache breakdown cannot be used to inflate the reported input.
        values['missingTokens'] = 1
        read = write = 0
    return values | {'input': total - read - write, 'output': output or 0, 'cacheRead': read, 'cacheWrite': write}


def _history(key: str, deadline: float) -> Iterator[dict]:
    params = {'limit': 100}
    cursors = set()
    while True:
        if monotonic() >= deadline:
            raise ApiError(502, 'Poe 消费记录读取超时，请稍后刷新')
        try:
            result = requests.get(HISTORY, params=params.copy(), headers={'Authorization': 'Bearer ' + key},
                                  timeout=(4, 12), allow_redirects=False)
            if result.status_code in (401, 403):
                raise ApiError(502, 'Poe 统计授权失败，请检查服务器上的 Poe 密钥')
            if result.status_code != 200:
                raise ApiError(502, f'Poe 统计请求失败（HTTP {result.status_code}），请稍后刷新')
            page = result.json()
        except (requests.RequestException, ValueError):
            raise ApiError(502, '无法读取 Poe 消费记录，请稍后刷新') from None
        rows = page['data']
        if not isinstance(rows, list) or type(page['has_more']) is not bool:
            raise ValueError
        yield from rows
        if not page['has_more']:
            return
        cursor = rows[-1]['query_id'] if rows else None
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise ValueError
        cursors.add(cursor)
        params['starting_after'] = cursor


def usage(keys: tuple[str, ...], start: datetime, end: datetime) -> Iterator[tuple[datetime, dict]]:
    # History covers the whole account, including calls from other keys and non-API chats.
    seen = set()
    deadline = monotonic() + 50
    for key in keys:
        for row in _history(key, deadline):
            raw = row['creation_time']
            if type(raw) is not int or raw < 0:
                raise ValueError
            # Live data uses microseconds. The published examples use Unix seconds.
            seconds = raw // 1_000_000 if raw >= 10**15 else raw // 1000 if raw >= 10**12 else raw
            created = datetime.fromtimestamp(seconds, timezone.utc)
            if created < start:
                break
            if created >= end or row['usage_type'] != 'API':
                continue
            uid = row['query_id']
            if not isinstance(uid, str) or not uid:
                raise ValueError
            if uid not in seen:
                seen.add(uid)
                yield created, _counts(row)
