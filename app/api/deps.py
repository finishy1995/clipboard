from __future__ import annotations

import hashlib

from fastapi import Request

from ..core import ApiError

TOKEN_COOKIE = 'memory_token'


def _authorize(request: Request, *, allow_assistant: bool = False, required: bool = False) -> None:
    settings = request.app.state.settings
    if not required and not settings.api_token_hashes:
        return
    header = request.headers.get('authorization', '')
    bearer = header.lower().startswith('bearer ')
    token = header[7:].strip() if bearer else request.cookies.get(TOKEN_COOKIE, '')
    if token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        if digest in settings.api_token_hashes:
            return
        if bearer and digest in settings.assistant_token_hashes:
            if not allow_assistant:
                raise ApiError(403, '整理助手没有此接口的权限')
            request.state.assistant = True
            return
    raise ApiError(401, '需要有效的 API Token')


# These checks only inspect request headers and hashes already in memory.
async def require_token(request: Request) -> None:
    _authorize(request)


async def require_owner(request: Request) -> None:
    if not request.app.state.settings.api_token_hashes:
        raise ApiError(403, '请先配置 API_TOKENS')
    _authorize(request)


async def require_reader(request: Request) -> None:
    _authorize(request, allow_assistant=True)


async def require_analysis_token(request: Request) -> None:
    _authorize(request, allow_assistant=True, required=True)


async def require_assistant(request: Request) -> None:
    _authorize(request, allow_assistant=True, required=True)
    if not getattr(request.state, 'assistant', False):
        raise ApiError(403, '需要整理助手凭据')
