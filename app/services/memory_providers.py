"""Server-scoped Atlas Agent Engine Memory and workspace invocation."""
from __future__ import annotations

import json
import threading
from time import monotonic
from urllib.parse import quote, urlencode

import requests
from pymongo.database import Database

from ..config import Settings
from ..core import new_id, utcnow
from .evidence import identity, source_map

AAE = 'https://agentengine.mongodb.com/api/v1'
PROFILE_LABEL = 'memory-profile-'


def profile_label(user: str, item_id: str) -> str:
    return PROFILE_LABEL + identity(user, item_id)[:36]


class RemoteError(Exception):
    """Only locally authored messages may reach status responses or logs."""
    def __init__(self, message: str, *, retry: bool = True, quota: bool = False, refused: bool = False):
        super().__init__(message)
        self.retry, self.quota, self.refused = retry, quota, refused


def remote_json(service: str, url: str, *, timeout: int = 25, **kwargs) -> dict:
    try:
        response = requests.post(url, timeout=(6, timeout), allow_redirects=False, **kwargs)
        code = response.status_code
        if not 200 <= code < 300:
            if service == '模型服务' and code in (400, 402, 403, 429):
                try:
                    error = response.json().get('error', {})
                    reasons = (error.get('code'), error.get('type'))
                except (AttributeError, ValueError):
                    reasons = ()
                if any(reason in ('content_filter', 'content_policy_violation', 'moderation_blocked')
                       for reason in reasons):
                    raise RemoteError('模型未能处理这条记忆', retry=False, refused=True)
                if any(reason in ('insufficient_quota', 'credit_balance_exhausted', 'insufficient_balance',
                                  'balance_insufficient', 'insufficient_credits') for reason in reasons):
                    raise RemoteError('模型额度不足，请核对账户余额和用量限额', retry=False, quota=True)
            raise RemoteError(f'{service} 请求失败（HTTP {code}）',
                              retry=code in (408, 409, 429) or code >= 500)
        result = response.json()
        if isinstance(result, dict):
            return result
    except (requests.RequestException, ValueError):
        raise RemoteError(f'{service} 暂时无法连接或响应无效') from None
    raise RemoteError(f'{service} 响应格式无效')


