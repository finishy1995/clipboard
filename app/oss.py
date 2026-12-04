"""Alibaba Cloud OSS metadata and signed URLs for a single private bucket."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

from .core import ApiError

SIGNATURE_TTL = timedelta(minutes=5)


@dataclass(frozen=True)
class OssConfig:
    bucket: str
    region: str
    endpoint: str
    access_key_id: str = field(repr=False)
    access_key_secret: str = field(repr=False)
    security_token: str = field(default='', repr=False)
    cname: bool = False

    def __post_init__(self) -> None:
        endpoint = urlsplit(self.endpoint)
        if (not endpoint.hostname or self.endpoint != f'https://{endpoint.hostname}'
                or not all(ch.isascii() and (ch.isalnum() or ch in '.-') for ch in endpoint.hostname)
                or not all(ch.isascii() and (ch.isalnum() or ch == '-') for ch in self.bucket)
                or not all((self.bucket, self.region, self.access_key_id, self.access_key_secret))):
            raise ValueError('OSS 配置不完整，端点必须是 HTTPS 域名')

    @property
    def origin(self) -> str:
        return self.endpoint if self.cname else f'https://{self.bucket}.{urlsplit(self.endpoint).hostname}'

    @classmethod
    def from_env(cls, prefix: str) -> OssConfig | None:
        bucket = os.environ.get(f'{prefix}_BUCKET', '')
        if not bucket:
            return None
        return cls(bucket, os.environ.get(f'{prefix}_REGION', ''),
                   os.environ.get(f'{prefix}_ENDPOINT', '').rstrip('/'),
                   os.environ.get(f'{prefix}_ACCESS_KEY_ID', ''),
                   os.environ.get(f'{prefix}_ACCESS_KEY_SECRET', ''),
                   os.environ.get(f'{prefix}_SECURITY_TOKEN', ''),
                   os.environ.get(f'{prefix}_CNAME', 'false').lower() in ('true', '1'))


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    etag: str


class OssStore:
    def __init__(self, config: OssConfig):
        import alibabacloud_oss_v2 as oss

        self.oss, self.config = oss, config
        self.credentials = oss.credentials.StaticCredentialsProvider(
            config.access_key_id, config.access_key_secret, config.security_token or None)
        self.client = oss.Client(oss.config.Config(
            region=config.region, endpoint=config.endpoint, use_cname=config.cname,
            credentials_provider=self.credentials, signature_version='v4',
            connect_timeout=3, readwrite_timeout=5, retry_max_attempts=1))

    def sign_upload(self, key: str, size: int, expires: timedelta) -> dict:
        origin = self.config.origin
        headers = {'Content-Type': 'application/octet-stream', 'Content-Length': str(size),
                   'x-oss-forbid-overwrite': 'true'}
        request = self.oss.HttpRequest('PUT', f'{origin}/{quote(key)}',
                                       headers | {'Host': urlsplit(origin).netloc})
        # SDK Client.presign does not forward additional_headers to its signing context.
        context = self.oss.SigningContext(
            product='oss', region=self.config.region, bucket=self.config.bucket, key=key, request=request,
            credentials=self.credentials.get_credentials(), signing_time=datetime.now(timezone.utc),
            additional_headers={'content-length', 'host'})
        context.auth_method_query = True
        context.expiration_time = context.signing_time + expires
        try:
            self.oss.signer.SignerV4().sign(context)
        except self.oss.exceptions.BaseError:
            raise ApiError(503, 'OSS 上传授权暂时不可用') from None
        return {'url': request.url, 'method': request.method, 'headers': headers}

    def head(self, key: str) -> ObjectInfo | None:
        try:
            result = self.client.head_object(self.oss.HeadObjectRequest(bucket=self.config.bucket, key=key))
        except self.oss.exceptions.OperationError as exc:
            error = exc.unwrap()
            if isinstance(error, self.oss.exceptions.ServiceError) and error.status_code == 404:
                return None
            raise ApiError(503, 'OSS 文件存储暂时不可用') from None
        if result.content_length is None or not result.etag:
            raise ApiError(503, 'OSS 未返回完整的文件元数据')
        return ObjectInfo(result.content_length, result.etag.strip('"'))

    def sign_download(self, key: str, name: str) -> str:
        # OSS rejects response-content-type on GET with 0017-00000902.
        request = self.oss.GetObjectRequest(
            bucket=self.config.bucket, key=key,
            response_content_disposition=f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            response_cache_control='private, no-store')
        try:
            return self.client.presign(request, expires=SIGNATURE_TTL).url
        except self.oss.exceptions.BaseError:
            raise ApiError(503, 'OSS 下载授权暂时不可用') from None
