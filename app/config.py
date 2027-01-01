"""Runtime settings, read once from environment variables."""
from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .oss import OssConfig

MB = 1024 * 1024
RECOMMENDATION_MODEL = 'gpt-6.2-sol'


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _token_hashes(raw: str) -> frozenset[str]:
    tokens = [t.strip() for t in raw.split(',') if t.strip()]
    return frozenset(hashlib.sha256(t.encode()).hexdigest() for t in tokens)


@dataclass(frozen=True)
class ModelProvider:
    id: str
    key: str = field(repr=False)
    base_url: str = field(repr=False)
    model: str
    api: str
    vision: bool


def model_config(env: Mapping[str, str]) -> dict:
    """Only the server defines destinations, credentials and model capabilities."""
    providers = []
    for raw in env.get('LLM_PROVIDERS', '').split(','):
        name = raw.strip().lower()
        if not name:
            continue
        if (not re.fullmatch('[a-z][a-z0-9_]{0,31}', name) or name == 'openai'
                or any(p.id == name for p in providers)):
            raise ValueError('LLM_PROVIDERS 请填写不重复的服务标识，openai 为保留名称')
        prefix = 'LLM_' + name.upper() + '_'
        url = env.get(prefix + 'BASE_URL', '').strip().rstrip('/')
        try:
            parsed = urlsplit(url)
            local = parsed.scheme == 'http' and parsed.hostname in ('localhost', '::1', '127.0.0.1')
            valid = (parsed.hostname and (parsed.scheme == 'https' or local) and parsed.username is None
                     and not parsed.query and not parsed.fragment and parsed.port != 0
                     and not re.search(r'[\s\\?#]', url))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError(prefix + 'BASE_URL 请填写 HTTPS 接口根地址，本机回环可用 HTTP')
        key = env.get(prefix + 'API_KEY', '').strip()
        model = env.get(prefix + 'MODEL', '').strip()
        api = env.get(prefix + 'API', 'chat').strip().lower()
        vision = env.get(prefix + 'VISION', 'true').strip().lower()
        if not key or not model or api not in ('chat', 'chat_json', 'responses') or vision not in ('true', 'false'):
            raise ValueError(prefix + '请检查 API_KEY、MODEL、API（chat、chat_json 或 responses）和 VISION（true 或 false）')
        providers.append(ModelProvider(name, key, url, model, api, vision == 'true'))
    return {
        'openai_api_key': env.get('OPENAI_API_KEY', '').strip(),
        'openai_model': env.get('OPENAI_MODEL', '').strip() or RECOMMENDATION_MODEL,
        'model_providers': tuple(providers),
        'openai_admin_key': (env.get('OPENAI_ADMIN_KEY') or env.get('OPENAI_ADMIN_API_KEY', '')).strip(),
        'openai_usage_project_id': env.get('OPENAI_USAGE_PROJECT_ID', '').strip(),
        'openai_usage_api_key_id': env.get('OPENAI_USAGE_API_KEY_ID', '').strip(),
    }


