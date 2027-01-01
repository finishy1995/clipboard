"""REST routes. Handlers only parse requests; the services own all storage logic."""
from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.datastructures import UploadFile

from ..core import ApiError, require
from .deps import require_analysis_token, require_assistant, require_owner, require_reader, require_token

router = APIRouter(prefix='/api', dependencies=[Depends(require_token)])
owner_router = APIRouter(prefix='/api', dependencies=[Depends(require_owner)])
reader_router = APIRouter(prefix='/api', dependencies=[Depends(require_reader)])
analysis_router = APIRouter(prefix='/api', dependencies=[Depends(require_analysis_token)])
assistant_router = APIRouter(prefix='/api/assistant', dependencies=[Depends(require_assistant)])

MAX_JSON_BYTES = 1024 * 1024
INLINE_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'image/heic', 'image/avif',
                'video/mp4', 'video/quicktime', 'video/webm', 'audio/mpeg', 'audio/mp4', 'audio/wav',
                'application/pdf', 'text/plain'}


def content_length(request: Request) -> int | None:
    raw = request.headers.get('content-length')
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        raise ApiError(400, '请求长度无效')


async def read_json(request: Request) -> dict:
    length = content_length(request)
    require(length is None or length <= MAX_JSON_BYTES, '请求内容过大', 413)
    body = await request.body()
    require(len(body) <= MAX_JSON_BYTES, '请求内容过大', 413)
    try:
        payload = json.loads(body or b'{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ApiError(400, '请求格式无效')
    require(isinstance(payload, dict), '请求格式无效')
    return payload


@owner_router.get('/events/preview', summary='预览车票时间和日记计划')
def event_preview(request: Request, before: str | None = None):
    return feedback_response(request.app.state.analysis.event_preview(before))


@owner_router.post('/events/apply', summary='确认选中的时间调整')
async def apply_events(request: Request):
    return feedback_response(await run_in_threadpool(request.app.state.analysis.apply_events, await read_json(request)))


@owner_router.get('/reviews', summary='按周或月回顾记录、日程和项目')
def review(request: Request, period: str = 'week', date: str | None = None):
    return feedback_response(request.app.state.reviews.report(period, date))


@owner_router.get('/projects', summary='查看跟踪项目')
def projects(request: Request):
    return feedback_response(request.app.state.reviews.list_projects())


@owner_router.post('/projects', summary='创建跟踪项目')
async def new_project(request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.reviews.create_project, await read_json(request), request.headers.get('idempotency-key')))


@owner_router.get('/projects/{project_id}', summary='查看项目时间线和相关记录')
def project(request: Request, project_id: str, before: str | None = None):
    return feedback_response(request.app.state.reviews.project(project_id, before))


@owner_router.post('/projects/{project_id}/entries', summary='追加项目标记和依据')
async def add_entry(request: Request, project_id: str):
    return feedback_response(await run_in_threadpool(
        request.app.state.reviews.add_entry, project_id, await read_json(request), request.headers.get('idempotency-key')))


@owner_router.get('/profile', summary='查看私人学习记录')
def profile(request: Request, before: str | None = None):
    return feedback_response(request.app.state.feedback.learning.list(before))


@owner_router.post('/profile', summary='添加私人学习记录')
async def add_profile_item(request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.feedback.learning.create, await read_json(request), request.headers.get('idempotency-key')))


@owner_router.patch('/profile/{item_id}', summary='纠正、恢复或停用个人画像')
async def edit_profile_item(request: Request, item_id: str):
    return feedback_response(await run_in_threadpool(
        request.app.state.feedback.learning.edit, item_id, await read_json(request)))


@owner_router.post('/profile/{item_id}/preview', summary='预览适用的历史记录')
async def preview_alias(request: Request, item_id: str):
    return feedback_response(await run_in_threadpool(
        request.app.state.feedback.learning.preview, item_id, await read_json(request)))


@owner_router.post('/profile/{item_id}/apply', summary='仅对选中版本补充检索别名')
async def apply_alias(request: Request, item_id: str):
    return feedback_response(await run_in_threadpool(
        request.app.state.feedback.learning.apply, item_id, await read_json(request)))


@router.get('/tasks', summary='查看后台任务设置')
def task_settings(request: Request):
    require(request.app.state.settings.api_token_hashes, '请先配置 API_TOKENS', 403)
    return request.app.state.tasks.read()


