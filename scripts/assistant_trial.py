"""Run the development app locally or on a selected LAN with an isolated MongoDB."""
from __future__ import annotations

import argparse
import fcntl
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import ServerSelectionTimeoutError

from app.api.deps import require_analysis_token, require_owner, require_reader, require_token
from app.config import Settings, _token_hashes
from app.main import create_app
from scripts.check_assistant import assistant_config


def lan_interface(value: str) -> IPv4Interface:
    try:
        lan = IPv4Interface(value)
    except ValueError:
        raise argparse.ArgumentTypeError('请填写本机局域网地址和前缀长度，例如 192.168.42.10/24') from None
    if (not lan.network.subnet_of(IPv4Network('192.168.0.0/16'))
            or lan.ip in (lan.network.network_address, lan.network.broadcast_address)):
        raise argparse.ArgumentTypeError('请指定 192.168 网段内的主机地址和子网前缀')
    return lan


def trial_app(settings: Settings, db: Database, lan: IPv4Interface | None, port: int,
              *, no_token: bool = False) -> FastAPI:
    app = create_app(settings, db)
    if not lan:
        if no_token:
            raise ValueError('免令牌试用需要明确指定局域网')
        return app
    hosts = {f'{host}:{port}' for host in ('127.0.0.1', 'localhost', str(lan.ip))}

    @app.middleware('http')
    async def local_only(request: Request, call_next):
        try:
            peer = IPv4Address(request.client.host) if request.client else None
        except ValueError:
            peer = None
        if peer is None or not (peer.is_loopback or peer in lan.network):
            return JSONResponse({'error': '仅限试用局域网访问'}, status_code=403)
        host = request.headers.get('host')
        origin = request.headers.get('origin')
        if (host not in hosts or (origin is not None and origin != f'http://{host}')
                or (request.url.path.startswith('/api/') and request.headers.get('sec-fetch-site')
                    in ('cross-site', 'same-site'))):
            return JSONResponse({'error': '请从试用页面直接访问'}, status_code=403)
        return await call_next(request)

    if no_token:
        # Only this trial app trusts the local peer. Keep the separate assistant API closed.
        async def local_owner() -> None:
            pass

        for dependency in (require_token, require_owner, require_reader, require_analysis_token):
            app.dependency_overrides[dependency] = local_owner

    return app


def trial_settings(private: Path, temporary: Path) -> tuple[Settings, Path]:
    # Never inherit MONGO_URI, API_TOKENS, owner identity, buckets, calendar or application paths.
    auth = assistant_config(private / 'memory.env', usage=True)
    folder = private / 'assistant-trial'
    folder.mkdir(mode=0o700, exist_ok=True)
    for name in ('token', 'password'):
        path = folder / name
        if not path.exists():
            with path.open('x') as f:
                path.chmod(0o600)
                f.write(secrets.token_hex(32))
    pointer = folder / 'directory'
    if not pointer.exists():
        directory = Path(tempfile.mkdtemp(prefix='memory-trial-', dir=temporary))
        (directory / 'mongo').mkdir()
        with pointer.open('x') as f:
            f.write(directory.name)
    name = pointer.read_text()
    root = temporary / name
    if (not re.fullmatch(r'memory-trial-[a-z0-9_-]+', name) or not (root / 'mongo').is_dir()
            or root.is_symlink() or (root / 'mongo').is_symlink() or root.stat().st_uid != os.getuid()):
        raise SystemExit('试用目录已失效，请检查 .secrets/assistant-trial/directory 与临时存储')
    config = Settings(**auth, api_token_hashes=_token_hashes((folder / 'token').read_text()),
                      hot_root=root / 'files', memory_user_id=name)
    if not config.recommendations_configured or not config.api_token_hashes:
        raise SystemExit('试用凭据或助理配置不完整，请检查私有配置')
    return config, folder / 'password'


