"""Validation for calendar targets in the configured local timezone."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..core import ApiError, require, utcnow

FORMATS = {
    'month': (r'[0-9]{4}-[0-9]{2}', 'YYYY-MM'),
    'week': (r'[0-9]{4}-W[0-9]{2}', 'YYYY-Www'),
    'day': (r'[0-9]{4}-[0-9]{2}-[0-9]{2}', 'YYYY-MM-DD'),
    'minute': (r'[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]', 'YYYY-MM-DDTHH:mm'),
    'hour': (r'[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3])', 'YYYY-MM-DDTHH'),
}


def parse_target_time(raw: object) -> dict[str, str] | None:
    if raw is None:
        return None
    require(isinstance(raw, dict), '目标时间必须是对象或 null')
    precision, value = raw.get('precision'), raw.get('value')
    require(isinstance(precision, str) and precision in FORMATS, '目标时间精度只能是 month、week、day、hour 或 minute')
    pattern, label = FORMATS[precision]
    message = f'请输入有效的目标时间（{label}）'
    require(isinstance(value, str) and re.fullmatch(pattern, value), message)
    try:
        if precision == 'week':
            date.fromisocalendar(int(value[:4]), int(value[6:]), 1)
        else:
            date.fromisoformat(value + '-01' if precision == 'month' else value[:10])
    except ValueError:
        raise ApiError(400, message)
    return {'precision': precision, 'value': value}


def _start(target: dict[str, str]) -> datetime:
    """Compare calendar periods by their first local wall-clock time."""
    precision, value = target['precision'], target['value']
    if precision == 'month':
        value += '-01'
    elif precision == 'week':
        return datetime.fromisocalendar(int(value[:4]), int(value[6:]), 1)
    return datetime.fromisoformat(value)


def validate_postponement(base: dict[str, str], target: dict[str, str], timezone: str) -> None:
    precision = target['precision']
    require(precision in ('month', 'week', 'day', 'hour'), '请选择月、周、天或小时')
    start = _start(target)
    require(start > _start(base), '延期时间须晚于原目标时间')
    now = utcnow().astimezone(ZoneInfo(timezone)).replace(tzinfo=None)
    today = now.date()
    if precision == 'month':
        require(start.date() >= today.replace(day=1), '请选择本月或之后的月份')
    elif precision == 'week':
        require(start.date() >= today - timedelta(days=today.weekday()), '请选择本周或之后的周')
    elif precision == 'day':
        require(start.date() >= today, '请选择今天或之后的日期')
    else:
        require(start > now, '请选择未来的整点')