@router.patch('/tasks/{task}', summary='修改一项后台任务的设置')
async def configure_task(task: str, request: Request):
    require(request.app.state.settings.api_token_hashes, '请先配置 API_TOKENS', 403)
    return await run_in_threadpool(request.app.state.tasks.configure, task, await read_json(request))


@assistant_router.get('/analysis-schedule', summary='查询今天是否到时且尚未执行整理')
def analysis_schedule(request: Request):
    return request.app.state.tasks.analysis_due()


@router.get('/calendar-worker', summary='查看 Google 日历同步状态')
def calendar_status(request: Request):
    require(request.app.state.settings.api_token_hashes, '请先配置 API_TOKENS', 403)
    return request.app.state.calendar.status()


@router.patch('/calendar-worker', summary='设置日历同步开关、时间和过滤规则')
async def calendar_configure(request: Request):
    require(request.app.state.settings.api_token_hashes, '请先配置 API_TOKENS', 403)
    return await run_in_threadpool(request.app.state.calendar.configure, await read_json(request))


# ===== 记录 =====

def _write_response(state, write, *args, receipt: bool = False, **kwargs) -> JSONResponse:
    # Keep the write, any attachment reads and JSON encoding in the same worker.
    doc, created = write(*args, **kwargs)
    if receipt:
        result = {'id': doc['rootId'], 'versionId': doc['_id']}
        if doc.get('manualProcessing') == 'recommend':
            result['manualProcessing'] = 'recommend'
    else:
        result = state.documents.public([doc])[0]
    return JSONResponse({'document': result}, status_code=201 if created else 200)


@router.post('/ingest', summary='记录一条：文字和/或文件', status_code=201)
async def ingest(request: Request, receipt: bool = False):
    state = request.app.state
    key = request.headers.get('idempotency-key')
    content_type = request.headers.get('content-type', '')
    if content_type.startswith('multipart/form-data'):
        settings = state.settings
        length = content_length(request)
        limit = settings.max_files_per_entry * settings.max_file_bytes + MAX_JSON_BYTES
        require(length is None or length <= limit, '请求内容过大', 413)
        form = await request.form(max_files=settings.max_files_per_entry + 1)
        try:
            content = form.get('content')
            require(content is None or isinstance(content, str), 'content 必须是文本字段')
            uploads = [f for f in form.getlist('files') if isinstance(f, UploadFile)]
            return await run_in_threadpool(
                _write_response, state, state.ingest.ingest, content, [],
                parts=[(f.file, f.filename, f.content_type) for f in uploads],
                captured_at=form.get('capturedAt'), key=key, receipt=receipt,
                channel=_channel(request, {}), kind=_kind(request))
        finally:
            await form.close()
    payload = await read_json(request)
    return await run_in_threadpool(
        _write_response, state, state.ingest.ingest, payload.get('content'), payload.get('fileIds'),
        captured_at=payload.get('capturedAt'), key=key, receipt=receipt,
        channel=_channel(request, payload), kind=_kind(request))


def _channel(request: Request, payload: dict) -> str:
    channel = payload.get('channel') if isinstance(payload.get('channel'), str) else None
    return (channel or ('web' if request.headers.get('x-memory-client') == 'web' else 'api'))[:40]


def _kind(request: Request) -> str:
    return 'manual' if request.headers.get('x-memory-client') == 'web' else 'api'


# ===== 分片上传 =====

@router.post('/uploads', status_code=201, summary='创建上传会话')
async def create_upload(request: Request):
    payload = await read_json(request)
    result = await run_in_threadpool(request.app.state.uploads.create, payload)
    return JSONResponse(result, status_code=201, headers={'Cache-Control': 'no-store'})


@router.head('/uploads/{upload_id}', summary='查询已接收字节数')
def upload_offset(upload_id: str, request: Request):
    info = request.app.state.uploads.offset(upload_id)
    return Response(headers={'Upload-Offset': str(info['received']), 'Upload-Length': str(info['total']),
                             'Upload-Storage-Tier': info.get('storageTier', 'hot'),
                             'Cache-Control': 'no-store'})


@router.get('/uploads/{upload_id}', summary='查询上传进度')
def upload_status(upload_id: str, request: Request):
    return request.app.state.uploads.offset(upload_id)


