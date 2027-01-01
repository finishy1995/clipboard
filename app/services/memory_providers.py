"""Server-scoped Atlas Agent Engine Memory and local Mem0 OSS."""
from __future__ import annotations

import os
import threading
from time import monotonic
from urllib.parse import quote

import requests
from pymongo.database import Database

from ..config import RECOMMENDATION_MODEL, Settings

AAE = 'https://agentengine.mongodb.com/api/v1'
CHUNK_CHARS = 1800


class RemoteError(Exception):
    """Only locally authored messages may reach status responses or logs."""
    def __init__(self, message: str, *, retry: bool = True):
        super().__init__(message)
        self.retry = retry


def remote_json(service: str, url: str, *, timeout: int = 25, **kwargs) -> dict:
    try:
        response = requests.post(url, timeout=(6, timeout), allow_redirects=False, **kwargs)
        code = response.status_code
        if not 200 <= code < 300:
            raise RemoteError(f'{service} 请求失败（HTTP {code}）',
                              retry=code in (408, 409, 429) or code >= 500)
        result = response.json()
        if isinstance(result, dict):
            return result
    except requests.RequestException:
        raise RemoteError(f'{service} 暂时无法连接或响应无效') from None
    raise RemoteError(f'{service} 响应格式无效')


class AtlasMemory:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.url = f"{AAE}/projects/{quote(settings.aae_project_id, safe='')}/memory"
        self.lock = threading.Lock()
        self.token = ''
        self.expires = 0.0

    def _token(self) -> str:
        if self.settings.aae_service_account_token:
            return self.settings.aae_service_account_token
        with self.lock:
            if monotonic() >= self.expires:
                result = remote_json('AAE 授权', AAE + '/oauth/token',
                                     auth=(self.settings.aae_client_id, self.settings.aae_client_secret),
                                     data={'grant_type': 'client_credentials'})
                token = result.get('access_token')
                if not isinstance(token, str) or not token:
                    raise RemoteError('AAE 未返回访问令牌')
                self.token = token
                self.expires = monotonic() + max(0, int(result.get('expires_in', 300)) - 60)
            return self.token

    def _post(self, operation: str, **body) -> dict:
        headers = {'Authorization': 'Bearer ' + self._token(),
                   'Accept': 'application/vnd.agent-engine-2026-09-20-preview+json'}
        return remote_json('AAE Memory', self.url + '/' + operation, headers=headers,
                           json={'user_id': self.settings.memory_user_id, **body})

    def recall(self, query: str) -> list[dict]:
        data = self._post('context', query=query, visibility='private', include_memories=True,
                          enabled_sources=['episodic', 'semantic'], max_tokens=3000, top_k=6)
        rows = data.get('selected_memories')
        if not isinstance(rows, list):
            raise RemoteError('AAE 召回格式无效')
        return rows

    def add(self, doc: dict, content: str) -> None:
        data = self._post('turns', role='user', session_id=doc['rootId'], content=content,
                          idempotency_key=doc['_id'], metadata=metadata(doc))
        if data.get('acknowledged') is not True:
            raise RemoteError('AAE 未确认接收记忆')


class Mem0:
    """One lazy, serialized Mem0 OSS instance holds the embedded Qdrant directory lock."""
    def __init__(self, settings: Settings):
        self.user = settings.memory_user_id
        self.directory = settings.mem0_dir or settings.hot_root.parent / 'mem0'
        self.key = settings.openai_api_key
        self.lock = threading.Lock()
        self.memory = None

    def _open(self):
        if self.memory is None:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The SDK reads both variables on import and otherwise writes to ~/.mem0.
            os.environ['MEM0_TELEMETRY'] = 'false'
            os.environ['MEM0_DIR'] = str(self.directory)
            from mem0 import Memory

            config = {'api_key': self.key, 'openai_base_url': 'https://api.openai.com/v1'}
            self.memory = Memory.from_config({
                'vector_store': {'provider': 'qdrant', 'config': {
                    'path': str(self.directory / 'vectors'), 'collection_name': 'manual_records',
                    'embedding_model_dims': 1536, 'on_disk': True}},
                'history_db_path': str(self.directory / 'history.sqlite'),
                'embedder': {'provider': 'openai', 'config': config | {'model': 'text-embedding-3-small'}},
                # add(infer=False) stores the submitted text. The SDK requires an LLM configuration.
                'llm': {'provider': 'openai', 'config': config | {
                    'model': RECOMMENDATION_MODEL, 'reasoning_effort': 'high'}},
            })
            embedder = self.memory.embedding_model
            embedder.client = embedder.client.with_options(timeout=25, max_retries=0)
        return self.memory

    def close(self) -> None:
        with self.lock:
            if self.memory is not None:
                self.memory.close()
                self.memory.vector_store.client.close()
                self.memory.embedding_model.client.close()
                self.memory.llm.client.close()
                self.memory = None

    def recall(self, query: str) -> list[dict]:
        with self.lock:
            return self._open().search(query[:CHUNK_CHARS], filters={'user_id': self.user}, top_k=8)['results']

    def add(self, doc: dict, content: str) -> None:
        parts = [content[i:i + CHUNK_CHARS] for i in range(0, len(content), CHUNK_CHARS)]
        with self.lock:
            memory = self._open()
            # A crash can occur after a local insert but before the MongoDB checkpoint.
            saved = memory.get_all(filters={'user_id': self.user, 'version_id': doc['_id']},
                                   top_k=len(parts))['results']
            done = {item['metadata']['part'] for item in saved}
            for index, part in enumerate(parts):
                if index in done or not part.strip():
                    continue
                result = memory.add([{'role': 'user', 'content': part}], user_id=self.user, infer=False,
                                    metadata=metadata(doc) | {'part': index})
                if not result.get('results'):
                    raise RemoteError('本地 Mem0 未确认写入')


def metadata(doc: dict) -> dict:
    return {'document_id': doc['rootId'], 'version_id': doc['_id'], 'version': doc['version']}


def recall_context(db: Database, aae: AtlasMemory, mem0: Mem0, doc: dict, query: str) -> list[str]:
    """Limit each source, exclude this record, and never elevate recalled text to instructions."""
    context = []
    seen = {' '.join(query.split()).casefold()}
    sources = ((aae.recall(query[:3000]), 'content'), (mem0.recall(query), 'memory'))
    # Mem0 stores immutable versions. Keep only active ones, including when a user has rolled back.
    ids = set()
    for rows, _ in sources:
        for row in rows:
            meta = row.get('metadata') if isinstance(row, dict) else None
            if isinstance(meta, dict) and isinstance(meta.get('version_id'), str):
                ids.add(meta['version_id'])
    active = {r['_id']: r['rootId'] for r in db.documents.find(
        {'_id': {'$in': list(ids)}, 'status': 'active', 'source.kind': 'manual', 'source.channel': 'web'},
        {'rootId': 1})} if ids else {}
    for rows, key in sources:
        count = 0
        for row in rows:
            if not isinstance(row, dict) or row.get('user_id', mem0.user) != mem0.user:
                continue
            meta = row.get('metadata') or {}
            if not isinstance(meta, dict) or meta.get('user_id', mem0.user) != mem0.user:
                continue
            if doc['rootId'] in (meta.get('document_id'), meta.get('session_id')):
                continue
            version = meta.get('version_id')
            if version is not None and (not isinstance(version, str) or version not in active
                                        or active[version] == doc['rootId']):
                continue
            value = row.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            normalized = ' '.join(value.split()).casefold()
            if normalized in seen:
                continue
            context.append(value.strip()[:800])
            seen.add(normalized)
            count += 1
            if count == 3:
                break
    return context
