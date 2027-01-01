"""Explicit, isolated assistant preflight. Never load the application's DB, paths or credentials."""
from __future__ import annotations

import argparse
import re
from pathlib import Path
from uuid import uuid4

import requests

from app.config import Settings, model_config
from app.services.memory_providers import AtlasMemory, RemoteError
from app.services.recommendation_model import RecommendationModel


def readiness(aae: AtlasMemory, project: dict) -> None:
    print('项目可管理部署', project.get('can_manage_deployments') is True)
    headers = {'Authorization': 'Bearer ' + aae._token()}

    def read(path: str) -> dict | list:
        result = requests.get(aae.project + path, headers=headers, timeout=(6, 20), allow_redirects=False)
        if result.status_code != 200:
            print(path, 'HTTP', result.status_code)
            return {}
        return result.json()

    runtime = read('/memory/runtime')
    for field in ('state', 'blocked_on'):
        value = runtime.get(field)
        if isinstance(value, str) and re.fullmatch('[a-zA-Z_-]{1,40}', value):
            print('AAE Memory', field, value)
    config = read('/memory/config')
    enabled = (config.get('config') or config).get('extraction', {}).get('enabled', [])
    print('记忆提取类型', [k for k in ('semantic', 'episodic', 'procedural', 'taxonomic') if k in enabled])
    print('密钥交付就绪', read('/secrets/runtime').get('ready') is True)
    data = read('/secrets')
    rows = data if isinstance(data, list) else data.get('secrets', [])
    names = {s.get('name') for s in rows}
    for name in ('MONGODB_URI', 'VOYAGE_API_KEY', 'LLM_API_KEY'):
        print(name, '已配置' if name in names else '未列出')


def assistant_config(path: Path, model: bool = True, *, usage: bool = False) -> dict:
    allowed = {'AAE_CLIENT_ID', 'AAE_CLIENT_SECRET', 'AAE_PROJECT_ID', 'AAE_SERVICE_ACCOUNT_TOKEN', 'AAE_WORKSPACE_ID'}
    env = {}
    config = {}
    for line in path.read_text().splitlines():
        key, _, value = line.partition('=')
        key = key.strip().upper()
        value = value.strip().strip('"\'')
        if key in allowed:
            config[key.lower()] = value
        elif model and (key.startswith('LLM_') or key in ('OPENAI_API_KEY', 'OPENAI_MODEL')
                        or (usage and key.startswith('OPENAI_'))):
            env[key] = value
    if model:
        config.update(model_config(env))
    return config


def preflight(path: Path, model: bool, details: bool = False) -> None:
    config = assistant_config(path, model)
    settings = Settings(**config, memory_user_id='preflight-' + uuid4().hex,
                        api_token_hashes=frozenset({'unused'}))
    if not (settings.aae_project_id and (settings.aae_service_account_token or (
            settings.aae_client_id and settings.aae_client_secret))):
        raise SystemExit('缺少项目 ID 或 AAE 服务账号')
    aae = AtlasMemory(settings)
    response = requests.get(aae.project,
                            headers={'Authorization': 'Bearer ' + aae._token()},
                            timeout=(6, 20), allow_redirects=False)
    print('AAE 项目 HTTP', response.status_code)
    if response.status_code != 200:
        raise SystemExit('项目读取失败')
    if details:
        readiness(aae, response.json())
    ok = True
    try:
        aae.recall('虚构测试：蓝桉样本')
        print('AAE 记忆查询成功')
    except RemoteError as exc:
        print(str(exc))
        ok = False
    if model:
        if not (settings.aae_workspace_id or settings.providers):
            raise SystemExit('缺少模型配置')
        packet = {'kind': 'ask', 'question': '蓝桉样本是哪天复核？', 'now': '2027-01-01T08:00:00+08:00',
                  'notes': [{'id': 'sample-1', 'text': '蓝桉样本 1 月 12 日复核。', 'capturedAt': '2026-12-31T09:00:00+08:00'}],
                  'context': [], 'projects': [], 'tasks': [], 'history': [], 'profile': [], 'pending': [],
                  'schedule': [], 'extended': True}
        result = aae.invoke(packet) if settings.aae_workspace_id else RecommendationModel(
            settings).run(packet)
        if '12' not in result.get('answer', '') or result.get('sourceIds') != ['sample-1']:
            raise SystemExit('测试回答或引用不符合预期')
        print('虚构问答和引文校验通过', 'AAE Workspace' if settings.aae_workspace_id else '本地调用模型')
    if not ok:
        raise SystemExit('AAE Memory 尚未通过检查')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, required=True)
    parser.add_argument('--model', action='store_true', help='发送一个虚构的问答请求，可能产生模型费用')
    parser.add_argument('--readiness', action='store_true', help='检查部署权限和前置条件，不输出项目名称和凭据')
    args = parser.parse_args()
    try:
        preflight(args.env_file, args.model, args.readiness)
    except RemoteError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f'检查未通过（{type(exc).__name__}）') from None