@router.patch('/uploads/{upload_id}', summary='按 offset 追加分片')
async def append_upload(upload_id: str, request: Request):
    try:
        offset = int(request.headers.get('upload-offset', ''))
    except ValueError:
        raise ApiError(400, '缺少有效的 Upload-Offset')
    limit = request.app.state.settings.chunk_bytes
    length = content_length(request)
    require(length is None or length <= limit, f'分片不能超过 {limit // (1024 * 1024)} MB', 413)
    data = await request.body()
    return await run_in_threadpool(request.app.state.uploads.append, upload_id, offset, data)


@router.post('/uploads/{upload_id}/complete', summary='完成上传，返回文件信息')
def complete_upload(upload_id: str, request: Request):
    return {'file': request.app.state.uploads.complete(upload_id)}


@router.post('/uploads/{upload_id}/renew', summary='续签 OSS 直传地址')
def renew_upload(upload_id: str, request: Request):
    return JSONResponse(request.app.state.uploads.renew(upload_id), headers={'Cache-Control': 'no-store'})


@router.delete('/uploads/{upload_id}', summary='取消上传')
def cancel_upload(upload_id: str, request: Request):
    return request.app.state.uploads.cancel(upload_id)


# ===== 读取 =====

@reader_router.get('/documents', summary='记录列表与搜索')
def list_documents(request: Request, q: str = '', limit: int | None = None,
                   section: str = '', before: str | None = None, order: str = '', pinned_page: bool = False,
                   view: str = ''):
    # The service already converts dates and attachments to JSON values. Serialize large
    # pages in the worker thread without another recursive conversion on the event loop.
    documents = request.app.state.documents
    require(view in ('', 'card'), 'view 只能是 card 或留空')
    if section == 'pinned':
        if order == 'revised':
            page = documents.latest_page(q, limit, before, pinned_only=True)
        else:
            page = {'documents': documents.pinned_list(q)}
    elif section == 'latest':
        page = documents.latest_page(q, limit, before)
    elif section == 'all':
        page = documents.latest_page(q, limit, before, include_pinned=True, include_status=view != 'card')
        if pinned_page and not before:
            page['pinnedPage'] = documents.latest_page(q, limit, pinned_only=True)
    else:
        require(section == '', 'section 只能是 pinned、latest 或 all')
        page = {'documents': documents.list(q, limit)}
    return JSONResponse(page)


@reader_router.get('/documents/{doc_id}', summary='单条记录')
def get_document(doc_id: str, request: Request):
    return JSONResponse({'document': request.app.state.documents.get(doc_id)})


@reader_router.get('/target-timeline', summary='按目标时间查看某一天的记录')
def target_timeline(request: Request, date: str | None = None):
    return JSONResponse(request.app.state.documents.target_timeline(date))


@reader_router.get('/target-timeline/week', summary='按目标时间查看一周的记录')
def target_week(request: Request, date: str | None = None):
    return JSONResponse(request.app.state.documents.target_week(date))


# ===== 整理 =====

@owner_router.get('/documents/{doc_id}/recommendations', summary='查看当前手动记忆的整理推荐')
def recommendations(doc_id: str, request: Request):
    return feedback_response(request.app.state.recommendations.get(doc_id))


@owner_router.post('/documents/{doc_id}/recommendations/retry', summary='重试失败的实时整理')
async def retry_recommendations(doc_id: str, request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.recommendations.retry, doc_id, await read_json(request)))


@owner_router.post('/documents/{doc_id}/recommendations/accept', summary='确认一份推荐并追加新版本', status_code=201)
async def accept_recommendation(doc_id: str, request: Request):
    state = request.app.state
    return await run_in_threadpool(_write_response, state, state.recommendations.accept, state.ingest,
                                   doc_id, await read_json(request), request.headers.get('idempotency-key'))


@owner_router.post('/documents/{doc_id}/recommendations/reject', summary='拒绝当前版本的整理推荐并保留原文')
async def reject_recommendations(doc_id: str, request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.recommendations.reject, doc_id, await read_json(request)))


@analysis_router.get('/documents/{doc_id}/analysis', summary='读取当前版本的整理结果')
def get_analysis(doc_id: str, request: Request):
    return request.app.state.analysis.get(doc_id)


