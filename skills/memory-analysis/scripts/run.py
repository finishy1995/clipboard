#!/usr/bin/env python3
"""Process all pending Memory versions in batches of ten."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

BATCH_SIZE = 10
IMAGE_EXTENSIONS = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp'}
MAX_IMAGE_BYTES = 100 * 1024 * 1024
PROMPT = Path(__file__).with_name('prompt.txt')
ANSWERS = '/api/assistant/answers'


class RunError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def assistant_token(env_file):
    tokens = os.environ.get('ASSISTANT_API_TOKENS', '')
    if not tokens and env_file is not None:
        for line in env_file.read_text().splitlines():
            name, sep, value = line.strip().partition('=')
            if sep and name == 'ASSISTANT_API_TOKENS':
                tokens = ' '.join(shlex.split(value, comments=True))
                break
    for token in tokens.split(','):
        if token.strip():
            return token.strip()
    raise RunError('缺少 ASSISTANT_API_TOKENS')


def document_path(doc):
    return '/api/documents/' + quote(doc['id'], safe='')


def local_files(doc):
    # Memory exposes SHA-256 for local attachments and null for OSS objects.
    return [file for file in doc['files'] if file.get('sha256')]


def image_ids(doc):
    return {file['id'] for file in local_files(doc) if file['mimeType'] in IMAGE_EXTENSIONS}


class Memory:
    def __init__(self, base, token):
        url = urlsplit(base)
        local_http = url.scheme == 'http' and url.hostname in {'127.0.0.1', 'localhost', '::1'}
        if (not url.hostname or (url.scheme != 'https' and not local_http)
                or url.username or url.password or url.query or url.fragment or url.path.strip('/')):
            raise RunError('Memory 地址必须为本机 HTTP 或 HTTPS 服务根地址')
        self.base = base.rstrip('/')
        self.token = token
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, method='GET', payload=None, *, key=None, image=False):
        headers = {'Authorization': 'Bearer ' + self.token}
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode()
            headers['Content-Type'] = 'application/json'
        if key:
            headers['Idempotency-Key'] = key
        request = Request(self.base + path, data=data, headers=headers, method=method)
        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=30) as response:
                    if image:
                        content = response.read(MAX_IMAGE_BYTES + 1)
                        if len(content) > MAX_IMAGE_BYTES:
                            raise RunError('图片超出下载大小上限')
                        return content
                    return json.load(response)
            except HTTPError as exc:
                if exc.code not in {429, 500, 502, 503, 504} or attempt == 2:
                    raise
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
            time.sleep(2 ** attempt)

    def batches(self):
        batch = []
        cursor = None
        cursors, versions = set(), set()
        while True:
            params = {'section': 'all', 'limit': 100}
            if cursor:
                params['before'] = cursor
            page = self.request('/api/documents?' + urlencode(params))
            for doc in page['documents']:
                if type(doc.get('analyzed')) is not bool:
                    raise RunError('列表缺少 analyzed 标记，无法判断待整理版本')
                if type(doc.get('targetTimeAnalyzed')) is not bool:
                    raise RunError('列表缺少 targetTimeAnalyzed 标记，需要升级 Memory 服务')
                version = doc['versionId']
                if (doc['analyzed'] and doc['targetTimeAnalyzed']) or version in versions:
                    continue
                versions.add(version)
                batch.append(doc)
                if len(batch) == BATCH_SIZE:
                    yield batch
                    batch = []
            cursor = page['nextCursor']
            if cursor is None:
                break
            if cursor in cursors:
                raise RunError('分页游标重复')
            cursors.add(cursor)
        if batch:
            yield batch

    def feedback_pages(self, path, key):
        cursor = None
        seen = set()
        while True:
            page = self.request(path + ('?' + urlencode({'before': cursor}) if cursor else ''))
            yield from page[key]
            cursor = page['nextCursor']
            if cursor is None:
                return
            if cursor in seen:
                raise RunError('反馈分页游标重复')
            seen.add(cursor)

    def profile(self):
        learned = {}
        for row in self.feedback_pages('/api/assistant/profile', 'evidence'):
            for observation in row['observations']:
                key, context, value = (observation[field] for field in ('key', 'context', 'value'))
                learned.setdefault((key, context), Counter())[value] += 1
        return [{'key': key, 'context': context, 'sampleSize': sum(counts.values()),
                 'values': [{'value': value, 'count': count} for value, count in counts.most_common()]}
                for (key, context), counts in learned.items()]

    def save(self, doc, result):
        path = document_path(doc) + '/analysis'
        current = self.request(path)
        if current['versionId'] != doc['versionId']:
            raise RunError('当前版本已切换')
        needs_analysis = current['analysis'] is None
        needs_target = not doc.get('targetTimeAnalyzed', False)
        if needs_analysis:
            payload = {field: result[field] for field in ('versionId', *ANALYSIS_FIELDS, 'images')}
            if question := result['question']:
                self.request('/api/assistant/questions', 'POST',
                             {'documentId': doc['id'], 'versionId': doc['versionId'], **question})
            if note := result['note']:
                key = hashlib.sha256((doc['versionId'] + '\n' + note).encode()).hexdigest()
                self.request(path + '/notes', 'POST',
                             {'versionId': doc['versionId'], 'content': note}, key='memory-analysis-' + key)
            self.request(path, 'PUT', payload)
            saved = self.request(path)
            if not saved['analysis'] or any(saved['analysis'].get(k) != v for k, v in payload.items()):
                raise RunError('整理结果回读校验失败')
        if needs_target:
            target_path = document_path(doc) + '/target-time'
            target = self.request(target_path, 'PUT', {'versionId': doc['versionId'],
                                  'targetTime': result['targetTime'], 'onlyIfPending': True})
            if target['versionId'] != doc['versionId'] or target['targetTimeAnalyzed'] is not True:
                raise RunError('目标时间写回校验失败')
        return needs_analysis or needs_target


def object_schema(**fields):
    return {'type': 'object', 'properties': fields, 'required': list(fields),
            'additionalProperties': False}


STRING = {'type': 'string'}
WORDS = {'type': 'array', 'items': STRING}
ANALYSIS_FIELDS = {'tags': WORDS, 'aliases': WORDS, 'description': STRING}
QUESTION = object_schema(question=STRING, options=WORDS)
IMAGE = object_schema(fileId=STRING, ocrText=STRING, description=STRING)
OBSERVATION = object_schema(key=STRING, context=STRING, value=STRING)
TARGET_TIME = {'anyOf': [object_schema(precision={'type': 'string', 'enum': ['month', 'week', 'day', 'hour', 'minute']},
                                       value=STRING), {'type': 'null'}]}


def schema():
    item = object_schema(versionId=STRING, **ANALYSIS_FIELDS, images={'type': 'array', 'items': IMAGE},
                         targetTime=TARGET_TIME, note={'type': ['string', 'null']},
                         question={'anyOf': [QUESTION, {'type': 'null'}]})
    return object_schema(results={'type': 'array', 'items': item})


def answer_schema():
    return object_schema(analysis={'anyOf': [object_schema(**ANALYSIS_FIELDS), {'type': 'null'}]},
                         observations={'type': 'array', 'items': OBSERVATION})


def checked_text(value, limit):
    if not isinstance(value, str) or any('\ud800' <= char <= '\udfff' for char in value):
        raise RunError('模型返回了无效文本')
    return value.strip()[:limit].rstrip()


def checked_result(doc, result):
    fields = {'versionId': doc['versionId']}
    for field in ('tags', 'aliases'):
        terms = result[field]
        if not isinstance(terms, list):
            raise RunError('标签或别名格式无效')
        terms = (checked_text(term, 200) for term in terms[:50])
        fields[field] = list(dict.fromkeys(term for term in terms if term))

    images = result['images']
    ids = [image['fileId'] for image in images]
    if len(ids) != len(set(ids)) or set(ids) != image_ids(doc):
        raise RunError('图片整理结果与来源附件不匹配')
    fields['targetTime'] = result['targetTime']
    fields['images'] = [
        {'fileId': image['fileId'], 'ocrText': checked_text(image['ocrText'], 30000),
         'description': checked_text(image['description'], 1000)} for image in images]
    fields['description'] = checked_text(result['description'], 2000)
    fields['note'] = checked_text(result['note'], 10000) if result['note'] is not None else None
    question = result['question']
    fields['question'] = None
    if question is not None:
        prompt = checked_text(question['question'], 1000)
        options = list(dict.fromkeys(filter(None, (checked_text(option, 200) for option in question['options'][:50]))))
        if prompt:
            fields['question'] = {'question': prompt, 'options': options}
    if not (fields['tags'] or fields['aliases'] or fields['description']
            or any(image['ocrText'] or image['description'] for image in fields['images'])):
        raise RunError('模型没有生成可检索内容')
    return fields


def model_input(api, doc, directory, offset):
    metadata = {field: doc[field] for field in ('versionId', 'capturedLocalAt', 'content')}
    metadata['files'] = []
    attachments = []
    for file in local_files(doc):
        item = {field: file[field] for field in ('name', 'mimeType')}
        extension = IMAGE_EXTENSIONS.get(file['mimeType'])
        if extension:
            number = offset + len(attachments) + 1
            content = api.request('/api/files/' + quote(file['id'], safe='') + '/content', image=True)
            if len(content) != file['size'] or hashlib.sha256(content).hexdigest() != file['sha256']:
                raise RunError('附件校验失败')
            path = directory / f'image-{number}{extension}'
            path.write_bytes(content)
            attachments.append(str(path))
            item.update(fileId=file['id'], imageNumber=number)
        metadata['files'].append(item)
    return metadata, attachments


def run_model(codex, directory, prompt, output_schema, attachments=()):
    output = directory / 'result.json'
    schema_path = directory / 'schema.json'
    schema_path.write_text(json.dumps(output_schema))
    command = [str(codex), '-a', 'never', 'exec', '--sandbox', 'read-only',
               '--skip-git-repo-check', '--ignore-user-config', '--ephemeral',
               '--model', 'gpt-6.3-astra', '-c', 'model_reasoning_effort="medium"',
               '--output-schema', str(schema_path), '--output-last-message', str(output)]
    if attachments:
        command.extend(['--image', *attachments])
    command.extend(['--', '-'])
    env = {name: os.environ[name] for name in ('HOME', 'USER', 'LOGNAME', 'PATH', 'TMPDIR',
                                              'LANG', 'LC_ALL', 'CODEX_HOME') if name in os.environ}
    env['PATH'] = str(codex.parent) + os.pathsep + env.get('PATH', os.defpath)
    completed = subprocess.run(command, cwd=directory, env=env, input=prompt, text=True, timeout=900,
                               encoding='utf-8', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if completed.returncode or not output.is_file():
        raise RunError(f'Codex 未返回整理结果（退出码 {completed.returncode}）')
    return json.loads(output.read_text())


def analyze(codex, directory, records, attachments, profile):
    prompt = (PROMPT.read_text() + '\n\n已有私有笔记（JSON）\n' + json.dumps(profile, ensure_ascii=False)
              + '\n\nMemory 输入资料（JSON）\n' + json.dumps(records, ensure_ascii=False))
    results = run_model(codex, directory, prompt, schema(), attachments)['results']
    by_version = {item['versionId']: item for item in results}
    if len(results) != len(by_version) or set(by_version) != {doc['versionId'] for doc in records}:
        raise RunError('Codex 输出的版本与批次不匹配')
    return by_version


def process_answer(api, row, resolve_codex, profile):
    path = ANSWERS + '/' + quote(row['id'], safe='') + '/result'
    result = {}
    if not row['staged']:
        context = {'question': row['question'], 'answer': row['answer'], 'profile': profile}
        single = row.get('documentId') and len(row.get('sourceIds', [])) <= 1
        doc_path = document_path({'id': row['documentId']}) if single else None
        current = api.request(doc_path)['document'] if doc_path else None
        can_update = current is not None and current['versionId'] == row['versionId']
        if can_update:
            state = api.request(doc_path + '/analysis')
            existing = state['analysis']
            if state['versionId'] != row['versionId']:
                raise RunError('当前版本已切换')
            if existing is None and image_ids(current):
                # The question may have arrived before its initial image analysis was committed.
                with tempfile.TemporaryDirectory(prefix='memory-answer-images-') as tmp:
                    directory = Path(tmp)
                    record, attachments = model_input(api, current, directory, 0)
                    first_pass = analyze(resolve_codex(), directory, [record], attachments, profile)
                draft = checked_result(current, first_pass[current['versionId']])
                draft['question'] = None
                api.save(current, draft)
                state = api.request(doc_path + '/analysis')
                if state['versionId'] != row['versionId']:
                    raise RunError('当前版本已切换')
                existing = state['analysis']
            context['content'] = current['content']
            context['analysis'] = ({key: existing[key] for key in ANALYSIS_FIELDS} if existing else None)
        context['canUpdateAnalysis'] = can_update
        prompt = Path(__file__).with_name('answer.txt').read_text() + '\n\n' + json.dumps(context, ensure_ascii=False)
        with tempfile.TemporaryDirectory(prefix='memory-answer-') as tmp:
            result = run_model(resolve_codex(), Path(tmp), prompt, answer_schema())
        if not can_update:
            result['analysis'] = None
    saved = api.request(path, 'PUT', result)
    if not saved.get('processedAt'):
        raise RunError('回答尚未完成处理')


def error_reason(exc):
    if isinstance(exc, HTTPError):
        return f'Memory HTTP {exc.code}'
    if isinstance(exc, RunError):
        return str(exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        return 'Codex 超时'
    if isinstance(exc, (URLError, TimeoutError)):
        return 'Memory 请求超时或连接失败'
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return '响应格式无效'
    return type(exc).__name__


RUN_ERRORS = (RunError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired)


def process_batch(api, docs, resolve_codex, batch_number, profile):
    ready, records, attachments = [], [], []
    saved = skipped = failed = 0
    with tempfile.TemporaryDirectory(prefix='memory-analysis-') as temp:
        directory = Path(temp)
        for index, doc in enumerate(docs, 1):
            try:
                if not doc['content'].strip() and not local_files(doc):
                    empty = {'versionId': doc['versionId'], 'tags': [], 'aliases': [],
                             'description': '', 'images': [], 'targetTime': None, 'note': None, 'question': None}
                    if api.save(doc, empty):
                        saved += 1
                    else:
                        skipped += 1
                    continue
                record, images = model_input(api, doc, directory, len(attachments))
            except RUN_ERRORS as exc:
                print(f'第 {batch_number} 批第 {index} 条读取或登记失败（{error_reason(exc)}）', file=sys.stderr)
                failed += 1
                continue
            ready.append((index, doc))
            records.append(record)
            attachments.extend(images)

        if not ready:
            return saved, skipped, failed
        try:
            results = analyze(resolve_codex(), directory, records, attachments, profile)
        except RUN_ERRORS as exc:
            print(f'第 {batch_number} 批分析失败（{error_reason(exc)}）', file=sys.stderr)
            return saved, skipped, failed + len(ready)

        for index, doc in ready:
            try:
                if api.save(doc, checked_result(doc, results[doc['versionId']])):
                    saved += 1
                else:
                    skipped += 1
            except RUN_ERRORS as exc:
                print(f'第 {batch_number} 批第 {index} 条写回失败（{error_reason(exc)}）', file=sys.stderr)
                failed += 1
    return saved, skipped, failed


def run(api, *, dry_run, codex_bin):
    pending = saved = skipped = failed = batches = 0
    codex = None
    def resolve_codex():
        nonlocal codex
        if codex is None:
            codex_path = shutil.which(codex_bin)
            if not codex_path:
                raise RunError('找不到 Codex CLI，请用 --codex-bin 指定路径')
            codex = Path(codex_path).absolute()
        return codex

    try:
        if not dry_run:
            answers = api.feedback_pages(ANSWERS, 'answers')
            profile = api.profile()
            processed = answer_failed = 0
            for row in answers:
                try:
                    process_answer(api, row, resolve_codex, profile)
                    processed += 1
                except RUN_ERRORS as exc:
                    print(f'回答处理失败（{error_reason(exc)}）', file=sys.stderr)
                    answer_failed += 1
            if processed or answer_failed:
                print(f'回答处理 {processed} 条，失败 {answer_failed} 条', flush=True)
            failed += answer_failed
            if processed:
                profile = api.profile()
        for batch in api.batches():
            batches += 1
            pending += len(batch)
            print(f'第 {batches} 批，{len(batch)} 条', flush=True)
            if not dry_run:
                new_saved, new_skipped, new_failed = process_batch(api, batch, resolve_codex, batches, profile)
                saved += new_saved
                skipped += new_skipped
                failed += new_failed
    except RUN_ERRORS as exc:
        print(f'本轮中断（{error_reason(exc)}）', file=sys.stderr)
        failed += 1

    if not dry_run:
        try:
            api.request('/api/assistant/analysis-runs', 'POST', {'ok': failed == 0}, key=uuid4().hex)
        except RUN_ERRORS as exc:
            print(f'记录整理执行结果失败（{error_reason(exc)}）', file=sys.stderr)
            failed += 1

    print(f'待整理 {pending} 条，共 {batches} 批' if dry_run else
          f'共 {batches} 批，待整理 {pending} 条，完成 {saved} 条，已整理跳过 {skipped} 条，'
          f'失败 {failed} 项', flush=True)
    return int(failed > 0)


def main():
    parser = argparse.ArgumentParser(description='按每批十条整理全部待处理的 Memory 记录')
    parser.add_argument('--base-url', default='http://127.0.0.1:8016')
    parser.add_argument('--env-file', type=Path)
    parser.add_argument('--codex-bin', default='codex')
    parser.add_argument('--dry-run', action='store_true', help='仅从 API 统计待整理数量和批次')
    parser.add_argument('--scheduled', action='store_true', help='仅在服务器计划到时且当天尚未执行时整理')
    args = parser.parse_args()
    try:
        api = Memory(args.base_url, assistant_token(args.env_file))
        if args.dry_run:
            return run(api, dry_run=True, codex_bin=args.codex_bin)
        lock = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'memory-analysis.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open('a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('已有 Memory 整理任务运行')
                return 0
            if args.scheduled and not api.request('/api/assistant/analysis-schedule')['due']:
                return 0
            return run(api, dry_run=False, codex_bin=args.codex_bin)
    except RUN_ERRORS as exc:
        print(f'Memory 整理启动失败（{error_reason(exc)}）', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
