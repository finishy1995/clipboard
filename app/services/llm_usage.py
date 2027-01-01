"""Content-free, hourly model counters. Store costs in tenths of a microdollar."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from pymongo.database import Database

from ..config import RECOMMENDATION_MODEL
from ..core import iso, utcnow

USD = 10_000_000
CATEGORIES = ('input', 'output', 'cacheRead', 'cacheWrite')


def _costs(response: dict) -> dict:
    usage = response.get('usage')
    if not isinstance(usage, dict):
        return {'missing': 1}
    details = usage.get('input_tokens_details') or {}
    writes = details.get('cache_write_tokens_details') if isinstance(details, dict) else None
    if not isinstance(details, dict) or (writes is not None and not isinstance(writes, dict)):
        return {'missing': 1}
    total, output = usage.get('input_tokens'), usage.get('output_tokens')
    read, write = details.get('cached_tokens', 0), details.get('cache_write_tokens', 0)
    long_writes = (writes or {}).get('ttl_12h_tokens', 0)
    if any(type(n) is not int or n < 0 or n > 10_000_000 for n in (total, output, read, write, long_writes)):
        return {'missing': 1}
    if total < read + write or write < long_writes:
        return {'missing': 1}
    counts = {'input': total - read - write, 'output': output, 'cacheRead': read, 'cacheWrite': write}
    # GPT-6.2 Sol Standard. Rates are applied per call, including the long-context boundary.
    model = response.get('model', RECOMMENDATION_MODEL)
    if (not isinstance(model, str) or not (model == 'gpt-6.2-sol' or model.startswith('gpt-6.2-sol-'))
            or response.get('service_tier') not in (None, 'default', 'auto', 'standard')):
        return counts | {'unpriced': 1}
    factor = 2 if total > 272_000 else 1
    costs = {'inputCost': counts['input'] * 20 * factor, 'outputCost': output * (150 if factor == 2 else 100),
             'cacheReadCost': read * factor, 'cacheWriteCost': (write + long_writes) * 25 * factor}
    return counts | costs | {'cost': sum(costs.values())}


def spent_units(db: Database) -> int:
    sums = db.llm_usage.aggregate([{'$group': {'_id': None, 'cost': {'$sum': '$cost'}}}])
    return next(sums, {}).get('cost', 0)


def balance(db: Database) -> dict:
    config = db.task_settings.find_one({'_id': 'analysis'}) or {}
    amount = config.get('balanceUsd')
    if amount is not None:
        amount = round(amount - (spent_units(db) - config['balanceStart']) / USD, 7)
    last = db.llm_usage.find_one({'quotaBlocked': {'$exists': True}}, {'quotaBlocked': 1}, sort=[('_id', -1)])
    blocked = bool(last and last['quotaBlocked'])
    threshold = config.get('lowBalanceUsd', 5)
    level = 'unknown' if amount is None else 'warning' if amount <= threshold else 'ok'
    if blocked or (amount is not None and amount <= 0):
        level = 'error'
    return {'estimatedUsd': amount, 'lowBalanceUsd': threshold, 'quotaBlocked': blocked,
            'calibratedAt': iso(config.get('balanceAt')) if amount is not None else None, 'level': level}


def _point(values: Counter) -> dict:
    return {'calls': values['calls'], 'failed': values['failed'], 'tokens': sum(values[k] for k in CATEGORIES),
            'costUsd': values['cost'] / USD, 'missing': values['missing'], 'unpriced': values['unpriced']}


class ModelUsage:
    def __init__(self, db: Database, zone: ZoneInfo):
        self.db, self.zone = db, zone

    def _hour(self, now: datetime) -> datetime:
        return now.astimezone(self.zone).replace(minute=0, second=0, microsecond=0).astimezone(timezone.utc)

    def record(self, response: dict | None = None, *, quota: bool = False, workspace: bool = False) -> None:
        fields = {'calls': 1}
        if response is None:
            fields['failed'] = 1
        else:
            fields.update(_costs(response))
        update = {'$inc': fields}
        # Only a real reply from the same provider clears a quota error. A transient 429 does not.
        if not workspace and (quota or response is not None):
            update['$set'] = {'quotaBlocked': quota}
        self.db.llm_usage.update_one({'_id': self._hour(utcnow())}, update, upsert=True)

    def report(self) -> dict:
        now = utcnow()
        today = now.astimezone(self.zone).date()
        days = {today - timedelta(days=i): Counter() for i in range(29, -1, -1)}
        hours = {self._hour(now) - timedelta(hours=i): Counter() for i in range(23, -1, -1)}
        start = datetime.combine(next(iter(days)), datetime.min.time(), self.zone)
        total = Counter()
        for row in self.db.llm_usage.find({'_id': {'$gte': start, '$lte': now}}, {'quotaBlocked': 0}):
            hour = row.pop('_id')
            days[hour.astimezone(self.zone).date()].update(row)
            total.update(row)
            if hour in hours:
                hours[hour].update(row)
        return {'timezone': self.zone.key, 'balance': balance(self.db), 'total': _point(total),
                'categories': {key: {'tokens': total[key], 'costUsd': total[key + 'Cost'] / USD}
                               for key in CATEGORIES},
                'days': [{'label': day.isoformat(), **_point(counts)} for day, counts in days.items()],
                'hours': [{'label': hour.astimezone(self.zone).strftime('%m-%d %H:%M'), **_point(counts)}
                          for hour, counts in hours.items()]}