@analysis_router.put('/documents/{doc_id}/analysis', summary='更新当前版本的整理结果')
async def put_analysis(doc_id: str, request: Request):
    payload = await read_json(request)
    analysis = await run_in_threadpool(request.app.state.analysis.put, doc_id, payload)
    return {'analysis': analysis}


@analysis_router.get('/documents/{doc_id}/target-time', summary='读取当前版本的目标时间整理结果')
def get_target_time(doc_id: str, request: Request):
    return request.app.state.analysis.get_target_time(doc_id)


@analysis_router.put('/documents/{doc_id}/target-time', summary='设置当前版本的目标时间整理结果')
async def put_target_time(doc_id: str, request: Request):
    payload = await read_json(request)
    return await run_in_threadpool(request.app.state.analysis.put_target_time, doc_id, payload)


@router.patch('/documents/{doc_id}/target-time', summary='延期当前版本的目标')
async def postpone_target_time(doc_id: str, request: Request):
    state = request.app.state
    require(state.settings.api_token_hashes, '请先配置 API_TOKENS', 403)
    payload = await read_json(request)
    return await run_in_threadpool(state.analysis.postpone_target_time, doc_id, payload, state.settings.timezone)


@analysis_router.get('/documents/{doc_id}/analysis/notes', summary='分页读取当前版本的整理思考')
def list_analysis_notes(doc_id: str, request: Request, before: str | None = None):
    return request.app.state.analysis.list_notes(doc_id, before)


@analysis_router.post('/documents/{doc_id}/analysis/notes', summary='追加一条整理思考', status_code=201)
async def append_analysis_note(doc_id: str, request: Request):
    payload = await read_json(request)
    note, created = await run_in_threadpool(request.app.state.analysis.append_note, doc_id, payload,
                                           request.headers.get('idempotency-key'))
    return JSONResponse({'note': note}, status_code=201 if created else 200)


@assistant_router.post('/analysis-runs', summary='记录一次整理执行结果')
async def record_analysis_run(request: Request):
    payload = await read_json(request)
    return await run_in_threadpool(request.app.state.status.record_analysis_run, payload.get('ok'),
                                   request.headers.get('idempotency-key'))


# ===== 整理提问与反馈 =====

def feedback_response(body: dict) -> JSONResponse:
    return JSONResponse(body, headers={'Cache-Control': 'no-store'})


@owner_router.get('/copilot', summary='助理近期对话、行动事项及日周整理')
def copilot(request: Request):
    return feedback_response(request.app.state.copilot.overview())


@owner_router.get('/copilot/usage', summary='读取近 30 天 OpenAI 和 Poe 官方用量、费用及汇总')
def model_usage(request: Request, refresh: bool = False):
    return feedback_response(request.app.state.copilot.usage.report(refresh=refresh))


@owner_router.post('/copilot/ask', summary='结合笔记、日程和项目提问')
async def ask_copilot(request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.copilot.ask, await read_json(request), request.headers.get('idempotency-key')))


@owner_router.post('/copilot/projects', summary='校正当前笔记的项目归属')
async def classify_note(request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.copilot.state.classify, await read_json(request)))


@owner_router.get('/copilot/projects/{project_id}', summary='查看项目档案和近期关联记录')
def project_profile(project_id: str, request: Request):
    return feedback_response({'project': request.app.state.copilot.state.projects.detail(project_id)})


@owner_router.patch('/copilot/projects/{project_id}', summary='纠正项目档案或交还助理维护')
async def correct_project_profile(project_id: str, request: Request):
    profile = await run_in_threadpool(
        request.app.state.copilot.state.projects.correct, project_id, await read_json(request))
    return feedback_response({'project': profile})


@owner_router.post('/copilot/tasks/{task_id}', summary='修改助理事项状态')
async def update_copilot_task(task_id: str, request: Request):
    return feedback_response(await run_in_threadpool(
        request.app.state.copilot.state.set_status, task_id, await read_json(request)))


@router.get('/questions', summary='读取待回答的问题')
def pending_questions(request: Request, before: str | None = None):
    return feedback_response(request.app.state.feedback.pending(before))


@router.post('/questions/{question_id}/response', summary='回答或永久跳过问题')
async def respond_to_question(question_id: str, request: Request):
    payload = await read_json(request)
    question = await run_in_threadpool(request.app.state.feedback.respond, question_id, payload)
    if question['status'] == 'answered':
        request.app.state.recommendations.notify('answer:' + question_id)
    return feedback_response({'question': question})


