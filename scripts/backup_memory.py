#!/usr/bin/env python3
"""Paired offline Memory database + attachment backups. Run on the Docker host."""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT_ARGS=('--host 127.0.0.1 --port 27017 --username "$MEMORY_MONGO_USER" --password "$MEMORY_MONGO_PASSWORD"'
           ' --authenticationDatabase admin')
URI_ARGS='--uri "$MEMORY_MONGO_URI"'
SECRETS=('MEMORY_MONGO_USER','MEMORY_MONGO_PASSWORD','MEMORY_MONGO_URI')

def run(*args, **kwargs):
    return subprocess.run(list(args), check=True, **kwargs)

def inspect(container):
    result=subprocess.run(['docker','inspect',container],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    if result.returncode:raise SystemExit(f'找不到容器 {container}，请用参数指定正确的容器名（docker ps 查看）')
    return json.loads(result.stdout)[0]

def container_env(info):
    return dict(item.split('=',1) for item in info['Config'].get('Env') or [] if '=' in item)

def local_uri(uri):
    """Point the app's MONGO_URI at the Mongo container's own loopback, keeping credentials and auth database."""
    parts=urlsplit(uri)
    if parts.scheme!='mongodb':return None
    userinfo=parts.netloc.rpartition('@')[0]
    query=[(k,v) for k,v in parse_qsl(parts.query) if k.lower() not in ('replicaset','directconnection')]
    path_db=parts.path.strip('/')
    if path_db and not any(k.lower()=='authsource' for k,_ in query):query.append(('authSource',path_db))
    query.append(('directConnection','true'))
    return urlunsplit(('mongodb',(userinfo+'@' if userinfo else '')+'127.0.0.1:27017','/',urlencode(query),''))

def credential_candidates(app_info, mongo_info):
    """Yield (label, env, connection args, extra dump args) in order of preference."""
    if os.environ.get('MEMORY_MONGO_URI'):
        yield 'MEMORY_MONGO_URI',{'MEMORY_MONGO_URI':os.environ['MEMORY_MONGO_URI']},URI_ARGS,''
    if os.environ.get('MEMORY_MONGO_USER') and os.environ.get('MEMORY_MONGO_PASSWORD'):
        yield 'MEMORY_MONGO_USER',{k:os.environ[k] for k in SECRETS[:2]},ROOT_ARGS,'--dumpDbUsersAndRoles'
    env=container_env(mongo_info)
    user=env.get('MONGO_INITDB_ROOT_USERNAME') or env.get('MONGODB_INITDB_ROOT_USERNAME')
    password=env.get('MONGO_INITDB_ROOT_PASSWORD') or env.get('MONGODB_INITDB_ROOT_PASSWORD')
    if user and password:
        yield 'Mongo 容器的 root 账号',{'MEMORY_MONGO_USER':user,'MEMORY_MONGO_PASSWORD':password},ROOT_ARGS,'--dumpDbUsersAndRoles'
    uri=local_uri(container_env(app_info).get('MONGO_URI',''))
    if uri:
        yield '应用的 MONGO_URI',{'MEMORY_MONGO_URI':uri},URI_ARGS,''

def tools_prefix(mongo, tools_image):
    """Prefer mongodump inside the Mongo container; otherwise run it from a tools image sharing its network."""
    passthrough=[a for name in SECRETS for a in ('-e',name)]
    probe=subprocess.run(['docker','exec',mongo,'sh','-c','command -v mongodump'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if probe.returncode==0:
        return ['docker','exec',*passthrough,mongo]
    if subprocess.run(['docker','image','inspect',tools_image],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
        print(f'{mongo} 内没有 mongodump，正在拉取 {tools_image} ...',flush=True)
        run('docker','pull',tools_image)
    return ['docker','run','--rm','--network',f'container:{mongo}',*passthrough,tools_image]

def dump_command(app_info, mongo_info, mongo, tools_image):
    """Pick the first credentials that authenticate, before the app is stopped."""
    prefix=tools_prefix(mongo,tools_image)
    failures=[]
    for label,secrets,conn,extra in credential_candidates(app_info,mongo_info):
        env={**os.environ,**secrets}
        probe=subprocess.run([*prefix,'sh','-c',f'exec mongodump {conn} --db memory --collection __backup_probe__ --archive=/dev/null'],
                             stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,env=env)
        if probe.returncode==0:
            print(f'使用 {label} 导出数据库',flush=True)
            return [*prefix,'sh','-c',f'exec mongodump {conn} --db memory {extra} --archive --gzip'],env
        failures.append(f'- {label}：'+(probe.stderr.decode(errors="replace").strip().splitlines() or ['未知错误'])[-1])
    raise SystemExit('没有可用的 Mongo 凭据，应用未停止：\n'+'\n'.join(failures or ['- 未找到任何凭据'])+
                     '\n可设置 MEMORY_MONGO_URI，或 MEMORY_MONGO_USER 与 MEMORY_MONGO_PASSWORD 后重试')

def backup(destination, app, mongo, volume, tools_image):
    os.umask(0o077)
    app_info=inspect(app)
    running=app_info['State']['Running']
    dump,env=dump_command(app_info,inspect(mongo),mongo,tools_image)
    root=Path(destination);root.mkdir(parents=True,exist_ok=True)
    with (root/'backup.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        working=Path(tempfile.mkdtemp(prefix='.partial-',dir=root))
        try:
            if running:run('docker','stop','-t','30',app,stdout=subprocess.DEVNULL)
            with (working/'memory.archive.gz').open('wb') as f:
                try:
                    run(*dump,stdout=f,stderr=subprocess.PIPE,env=env)
                except subprocess.CalledProcessError as e:
                    raise SystemExit('mongodump 失败：'+(e.stderr or b'').decode(errors='replace').strip()) from None
            # hot/ holds MVP files; uploads/ is the read-only v51 source kept for migration and rollback.
            with (working/'files.tar.gz').open('wb') as f:
                run('docker','run','--rm','--network','none','-v',f'{volume}:/legacy:ro','python:3.13-alpine',
                    'sh','-c','cd /legacy && exec tar czf - $(ls -d uploads hot 2>/dev/null)',stdout=f)
            with tarfile.open(working/'files.tar.gz') as tar: tar.getmembers()
            checks={}
            for name in ('memory.archive.gz','files.tar.gz'):
                h=hashlib.sha256()
                with (working/name).open('rb') as f:
                    for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
                checks[name]={'sha256':h.hexdigest(),'bytes':(working/name).stat().st_size}
            (working/'manifest.json').write_text(json.dumps({'created_at':datetime.now().isoformat(),'complete':True,'files':checks},indent=2))
            final=root/datetime.now().strftime('%Y%m%d-%H%M%S');working.rename(final)
            cutoff=time.time()-7*86400
            for p in root.iterdir():
                if p.is_dir() and len(p.name)==15 and p.name.replace('-','').isdigit() and (p/'manifest.json').is_file() and p.stat().st_mtime<cutoff:
                    shutil.rmtree(p)
            print('Paired Memory backup complete:', final,flush=True)
        finally:
            if running:run('docker','start',app,stdout=subprocess.DEVNULL)
            if working.exists():shutil.rmtree(working)

if __name__=='__main__':
    default_dir=os.environ.get('MEMORY_BACKUP_DIR') or str(Path(__file__).resolve().parent.parent/'backups'/'memory-daily')
    p=argparse.ArgumentParser()
    p.add_argument('--backup-dir',default=default_dir)
    p.add_argument('--app-container',default=os.environ.get('MEMORY_APP_CONTAINER','lan-clipboard-8016'))
    p.add_argument('--mongo-container',default=os.environ.get('MEMORY_MONGO_CONTAINER','mongo80'))
    p.add_argument('--data-volume',default=os.environ.get('MEMORY_DATA_VOLUME','lan-clipboard-8016-data'))
    p.add_argument('--tools-image',default=os.environ.get('MEMORY_MONGO_TOOLS_IMAGE','mongo:8.0'),help='容器内没有 mongodump 时使用的镜像')
    args=p.parse_args()
    backup(args.backup_dir,args.app_container,args.mongo_container,args.data_volume,args.tools_image)
