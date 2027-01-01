"""Runtime settings, read once from environment variables."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from .oss import OssConfig

MB = 1024 * 1024
RECOMMENDATION_MODEL = 'gpt-6.2-sol'


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _token_hashes(raw: str) -> frozenset[str]:
    tokens = [t.strip() for t in raw.split(',') if t.strip()]
    return frozenset(hashlib.sha256(t.encode()).hexdigest() for t in tokens)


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
    aae_project_id: str = ''
    aae_service_account_token: str = field(default='', repr=False)
    aae_client_id: str = ''
    aae_client_secret: str = field(default='', repr=False)
    aae_workspace_id: str = ''
    memory_user_id: str = 'memory-owner'

    @property
    def recommendations_configured(self) -> bool:
        return bool(self.openai_api_key and self.aae_project_id and self.memory_user_id
                    and (self.aae_service_account_token or (self.aae_client_id and self.aae_client_secret)))

    def __post_init__(self) -> None:
        if self.openai_api_key and not self.api_token_hashes:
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
            openai_api_key=os.environ.get('OPENAI_API_KEY', '').strip(),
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
