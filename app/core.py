"""Shared primitives: errors, ids, timestamps."""
from __future__ import annotations

import re
import secrets
import time
from datetime import datetime, timezone

_CROCKFORD = '0123456789abcdefghjkmnpqrstvwxyz'
_IDEMPOTENCY_KEY = re.compile(r'[A-Za-z0-9._:-]{8,128}')


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def require(condition: object, message: str, status: int = 400) -> None:
    if not condition:
        raise ApiError(status, message)


def validate_schedule(value: object) -> None:
    require(isinstance(value, str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value),
            '执行时间须为 24 小时制 HH:MM')


def check_idempotency_key(key: str | None) -> str | None:
    if not key:
        return None
    require(_IDEMPOTENCY_KEY.fullmatch(key), 'Idempotency-Key 格式无效（8-128 位字母、数字或 ._:-）')
    return key


def text_field(value: object, field: str, limit: int, *, required: bool = False) -> str:
    require(isinstance(value, str) and len(value) <= limit, f'{field} 必须是最多 {limit} 字符的文本')
    value = value.strip()
    require(not required or value, f'{field} 不能为空')
    require(not any('\ud800' <= char <= '\udfff' for char in value), f'{field} 含有无效字符')
    return value


def text_terms(value: object, field: str) -> list[str]:
    require(isinstance(value, list) and len(value) <= 50, f'{field} 必须是最多 50 项的列表')
    return list(dict.fromkeys(text_field(item, field, 200, required=True) for item in value))


def utcnow() -> datetime:
    # Mongo stores millisecond precision; truncate so round-trips compare equal.
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _encode(number: int, length: int) -> str:
    chars = []
    for _ in range(length):
        number, rest = divmod(number, 32)
        chars.append(_CROCKFORD[rest])
    return ''.join(reversed(chars))


def new_id(prefix: str) -> str:
    """ULID-style id: 48-bit millisecond time + 80 random bits, lexicographically time-ordered."""
    return f'{prefix}_{_encode(int(time.time() * 1000), 10)}{_encode(secrets.randbits(80), 16)}'
