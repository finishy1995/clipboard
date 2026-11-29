from __future__ import annotations

import hashlib

from fastapi import Request

from ..core import ApiError

TOKEN_COOKIE = 'memory_token'


def require_token(request: Request) -> None:
    hashes = request.app.state.settings.api_token_hashes
    if not hashes:
        return
    header = request.headers.get('authorization', '')
    token = header[7:].strip() if header.lower().startswith('bearer ') else request.cookies.get(TOKEN_COOKIE, '')
    if not token or hashlib.sha256(token.encode()).hexdigest() not in hashes:
        raise ApiError(401, '需要有效的 API Token')