class AtlasMemory:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.project = f"{AAE}/projects/{quote(settings.aae_project_id, safe='')}"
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

    def _headers(self) -> dict:
        return {'Authorization': 'Bearer ' + self._token(),
                'Accept': 'application/vnd.agent-engine-2026-09-20-preview+json'}

    def _post(self, path: str, *, timeout: int = 25, **body) -> dict:
        if path.startswith('/memory/'):
            body['user_id'] = self.settings.memory_user_id
        return remote_json('AAE', self.project + path, headers=self._headers(), timeout=timeout, json=body)

    def _profile_entry(self, label: str) -> dict | None:
        user = self.settings.memory_user_id
        try:
            response = requests.get(self.project + '/memory/semantic', headers=self._headers(),
                                    params={'user_id': user, 'visibility': 'private', 'label': label},
                                    timeout=(6, 25), allow_redirects=False)
            if response.status_code == 200:
                entries = response.json()['entries']
                if entries == []:
                    return None
                if isinstance(entries, list) and len(entries) == 1:
                    entry = entries[0]
                    if entry['label'] == label and entry['user_id'] == user and entry['visibility'] == 'private':
                        return entry
        except (requests.RequestException, KeyError, TypeError, ValueError):
            pass
        raise RemoteError('未能核对 AAE 画像版本')

    def sync_profile(self, item: dict) -> bool:
        """Queue an upsert, then verify the actual label. A 202 is not completion."""
        user = self.settings.memory_user_id
        label = profile_label(user, item['_id'])
        version = str(item['revision'])
        # AAE can reinforce an unrelated auto-extraction instead of creating our
        # label if the fact is repeated verbatim. Index the current revision by
        # scope and keep the exact editable fact in its private metadata.
        meta = {'profile_id': item['_id'], 'revision': version, 'topic': item['topic'],
                'context': item['context'], 'value': item['value']}
        text = f"个人画像索引 {label}，适用范围为{item['context']}，当前版本为 {version}，内容见该版本的 value 字段。"
        if item['status'] == 'disabled' or item.get('syncCheck'):
            record = self._profile_entry(label)
            remote = record.get('metadata') if record else {}
            if record and (not isinstance(remote, dict) or remote.get('profile_id') != item['_id']):
                raise RemoteError('AAE 画像身份无法核对')
            if item['status'] == 'disabled':
                if not record:
                    # A preceding write can still be queued when the user disables a profile.
                    return item.get('syncCheck', 0) >= 2
                memory_id = record.get('id')
                if not isinstance(memory_id, str) or not memory_id or memory_id in ('.', '..'):
                    raise RemoteError('AAE 画像缺少有效标识')
                params = urlencode({'user_id': user, 'if_user_id': user, 'if_visibility': 'private'})
                self._post('/memory/semantic/' + quote(memory_id, safe='') + '/withdraw?' + params,
                           visibility='private')
                return False
            return bool(record and record.get('content') == text and all(remote.get(k) == v for k, v in meta.items()))
        reply = self._post('/memory/semantic', label=label, text=text, visibility='private', source='agent',
                           metadata=meta, upsert=True, idempotency_key=identity(label, version, 'index'))
        if reply.get('acknowledged') is not True or reply.get('label') != label:
            raise RemoteError('AAE 未确认接收画像')
        return False

    def recall(self, query: str) -> list[dict]:
        data = self._post('/memory/context', query=query, visibility='private', include_memories=True,
                          enabled_sources=['episodic', 'semantic', 'procedural', 'taxonomic'], max_tokens=3000, top_k=6)
        rows = data.get('selected_memories')
        if rows is None and 'formatted_context' in data:
            return []
        if not isinstance(rows, list):
            raise RemoteError('AAE 召回格式无效')
        return rows

    def remember(self, session: str, key: str, text: str, metadata: dict) -> None:
        # A lone user turn is not promoted. Pair with an actual, factual receipt.
        # Never send model proposals, prompt envelopes or imagined preferences as owner text.
        for role, content, suffix in (('user', text, ''), ('assistant', '已收录。', ':receipt')):
            data = self._post('/memory/turns', role=role, session_id=session, content=content,
                              idempotency_key=key + suffix, metadata=metadata)
            if data.get('acknowledged') is not True:
                raise RemoteError('AAE 未确认接收记忆')

    def invoke(self, payload: dict) -> dict:
        workspace = quote(self.settings.aae_workspace_id, safe='')
        # History is explicitly bounded by the owner application. Isolate each execution
        # so a stale checkpoint cannot supply unrelated evidence or replay old actions.
        data = self._post(f'/workspaces/{workspace}/invoke', timeout=180, session_id=new_id('run'),
                          message=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
        if data.get('success') is False or data.get('status', 'completed') != 'completed':
            raise RemoteError('AAE 助理本次未完成，请稍后再试')
        result = data.get('response')
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                result = None
        if not isinstance(result, dict):
            raise RemoteError('AAE 助理返回的结果格式无效')
        return result


def _origins(db: Database, meta: dict) -> list[str] | None:
    """None rejects a lost source. An empty list means a hint without a note citation."""
    if 'version_id' in meta:
        return [meta['version_id']] if isinstance(meta['version_id'], str) else None
    session = meta.get('session_id')
    if isinstance(session, str) and session.startswith('doc_'):
        return [session]
    context = meta.get('contextual_metadata')
    if not isinstance(context, dict):
        return []
    # Semantic and procedural results may omit both the original metadata and session id.
    # Match only complete cited user turns. Never search old document bodies or attach a
    # source by approximate similarity to the model's summary.
    hashes = set()
    for ref in context.get('cited_text') or []:
        turn = ref.get('cited_text') if isinstance(ref, dict) else None
        if isinstance(turn, dict) and turn.get('role') == 'user' and isinstance(turn.get('content'), str):
            hashes.add(identity(turn['content']))
    if not hashes:
        return None
    rows = list(db.document_recommendations.find(
        {'sourceHash': {'$in': list(hashes)}, 'aaeSaved': True}, {'kind': 1, 'sourceHash': 1}))
    if {row['sourceHash'] for row in rows} != hashes:
        return None
    return [row['_id'] for row in rows if row.get('kind', 'note') == 'note']


def recall_context(db: Database, aae: AtlasMemory, query: str, exclude: str = '') -> tuple[list[str], list[str]]:
    """Return untrusted hints and locally verifiable source IDs, never obsolete versions."""
    rows = aae.recall(query[:3000]) if query.strip() else []
    hints, versions = [], []
    user = aae.settings.memory_user_id
    # AAE may still return earlier extractions or a queued predecessor. Join
    # semantic hits by our own label, never by copying their text into a prompt.
    profiles = {profile_label(user, p['_id']): p for p in db.profile_items.find(
        {'origin': {'$exists': True}}, {'status': 1, 'sourceIds': 1, 'priorSourceIds': 1, 'protected': 1, 'validUntil': 1})}
    excluded = {vid for p in profiles.values() if p.get('protected')
                for vid in p.get('sourceIds', []) + p.get('priorSourceIds', [])}
    for row in rows:
        if not isinstance(row, dict) or row.get('user_id', user) != user:
            continue
        meta = row.get('metadata') or {}
        if not isinstance(meta, dict) or meta.get('user_id', user) != user:
            continue
        label = meta.get('label')
        if isinstance(label, str) and label.startswith(PROFILE_LABEL):
            profile = profiles.get(label)
            if profile and profile['status'] == 'confirmed' and (not profile.get('validUntil') or profile['validUntil'] > utcnow()):
                hints.append('相关画像请以 profileItems 中的当前内容为准，id 为 ' + profile['_id'])
            continue
        if exclude and exclude in (meta.get('document_id'), meta.get('session_id')):
            continue
        origins = _origins(db, meta)
        if origins is None:
            continue
        if origins:
            current = db.documents.find({'_id': {'$in': origins}, 'status': 'active', 'rootId': {'$ne': exclude},
                                         'source.kind': 'manual', 'source.channel': 'web'}, {'_id': 1})
            verified = [doc['_id'] for doc in current if doc['_id'] not in excluded]
            if not verified:
                continue
            versions.extend(v for v in verified if v not in versions)
        if profiles:
            # Unmanaged extraction cannot prove it reflects a later correction.
            # Keep its verifiable document hits for source retrieval only.
            continue
        value = row.get('content')
        if isinstance(value, str) and value.strip() and value[:800] not in hints:
            hints.append(value[:800])
        if len(hints) >= 6:
            break
    if profiles and versions:
        # Preserve the useful part of semantic retrieval for note/day processing
        # too. Verify the evidence locally rather than trusting an extracted belief.
        for doc in source_map(db, versions[:6]).values():
            if doc['excerpt']:
                hints.append('已核对的过往记录摘录：' + doc['excerpt'])
    return hints[:6], versions
