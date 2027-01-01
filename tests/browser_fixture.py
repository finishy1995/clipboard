"""Loopback-only browser smoke fixture backed by mongomock and a new temp directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import mongomock
import uvicorn
from fastapi import Request, Response

from app import __version__
from app.config import ModelProvider, Settings
from app.main import HTML_HEADERS, create_app
from app.oss import ObjectInfo, OssConfig

OWNER = 'memory-smoke-owner'
ASSISTANT = 'memory-smoke-assistant'
LEGACY_REVISION = '6509403688b7b6c1bd793fab8112578ede062e82'
OSS_CONFIG = OssConfig('browser-fixture', 'cn-hangzhou', 'https://memory-oss.invalid',
                       'fixture-key', 'fixture-secret', cname=True)


class BrowserOss:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir()

    def sign_upload(self, key, size, expires):
        return {'url': f'{OSS_CONFIG.origin}/{key}?fixture=upload', 'method': 'PUT',
                'headers': {'Content-Length': str(size), 'x-oss-forbid-overwrite': 'true'}}

    def head(self, key):
        object_path = self.root / Path(key).name
        return ObjectInfo(object_path.stat().st_size, 'fixture-etag') if object_path.exists() else None

    def sign_download(self, key, name):
        return f'{OSS_CONFIG.origin}/{key}?fixture=download'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--fixture-dir', type=Path, required=True)
    parser.add_argument('--oss', action='store_true', help='Simulate a private attachment bucket')
    parser.add_argument('--recommendations', action='store_true', help='Use offline recommendation fixtures')
    args = parser.parse_args()
    root = args.fixture_dir.resolve()
    hot = root / 'hot'
    hot.mkdir()
    mode = root / 'shell-version'
    mode.write_text('current')
    identity = secrets.token_hex(16)
    (root / 'fixture-id').write_text(identity)

    def hash_token(token: str) -> frozenset[str]:
        return frozenset({hashlib.sha256(token.encode()).hexdigest()})

    settings = Settings(mongo_uri='mongodb://unused.invalid/browser_smoke', hot_root=hot,
                        oss=OSS_CONFIG if args.oss else None, oss_upload_mode='enabled' if args.oss else 'legacy',
                        api_token_hashes=hash_token(OWNER), assistant_token_hashes=hash_token(ASSISTANT))
    db = mongomock.MongoClient(tz_aware=True).get_database('browser_smoke')
    if args.recommendations:
        from app.services import recommendation_model
        from app.services.memory_providers import AtlasMemory
        from app.services.recommendation_model import RecommendationModel

        compatible = ModelProvider('aux', 'fixture-aux', 'https://service.invalid/v1', 'chat-example', 'chat', False)
        settings = replace(settings, openai_api_key='fixture', aae_project_id='fixture',
                           model_providers=(compatible,), aae_service_account_token='fixture')
        db.llm_provider_state.insert_one({'_id': 'aux', 'exhausted': True})
        AtlasMemory.remember = Mock()
        AtlasMemory.recall = Mock(return_value=[])

        def select_projects(packet):
            return {'projectIds': [packet['projects'][0]['id']]}, {'call_id': 'fixture'}

        RecommendationModel.select_projects = Mock(side_effect=select_projects)

        def offline(name, parts):
            if name == 'image_description':
                return {'description': '示例图片'}
            packet = json.loads(parts[0]['text'])
            tools = {'read_notes': [], 'read_projects': [], 'read_schedule': False, 'read_tasks': False}
            if name == 'ask_tools':
                tools.update(read_notes=[n['id'] for n in packet['catalog'][:1]], read_tasks=True)
                return {'tools': tools, 'searches': []}
            ids = [n['id'] for n in packet['notes'][:1]]
            if name == 'ask':
                reply = {'answer': '周五讨论搜索改进。', 'sourceIds': ids, 'searches': [], 'profileChanges': []}
                if 'catalog' in packet:
                    reply['tools'] = tools
                return reply
            output = {'projects': [], 'tasks': [], 'questions': [], 'observations': [], 'resolved': [],
                      'summary': '整理完毕', 'suggestions': [], 'sourceIds': ids}
            if name in ('day', 'week'):
                output.update(tools={})
            if name == 'note':
                output.update(
                    profileClues=[], analysis={'tags': ['搜索'], 'aliases': [], 'description': '讨论搜索改进'}, targetTime=None,
                    recommendations=[
                        {'template': 'note', 'content': '周五讨论搜索改进。'},
                        {'template': 'checklist', 'content': '周五\n- 讨论搜索改进'},
                        {'template': 'spec', 'content': '搜索改进\n周五讨论范围。'}],
                    projects=[{'name': '搜索优化', 'summary': '周五讨论', 'sourceIds': ids,
                               'description': '改进笔记搜索', 'aliases': [], 'details': '提高查找效率',
                               'status': 'active'}],
                    tasks=[{'id': '', 'title': '准备搜索改进方案', 'project': '搜索优化', 'status': 'open',
                            'reason': '周五讨论', 'sourceIds': ids}],
                    questions=[{'question': '需要整理搜索场景吗？', 'context': '搜索优化', 'options': [],
                                'sourceIds': ids}])
                if not packet['recommend']:
                    # The second pass may omit the project after the text was rewritten.
                    output['projects'] = []
            return output

        def offline_response(*args, **kwargs):
            body = kwargs['json']
            result = offline(body['text']['format']['name'], body['input'][0]['content'])
            return {'status': 'completed', 'output': [{'type': 'message', 'content': [
                {'type': 'output_text', 'text': json.dumps(result)}]}]}

        recommendation_model.remote_json = offline_response
    app = create_app(settings, db, BrowserOss(root / 'mock-objects') if args.oss else None)
    shell_files = {
        '/': ('static/index.html', 'dist/index.html', 'text/html; charset=utf-8'),
        '/service-worker.js': ('static/service-worker.js', 'service-worker.js', 'application/javascript'),
        '/manifest.webmanifest': ('static/manifest.webmanifest', 'manifest.webmanifest', 'application/manifest+json'),
    }
    old_shell = {route: subprocess.check_output(['git', 'show', f'{LEGACY_REVISION}:{old_path}'])
                 for route, (old_path, _, _) in shell_files.items()}

    @app.middleware('http')
    async def browser_fixture(request: Request, call_next):
        if request.url.path == '/health':
            response = await call_next(request)
            response.headers['X-Memory-Browser-Fixture'] = identity
            return response
        if request.url.path in shell_files:
            version = mode.read_text().strip()
            _, current, mime = shell_files[request.url.path]
            headers = HTML_HEADERS if request.url.path == '/' else {'Cache-Control': 'no-cache'}
            if version == 'legacy':
                body = old_shell[request.url.path].replace(b'__APP_VERSION__', b'0.8.0')
                return Response(body, media_type=mime, headers=headers)
            if version == 'next':
                body = (settings.static_dir / current).read_bytes().replace(
                    b'__APP_VERSION__', (__version__ + '-smoke').encode())
                return Response(body, media_type=mime, headers=headers)
        return await call_next(request)

    uvicorn.run(app, host='127.0.0.1', port=args.port, workers=1, access_log=False)


if __name__ == '__main__':
    main()
