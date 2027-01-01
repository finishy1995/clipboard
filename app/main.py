"""Memory MVP: FastAPI application factory."""
from __future__ import annotations

import errno
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pymongo.database import Database
from pymongo.errors import PyMongoError

from . import __version__
from .api.routes import analysis_router, assistant_router, owner_router, reader_router, router
from .config import Settings
from .core import ApiError
from .db import connect, ensure_indexes
from .filestore import FileStore
from .oss import OssStore
from .services.analysis import AnalysisService
from .services.assistant_state import AssistantState
from .services.calendar_worker import CalendarWorker
from .services.copilot import Copilot
from .services.documents import DocumentService
from .services.feedback import FeedbackService
from .services.ingest import IngestService
from .services.recommendations import Recommendations
from .services.reviews import ReviewService
from .services.status import StatusService
from .services.tasks import TaskSettings
from .services.uploads import UploadService

HTML_HEADERS = {
    'Cache-Control': 'no-store, max-age=0',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'DENY',
    'Content-Security-Policy': ("default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
                                "worker-src 'self'; frame-ancestors 'none'"),
}
STATIC_FILES = {
    '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json', 'no-cache'),
    '/service-worker.js': ('service-worker.js', 'application/javascript', 'no-cache'),
    **{f'/icons/{name}': (f'icons/{name}', 'image/png', 'public, max-age=31536000, immutable')
       for name in ('icon-192.png', 'icon-512.png', 'icon-maskable-512.png', 'apple-touch-icon.png')},
}
# The app shell carries the version as a placeholder; it must change on every release so PWA caches roll over.
VERSIONED_FILES = {'dist/index.html', 'manifest.webmanifest', 'service-worker.js'}
VERSION_PLACEHOLDER = b'__APP_VERSION__'


def error(status: int, message: str, **extra) -> JSONResponse:
    return JSONResponse({'error': message, **extra}, status_code=status, headers={'Cache-Control': 'no-store'})


def create_app(settings: Settings | None = None, db: Database | None = None,
               oss: OssStore | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if spool := os.environ.get('TMPDIR'):
        Path(spool).mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state = app.state
        state.db = db if db is not None else connect(settings.mongo_uri)
        state.store = FileStore(settings.hot_root)
        state.store.ensure()
        ensure_indexes(state.db)
        attachments = oss if oss is not None else OssStore(settings.oss) if settings.oss else None
        state.uploads = UploadService(state.db, state.store, settings, attachments)
        state.documents = DocumentService(state.db, settings)
        state.analysis = AnalysisService(state.db)
        state.feedback = FeedbackService(state.db, state.analysis)
        state.feedback.learning.upgrade()
        state.reviews = ReviewService(state.db, settings)
        memory = AssistantState(state.db, state.feedback, state.reviews)
        state.copilot = Copilot(state.db, settings, state.documents, memory)
        state.ingest = IngestService(state.db, state.store, state.uploads, settings,
                                     lambda vid: state.recommendations.notify(vid))
        state.calendar = CalendarWorker(state.db, settings, state.ingest, state.analysis)
        state.tasks = TaskSettings(state.db, state.calendar, settings)
        state.status = StatusService(state.db, state.store, settings, state.calendar)
        state.recommendations = Recommendations(state.db, state.store, settings, state.copilot, state.status)
        state.ingest.finish_pending()
        state.ingest.backfill_accepted_projects()
        state.uploads.expire()
        state.calendar.start()
        state.recommendations.start()
        try:
            yield
        finally:
            state.recommendations.close()
            state.calendar.close()
            if db is None:
                state.db.client.close()

    app = FastAPI(title='Memory', version=__version__, lifespan=lifespan,
                  description='先记住，再理解。配置 API_TOKENS 后用 `Authorization: Bearer <token>` 鉴权。'
                              '整理接口始终要求鉴权，并支持独立的 ASSISTANT_API_TOKENS。')
    app.state.settings = settings

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError):
        return error(exc.status, exc.message, **exc.extra)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        return error(400, '请求参数无效', detail=jsonable(exc.errors()))

    @app.exception_handler(PyMongoError)
    async def mongo_error(request: Request, __: PyMongoError):
        request.app.state.status.open_incident('database')
        return error(503, '数据库暂时无法连接，请稍后重试')

    @app.exception_handler(OSError)
    async def os_error(request: Request, exc: OSError):
        request.app.state.status.open_incident('storage')
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            return error(507, '存储空间不足，记录未保存')
        return error(503, '文件存储暂时不可用，请稍后重试')

    app.include_router(router)
    app.include_router(owner_router)
    app.include_router(reader_router)
    app.include_router(analysis_router)
    app.include_router(assistant_router)

    @app.get('/health', include_in_schema=False)
    def health(request: Request):
        request.app.state.db.command('ping')
        if not request.app.state.store.writable():
            return error(503, '文件目录不可用')
        return {'status': 'ok', 'version': __version__}

    @app.get('/api/health/storage', summary='核心存储健康')
    def storage_health(request: Request):
        state = request.app.state
        try:
            state.db.command('ping')
            mongo = True
        except PyMongoError:
            mongo = False
        writable = state.store.writable()
        free = state.store.free_bytes() if writable else 0
        ok = mongo and writable and free > 0
        body = {'status': 'ok' if ok else 'error', 'mongo': mongo, 'hotWritable': writable,
                'hotFreeBytes': free, 'lowSpace': free < settings.hot_disk_min_free_bytes}
        return JSONResponse(body, status_code=200 if ok else 503)

    def static_file(relative: str, media_type: str, headers: dict[str, str]) -> Response:
        path = settings.static_dir / relative
        if relative in VERSIONED_FILES:
            body = path.read_bytes().replace(VERSION_PLACEHOLDER, __version__.encode())
            return Response(body, media_type=media_type, headers=headers)
        return FileResponse(path, media_type=media_type, headers=headers)

    @app.get('/', include_in_schema=False)
    def index():
        headers = HTML_HEADERS.copy()
        if settings.oss:
            headers['Content-Security-Policy'] = headers['Content-Security-Policy'].replace(
                "connect-src 'self';", f"connect-src 'self' {settings.oss.origin};")
        return static_file('dist/index.html', 'text/html; charset=utf-8', headers)

    def static_route(relative: str, media_type: str, cache: str):
        def handler():
            return static_file(relative, media_type, {'Cache-Control': cache, 'X-Content-Type-Options': 'nosniff'})
        return handler

    for route, (relative, media_type, cache) in STATIC_FILES.items():
        app.add_api_route(route, static_route(relative, media_type, cache), methods=['GET'],
                          include_in_schema=False)
    return app


def jsonable(errors: list) -> list:
    return [{'loc': list(e.get('loc', [])), 'msg': str(e.get('msg', ''))} for e in errors]
