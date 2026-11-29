"""Hot-tier file storage. Bytes live on local disk; MongoDB only stores metadata."""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import BinaryIO

from .core import ApiError

COPY_CHUNK = 1024 * 1024


class FileTooLarge(ApiError):
    def __init__(self, limit: int):
        super().__init__(413, f'单个文件不能超过 {limit // (1024 * 1024)} MB')


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class FileStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.tmp = self.root / '.tmp'

    def ensure(self) -> None:
        self.tmp.mkdir(parents=True, exist_ok=True)

    def final_path(self, file_id: str) -> Path:
        # The id tail is random, so shards spread evenly.
        return self.root / file_id[-4:-2] / file_id[-2:] / file_id

    def tmp_path(self, file_id: str) -> Path:
        return self.tmp / f'{file_id}.part'

    def create_tmp(self, file_id: str) -> None:
        self.tmp_path(file_id).touch(exist_ok=False)

    def append(self, file_id: str, offset: int, data: bytes) -> int:
        path = self.tmp_path(file_id)
        with path.open('r+b') as f:
            # A retried chunk after a lost response rewrites from the same offset.
            f.truncate(offset)
            f.seek(offset)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        return offset + len(data)

    def tmp_size(self, file_id: str) -> int | None:
        path = self.tmp_path(file_id)
        return path.stat().st_size if path.is_file() else None

    def write_stream(self, file_id: str, stream: BinaryIO, limit: int) -> tuple[int, str]:
        digest, size = hashlib.sha256(), 0
        path = self.tmp_path(file_id)
        try:
            with path.open('xb') as f:
                while chunk := stream.read(COPY_CHUNK):
                    size += len(chunk)
                    if size > limit:
                        raise FileTooLarge(limit)
                    digest.update(chunk)
                    f.write(chunk)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return size, digest.hexdigest()

    @staticmethod
    def sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open('rb') as f:
            while chunk := f.read(COPY_CHUNK):
                digest.update(chunk)
        return digest.hexdigest()

    def commit(self, file_id: str) -> Path:
        final = self.final_path(file_id)
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(self.tmp_path(file_id), final)
        _fsync_dir(final.parent)
        return final

    def discard(self, file_id: str) -> None:
        self.tmp_path(file_id).unlink(missing_ok=True)
        self.final_path(file_id).unlink(missing_ok=True)

    def import_copy(self, file_id: str, source: Path) -> tuple[int, str]:
        with source.open('rb') as f:
            size, digest = self.write_stream(file_id, f, limit=1 << 62)
        self.commit(file_id)
        return size, digest

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.root).free

    def writable(self) -> bool:
        return self.tmp.is_dir() and os.access(self.tmp, os.W_OK)