@assistant_router.post('/questions', summary='为当前版本提交问题')
async def create_question(request: Request):
    payload = await read_json(request)
    question = await run_in_threadpool(request.app.state.feedback.create, payload)
    return feedback_response({'question': question})


@assistant_router.get('/answers', summary='读取待消化的回答')
def unprocessed_answers(request: Request, before: str | None = None):
    return feedback_response(request.app.state.feedback.answers(before))


@assistant_router.put('/answers/{question_id}/result', summary='应用回答整理并保存私有笔记')
async def process_answer(question_id: str, request: Request):
    payload = await read_json(request)
    result = await run_in_threadpool(request.app.state.feedback.process, question_id, payload)
    return feedback_response(result)


@assistant_router.get('/profile', summary='读取助手私有笔记及证据来源')
def assistant_profile(request: Request, before: str | None = None):
    return feedback_response(request.app.state.feedback.profile(before))


@router.get('/documents/{doc_id}/versions', summary='历史版本，最新在前')
def list_versions(doc_id: str, request: Request):
    return JSONResponse({'versions': request.app.state.documents.versions(doc_id)})


@router.post('/documents/{doc_id}/versions', summary='编辑：用新文字生成新版本，旧版本保留', status_code=201)
async def revise_document(doc_id: str, request: Request):
    state = request.app.state
    payload = await read_json(request)
    return await run_in_threadpool(
        _write_response, state, state.ingest.revise, doc_id, payload.get('content'), payload.get('baseVersionId'),
        key=request.headers.get('idempotency-key'), channel=_channel(request, payload), kind=_kind(request))


@router.post('/documents/{doc_id}/versions/{version_id}/restore', summary='回滚：用旧版本的文字生成新版本',
             status_code=201)
async def restore_version(doc_id: str, version_id: str, request: Request):
    state = request.app.state
    payload = await read_json(request)
    return await run_in_threadpool(
        _write_response, state, state.ingest.restore, doc_id, version_id, payload.get('baseVersionId'),
        key=request.headers.get('idempotency-key'), channel=_channel(request, payload), kind=_kind(request))


@router.patch('/documents/{doc_id}/pin', summary='置顶或取消置顶')
async def pin_document(doc_id: str, request: Request):
    payload = await read_json(request)
    doc = await run_in_threadpool(request.app.state.documents.pin, doc_id, payload.get('pinned'))
    return {'document': doc}


@router.get('/timeline', summary='某一天的记录')
def timeline(request: Request, date: str):
    return JSONResponse({'documents': request.app.state.documents.timeline(date)})


@router.get('/status', summary='系统状态与告警（数据库、文件存储、异地备份）')
def system_status(request: Request):
    return request.app.state.status.report()


@router.post('/status/acks', summary='收到告警：{ids}，所有设备同步')
async def acknowledge_alerts(request: Request):
    payload = await read_json(request)
    count = await run_in_threadpool(request.app.state.status.acknowledge, payload.get('ids'))
    return {'acknowledged': count}


@reader_router.get('/files/{file_id}/content', summary='读取文件，支持 Range')
def file_content(file_id: str, request: Request, download: bool = False):
    state = request.app.state
    row = state.db.files.find_one({'_id': file_id, 'state': 'committed'})
    require(row is not None and row.get('docId'), '文件不存在', 404)
    if getattr(request.state, 'assistant', False):
        require(state.documents.has_active_attachment(row['docId'], file_id), '文件不存在', 404)
    if row.get('storageTier') == 'oss':
        return RedirectResponse(state.uploads.download_url(row), status_code=302,
                                headers={'Cache-Control': 'private, no-store', 'Referrer-Policy': 'no-referrer'})
    path = state.store.final_path(file_id)
    require(path.is_file(), '文件不存在', 404)
    mime = row['mimeType']
    disposition = 'inline' if not download and mime in INLINE_TYPES else 'attachment'
    headers = {
        'Content-Disposition': f"{disposition}; filename*=UTF-8''{quote(row['originalName'], safe='')}",
        'Cache-Control': 'private, max-age=31536000, immutable',
        'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'none'; sandbox",
        'ETag': f'"{row["sha256"]}"',
    }
    return FileResponse(path, media_type=mime, headers=headers)