@dataclass(frozen=True)
class Settings:
    mongo_uri: str = ''
    hot_root: Path = Path('/data/hot/files')
    static_dir: Path = Path(__file__).resolve().parents[1] / 'static'
    max_file_bytes: int = 100 * MB
    max_files_per_entry: int = 20
    max_content_bytes: int = 200 * 1024
    chunk_bytes: int = 1 * MB
    upload_session_ttl_hours: int = 24
    list_limit: int = 100
    timezone: str = 'Asia/Shanghai'
    hot_disk_min_free_bytes: int = 1024 * MB
    backup_max_age_hours: int = 30
    backup_time: str = '03:25'
    backup_check_weekday: int = 6
    api_token_hashes: frozenset[str] = field(default_factory=frozenset)
    assistant_token_hashes: frozenset[str] = field(default_factory=frozenset)
    oss_upload_mode: str = 'legacy'
    oss: OssConfig | None = None
    google_calendar_credentials: str = ''
    google_calendar_id: str = ''
    openai_api_key: str = field(default='', repr=False)
    openai_model: str = RECOMMENDATION_MODEL
    model_providers: tuple[ModelProvider, ...] = field(default=(), repr=False)
    openai_admin_key: str = field(default='', repr=False)
    openai_usage_project_id: str = field(default='', repr=False)
    openai_usage_api_key_id: str = field(default='', repr=False)
    aae_project_id: str = ''
    aae_service_account_token: str = field(default='', repr=False)
    aae_client_id: str = ''
    aae_client_secret: str = field(default='', repr=False)
    aae_workspace_id: str = ''
    memory_user_id: str = 'memory-owner'

    @property
    def providers(self) -> tuple[ModelProvider, ...]:
        if not self.openai_api_key:
            return self.model_providers
        official = ModelProvider('openai', self.openai_api_key, 'https://api.openai.com/v1',
                                 self.openai_model, 'responses', True)
        return (official, *self.model_providers)

    @property
    def recommendations_configured(self) -> bool:
        return bool(self.providers and self.aae_project_id and self.memory_user_id
                    and (self.aae_service_account_token or (self.aae_client_id and self.aae_client_secret)))

    def __post_init__(self) -> None:
        if self.openai_admin_key and not self.api_token_hashes:
            raise ValueError('读取 OpenAI 用量需要配置 API_TOKENS')
        for selector in (self.openai_usage_api_key_id, self.openai_usage_project_id):
            if selector and (selector.startswith('sk-') or not re.fullmatch(r'[A-Za-z0-9_-]+', selector)
                             or selector == self.openai_admin_key or any(selector == p.key for p in self.providers)):
                raise ValueError('OpenAI 统计筛选仅允许填写项目或密钥 ID，不能填写密钥内容')
        for provider in self.providers:
            if provider.key == self.openai_admin_key or provider.key.startswith('sk-admin-'):
                raise ValueError('管理密钥不能用作模型调用凭据')
            if not provider.key.isascii() or not provider.key.isprintable():
                raise ValueError('模型调用凭据格式无效')
        if self.providers and not self.api_token_hashes:
            raise ValueError('实时整理推荐需要配置 API_TOKENS')
        if self.google_calendar_credentials and not self.api_token_hashes:
            raise ValueError('Google 日历同步需要配置 API_TOKENS')
        if self.assistant_token_hashes and not self.api_token_hashes:
            raise ValueError('ASSISTANT_API_TOKENS 需要同时配置 API_TOKENS')
        if self.assistant_token_hashes & self.api_token_hashes:
            raise ValueError('ASSISTANT_API_TOKENS 和 API_TOKENS 必须使用不同的凭据')
        if self.oss_upload_mode not in ('legacy', 'enabled', 'paused'):
            raise ValueError('OSS_UPLOAD_MODE 必须为 legacy、enabled 或 paused')
        if ((self.oss_upload_mode != 'legacy' and self.oss is None)
                or (self.oss is not None and not self.api_token_hashes)):
            raise ValueError('OSS 直传需要附件桶配置和 API_TOKENS')

    @classmethod
    def from_env(cls) -> 'Settings':
        # Preserve the mixed-case field names used in the private launch configuration.
        aae = {name.upper(): value.strip() for name, value in os.environ.items() if name.startswith('AAE_')}
        return cls(
            **model_config(os.environ),
            aae_project_id=aae.get('AAE_PROJECT_ID', ''),
            aae_service_account_token=aae.get('AAE_SERVICE_ACCOUNT_TOKEN', ''),
            aae_client_id=aae.get('AAE_CLIENT_ID', ''),
            aae_client_secret=aae.get('AAE_CLIENT_SECRET', ''),
            aae_workspace_id=aae.get('AAE_WORKSPACE_ID', ''),
            memory_user_id=os.environ.get('MEMORY_USER_ID', 'memory-owner').strip(),
            google_calendar_id=os.environ.get('GOOGLE_CALENDAR_ID', '').strip(),
            google_calendar_credentials=os.environ.get('GOOGLE_CALENDAR_CREDENTIALS', ''),
            mongo_uri=os.environ.get('MONGO_URI', ''),
            hot_root=Path(os.environ.get('HOT_ROOT', '/data/hot/files')),
            max_file_bytes=_int('MAX_FILE_MB', 100) * MB,
            max_files_per_entry=_int('MAX_FILES_PER_ENTRY', 20),
            upload_session_ttl_hours=_int('UPLOAD_SESSION_TTL_HOURS', 24),
            timezone=os.environ.get('TIMEZONE', 'Asia/Shanghai'),
            hot_disk_min_free_bytes=_int('HOT_DISK_MIN_FREE_MB', 1024) * MB,
            backup_max_age_hours=_int('BACKUP_MAX_AGE_HOURS', 30),
            backup_time=os.environ.get('BACKUP_TIME', '03:25'),
            backup_check_weekday=_int('BACKUP_CHECK_WEEKDAY', 6),
            api_token_hashes=_token_hashes(os.environ.get('API_TOKENS', '')),
            assistant_token_hashes=_token_hashes(os.environ.get('ASSISTANT_API_TOKENS', '')),
            oss_upload_mode=os.environ.get('OSS_UPLOAD_MODE', 'legacy'),
            oss=OssConfig.from_env('MEMORY_OSS'),
        )