@contextmanager
def trial_database(settings: Settings, password_file: Path):
    # Ignore a remote Docker context. Use only a local socket, unused host port and new container.
    sockets = [Path.home() / '.docker/run/docker.sock', Path('/var/run/docker.sock')]
    daemon = next((p for p in sockets if p.is_socket()), None)
    if not daemon:
        raise SystemExit('请先启动本机 Docker')
    docker = ['docker', '--host', 'unix://' + str(daemon)]
    password = password_file.read_text()
    if not re.fullmatch('[0-9a-f]{64}', password):
        raise SystemExit('试用数据库凭据格式错误')
    data = settings.hot_root.parent / 'mongo'
    # A terminated foreground process can leave its isolated container running.
    container = subprocess.check_output(docker + [
        'container', 'ls', '-q', '--filter', f'name=^/{settings.memory_user_id}$'], text=True).strip()
    created = not container
    if container:
        source = subprocess.check_output(docker + [
            'inspect', '--format', '{{.Config.Image}} {{range .Mounts}}{{if eq .Destination "/data/db"}}'
            '{{.Type}} {{.Source}}{{end}}{{end}}', container], text=True).strip()
        if source != f'mongo:8.0 bind {data}':
            raise SystemExit('同名容器不是当前试用数据库')
    else:
        container = subprocess.check_output(docker + [
            'run', '--detach', '--rm', '--name', settings.memory_user_id, '--pull', 'never',
            '--cpus=0.5', '--memory=768m', '--publish', '127.0.0.1::27017',
            '--mount', f'type=bind,src={data},dst=/data/db',
            '--env', 'MONGO_INITDB_ROOT_USERNAME=trial', '--env', 'MONGO_INITDB_ROOT_PASSWORD',
            'mongo:8.0', 'mongod', '--wiredTigerCacheSizeGB', '0.25', '--bind_ip_all'],
            text=True, env=os.environ | {'MONGO_INITDB_ROOT_PASSWORD': password}).strip()
    try:
        addr = subprocess.check_output(docker + ['port', container, '27017/tcp'], text=True).strip()
        if not re.fullmatch(r'127\.0\.0\.1:\d+', addr):
            raise SystemExit('试用数据库端口异常')
        with MongoClient('mongodb://' + addr, username='trial', password=password, authSource='admin',
                         directConnection=True, tz_aware=True, serverSelectionTimeoutMS=600) as client:
            for _ in range(40):
                try:
                    client.admin.command('ping')
                    break
                except ServerSelectionTimeoutError:
                    time.sleep(.4)
            else:
                raise SystemExit('试用数据库启动超时')
            yield client.memory_trial
    finally:
        if created:
            subprocess.run(docker + ['stop', container], check=True, stdout=subprocess.DEVNULL)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18351)
    parser.add_argument('--lan', type=lan_interface, metavar='IP/PREFIX', help='同时允许指定 192.168 子网内的设备试用')
    parser.add_argument('--no-token', action='store_true', help='允许本机和指定局域网免令牌使用试用页面')
    args = parser.parse_args()
    if args.no_token and not args.lan:
        parser.error('--no-token 只能与 --lan 一起使用')
    if not 1024 <= args.port <= 65535 or args.port == 8016:
        raise SystemExit('请使用独立的试用端口')
    settings, password = trial_settings(Path('.secrets'), Path('/tmp').resolve())
    if not (settings.static_dir / 'dist/index.html').is_file():
        raise SystemExit('请先构建前端')
    os.environ['TMPDIR'] = tempfile.tempdir = str(settings.hot_root.parent)
    with ExitStack() as stack:
        lock = stack.enter_context((settings.hot_root.parent / 'trial.lock').open('a'))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('试用实例已经在运行') from None
        hosts = ['127.0.0.1'] + ([str(args.lan.ip)] if args.lan else [])
        listeners = [stack.enter_context(socket.create_server((host, args.port))) for host in hosts]
        db = stack.enter_context(trial_database(settings, password))
        print(f'本机试用 http://127.0.0.1:{args.port}/', flush=True)
        if args.lan:
            print(f'局域网试用 http://{args.lan.ip}:{args.port}/  仅限 {args.lan.network}，请使用可信网络', flush=True)
        print('免令牌试用，允许同网段设备读写试用数据' if args.no_token else '首次登录使用 .secrets/assistant-trial/token',
              flush=True)
        print('数据在临时目录，未接入生产备份。助理会向 AAE 和模型服务发送试用内容。', flush=True)
        config = uvicorn.Config(trial_app(settings, db, args.lan, args.port, no_token=args.no_token), access_log=False,
                                proxy_headers=False, log_level='warning')
        uvicorn.Server(config).run(sockets=listeners)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit('试用启动或运行失败（' + type(exc).__name__ + '）') from None
