"""Run the development app on loopback, with an isolated MongoDB and temporary files."""
from __future__ import annotations

import argparse
import os
import re
import secrets
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from pymongo import MongoClient
from pymongo.errors import ServerSelectionTimeoutError

from app.config import Settings, _token_hashes
from app.main import create_app
from scripts.check_assistant import assistant_config


def trial_settings(private: Path, temporary: Path) -> tuple[Settings, Path]:
    # Never inherit MONGO_URI, API_TOKENS, owner identity, buckets, calendar or application paths.
    auth = assistant_config(private / 'memory.env')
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
        subprocess.run(docker + ['stop', container], check=True, stdout=subprocess.DEVNULL)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18351)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or args.port == 8016:
        raise SystemExit('请使用独立的试用端口')
    settings, password = trial_settings(Path('.secrets'), Path('/tmp').resolve())
    if not (settings.static_dir / 'dist/index.html').is_file():
        raise SystemExit('请先构建前端')
    os.environ['TMPDIR'] = tempfile.tempdir = str(settings.hot_root.parent)
    with socket.create_server(('127.0.0.1', args.port)) as listener, trial_database(settings, password) as db:
        print(f'本机试用 http://127.0.0.1:{args.port}/  首次登录使用 .secrets/assistant-trial/token', flush=True)
        print('数据在临时目录，未接入生产备份。助理会向 AAE 和模型服务发送试用内容。', flush=True)
        config = uvicorn.Config(create_app(settings, db), access_log=False, log_level='warning')
        uvicorn.Server(config).run(sockets=[listener])


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        raise SystemExit('试用启动或运行失败（' + type(exc).__name__ + '）') from None
