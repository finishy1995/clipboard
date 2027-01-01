"""Server-owned model endpoints. Only selection policy and quota state live in MongoDB."""
from __future__ import annotations

from collections import defaultdict
from itertools import groupby
from threading import Lock
from time import monotonic
from typing import Callable, TypeVar

from pymongo.database import Database

from ..config import ModelProvider, Settings
from ..core import require, utcnow
from .memory_providers import RemoteError

T = TypeVar('T')


def routing(settings: Settings, row: dict) -> dict:
    saved = {p['id']: p for p in row.get('providers', [])}
    providers = []
    for i, p in enumerate(settings.providers):
        # Never start sharing notes with a newly added standby until the owner opts in.
        policy = saved.get(p.id, {'enabled': not saved and i == 0, 'priority': min(99, (i + 1) * 10)})
        providers.append({'id': p.id, 'model': p.model, 'vision': p.vision,
                          'enabled': policy['enabled'], 'priority': policy['priority']})
    return {'multiActive': row.get('multiActive', False), 'providers': providers}


def validate_routing(settings: Settings, payload: dict) -> None:
    if 'multiActive' in payload:
        require(type(payload['multiActive']) is bool, '多活设置无效')
    if 'providers' not in payload:
        return
    providers = payload['providers']
    expected = {p.id for p in settings.providers}
    require(isinstance(providers, list) and len(providers) == len(expected), '模型服务已变化，请刷新设置')
    for item in providers:
        require(isinstance(item, dict) and set(item) == {'id', 'enabled', 'priority'}
                and isinstance(item['id'], str) and item['id'] in expected, '请只选择服务器已配置的模型服务')
        expected.remove(item['id'])
        require(type(item['enabled']) is bool and type(item['priority']) is int and 1 <= item['priority'] <= 99,
                '服务开关或优先级无效，优先级须为 1 至 99 的整数')
    require(any(item['enabled'] for item in providers), '请至少启用一个模型服务')


def depleted(db: Database, settings: Settings) -> list[str]:
    row = db.task_settings.find_one({'_id': 'analysis'}) or {}
    enabled = [p['id'] for p in routing(settings, row)['providers'] if p['enabled']]
    blocked = db.llm_provider_state.distinct('_id', {'_id': {'$in': enabled}, 'exhausted': True})
    return [name for name in enabled if name in blocked]


class ModelRouter:
    def __init__(self, settings: Settings, db: Database | None):
        self.settings, self.db = settings, db
        self.lock = Lock()
        self.cursor: dict[tuple, int] = defaultdict(int)
        self.retry_after: dict[str, float] = {}

    def _order(self, image: bool, preferred: str) -> list[ModelProvider]:
        row = (self.db.task_settings.find_one({'_id': 'analysis'}) or {}) if self.db is not None else {}
        plan = routing(self.settings, row)
        active = [p for p in plan['providers'] if p['enabled'] and (p['vision'] or not image)]
        if not active:
            raise RemoteError('未启用可识别图片的模型服务' if image else '未启用模型服务，请检查 AI 助理设置', retry=False)
        active.sort(key=lambda p: p['priority'])
        by_id = {p.id: p for p in self.settings.providers}
        ordered = []
        with self.lock:
            now = monotonic()
            available = [p for p in active if self.retry_after.get(p['id'], 0) <= now]
            # With all providers cooling down, let an owner retry probe just one.
            if not available:
                return [by_id[min(active, key=lambda p: self.retry_after[p['id']])['id']]]
            for level, group in groupby(available, key=lambda p: p['priority']):
                names = [p['id'] for p in group]
                if preferred in names:
                    names.insert(0, names.pop(names.index(preferred)))
                elif plan['multiActive'] and len(names) > 1:
                    key = (image, level)
                    offset = self.cursor[key] % len(names)
                    self.cursor[key] += 1
                    names = names[offset:] + names[:offset]
                ordered.extend(by_id[name] for name in names)
        return ordered

    def call(self, send: Callable[[ModelProvider, int], T], timeout: int, *, image: bool = False,
             preferred: str = '') -> T:
        providers = self._order(image, preferred)
        # Keep the entire failover sequence within the original per-step budget.
        deadline = monotonic() + timeout
        failure = RemoteError('模型服务暂时不可用')
        for i, provider in enumerate(providers):
            remaining = round(deadline - monotonic())
            if remaining < 1:
                break
            budget = min(remaining, max(10, remaining // (len(providers) - i)))
            try:
                result = send(provider, budget)
            except RemoteError as exc:
                if exc.refused:
                    raise
                failure = exc
                with self.lock:
                    self.retry_after[provider.id] = monotonic() + (300 if exc.quota else 30)
                if exc.quota and self.db is not None:
                    self.db.llm_provider_state.update_one({'_id': provider.id},
                        {'$set': {'exhausted': True, 'updatedAt': utcnow()}}, upsert=True)
                continue
            with self.lock:
                self.retry_after.pop(provider.id, None)
            if self.db is not None:
                self.db.llm_provider_state.update_one({'_id': provider.id, 'exhausted': True},
                    {'$set': {'exhausted': False, 'updatedAt': utcnow()}})
            return result
        raise failure
