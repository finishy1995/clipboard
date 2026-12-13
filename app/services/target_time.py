"""Validation for calendar targets in the configured local timezone."""
from __future__ import annotations

import re
from datetime import date

from ..core import ApiError, require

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
