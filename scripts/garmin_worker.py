"""Standalone, single-instance Garmin worker."""
from __future__ import annotations

import fcntl
import logging
import os
import time
from pathlib import Path

from app.core import utcnow
from app.db import connect
from app.filestore import FileStore
from app.services.garmin_api import GarminApi
from app.services.garmin_store import GarminStore
from app.services.garmin_sync import GarminSync


def run() -> None:
    api = GarminApi(os.environ['GARMIN_API_KEY'])
    db = connect(os.environ['MONGO_URI'])
    store = GarminStore(db, FileStore(Path(os.environ['HOT_ROOT'])))
    store.files.ensure()
    # Lock the shared directory inode. No lock file for upload cleanup to expire.
    fd = os.open(store.files.root, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store.ensure()
        worker = GarminSync(api, store)
        while True:
            try:
                worker.tick(utcnow())
            except Exception as exc:
                logging.error('Garmin 调度失败，稍后重试（%s）', type(exc).__name__)
            time.sleep(60)
    finally:
        os.close(fd)
        db.client.close()
        api.close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    try:
        run()
    except Exception as exc:
        logging.error('Garmin 采集器启动失败（%s）', type(exc).__name__)
        raise SystemExit(1) from None
