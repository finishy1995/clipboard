import hashlib
import io

import pytest

from app.core import new_id
from app.filestore import FileStore, FileTooLarge


@pytest.fixture
def store(tmp_path):
    s = FileStore(tmp_path / 'hot')
    s.ensure()
    return s


def test_final_path_is_sharded_by_id_tail(store):
    file_id = new_id('file')
    path = store.final_path(file_id)
    assert path.relative_to(store.root).parts == (file_id[-4:-2], file_id[-2:], file_id)


def test_ids_are_unique_and_time_ordered():
    ids = [new_id('doc') for _ in range(200)]
    assert len(set(ids)) == 200
    assert all(i.startswith('doc_') and len(i) == 30 for i in ids)


def test_write_stream_commits_with_sha256(store):
    data = b'x' * 3_000_000
    size, digest = store.write_stream('file_abcd', io.BytesIO(data), limit=len(data))
    assert (size, digest) == (len(data), hashlib.sha256(data).hexdigest())
    assert store.tmp_path('file_abcd').is_file()
    final = store.commit('file_abcd')
    assert not store.tmp_path('file_abcd').exists()
    assert final.read_bytes() == data
    assert store.sha256(final) == digest


def test_write_stream_over_limit_leaves_nothing(store):
    with pytest.raises(FileTooLarge):
        store.write_stream('file_big1', io.BytesIO(b'y' * 11), limit=10)
    assert not store.tmp_path('file_big1').exists()


def test_append_rewrites_from_offset_on_retry(store):
    store.create_tmp('file_part')
    assert store.append('file_part', 0, b'hello') == 5
    assert store.append('file_part', 5, b'XXXX') == 9
    # The second chunk's response was lost; the client retries it at the same offset.
    assert store.append('file_part', 5, b'world') == 10
    assert store.tmp_path('file_part').read_bytes() == b'helloworld'


def test_discard_and_health(store):
    store.write_stream('file_gone', io.BytesIO(b'1'), limit=10)
    store.commit('file_gone')
    store.discard('file_gone')
    assert not store.final_path('file_gone').exists()
    assert store.writable() and store.free_bytes() > 0
