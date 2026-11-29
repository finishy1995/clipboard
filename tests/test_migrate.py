import hashlib

import pytest

from app.filestore import FileStore
from scripts.migrate_v51 import doc_id, migrate


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def legacy(db, tmp_path):
    uploads = tmp_path / 'uploads'
    uploads.mkdir()
    blobs = {'a.png': b'png-1', 'b.jpg': b'jpg-2', 'one.gif': b'gif-3', 'att': b'pdf-bytes'}
    for name, data in blobs.items():
        (uploads / name).write_bytes(data)
    base = dict(created_at='2026-10-01T08:00:00.000Z', updated_at='2026-10-02T08:00:00.000Z', pinned_at=None)
    db.entries.insert_many([
        dict(base, _id=1, id=1, entry_type='text', content='纯文字'),
        dict(base, _id=2, id=2, entry_type='image', content='多图说明', images=[
            dict(id='x' * 32, position=0, stored_name='a.png', filename='a.png', mime_type='image/png',
                 size_bytes=5, sha256=sha(b'png-1')),
            dict(id='y' * 32, position=4, stored_name='b.jpg', filename='b.jpg', mime_type='image/jpeg',
                 size_bytes=5, sha256=sha(b'jpg-2')),
        ]),
        dict(base, _id=3, id=3, entry_type='image', content='', stored_name='one.gif', filename='one.gif',
             mime_type='image/gif', size_bytes=5, sha256=sha(b'gif-3')),
        dict(base, _id=4, id=4, entry_type='file', content='附件说明', stored_name='att', filename='报告.pdf',
             mime_type='application/pdf', size_bytes=9, sha256=None),
        dict(base, _id=5, id=5, entry_type='todo', content='', items=[
            dict(id=1, content='买菜', stage=1), dict(id=2, content='写周报', stage=5)]),
        dict(base, _id=6, id=6, entry_type='text', content='置顶', pinned_at='2026-11-01T00:00:00.000Z'),
    ])
    return db, uploads, blobs


def run(db, uploads, tmp_path, dry_run=False):
    return migrate(db.entries, db, FileStore(tmp_path / 'hot'), uploads, dry_run=dry_run)


def test_migrates_every_entry_type(legacy, tmp_path):
    db, uploads, blobs = legacy
    report = run(db, uploads, tmp_path)
    assert report['entries'] == report['imported'] == 6
    assert report['files'] == 4 and report['bytes'] == sum(len(b) for b in blobs.values())
    assert report['byType'] == {'text': 2, 'image': 2, 'file': 1, 'todo': 1}
    assert not report['missingFiles'] and not report['sha256Mismatches'] and not report['sizeMismatches']

    docs = {d['legacy']['id']: d for d in db.documents.find()}
    assert docs[1]['content'] == '纯文字' and docs[1]['fileIds'] == []
    assert docs[2]['content'] == '多图说明' and docs[2]['fileNames'] == ['a.png', 'b.jpg']
    assert docs[3]['content'] == '' and docs[3]['fileNames'] == ['one.gif']
    assert docs[4]['content'] == '附件说明' and docs[4]['fileNames'] == ['报告.pdf']
    assert docs[5]['content'] == '- [Stage 1] 买菜\n- [Stage 5] 写周报'
    assert docs[6]['pinnedAt'] is not None and docs[1]['pinnedAt'] is None
    assert docs[1]['source'] == {'kind': 'import', 'channel': 'memory_v51', 'clientRequestId': None}
    assert docs[1]['capturedAt'].isoformat().startswith('2026-10-01T08:00:00')

    store = FileStore(tmp_path / 'hot')
    for f in db.files.find():
        assert f['state'] == 'committed' and f['docId'] == doc_id(f['legacy']['entryId'])
        assert store.final_path(f['_id']).read_bytes() == blobs[f['legacy']['storedName']]
    # The old data is untouched.
    assert db.entries.count_documents({}) == 6
    assert all((uploads / name).read_bytes() == data for name, data in blobs.items())


def test_migrated_entries_are_served_by_the_api(legacy, tmp_path, make_client):
    db, uploads, _ = legacy
    client = make_client(hot_root=tmp_path / 'hot')
    run(db, uploads, tmp_path)
    documents = client.get('/api/documents').json()['documents']
    assert documents[0]['content'] == '置顶' and documents[0]['pinned']
    image_doc = next(d for d in documents if d['content'] == '多图说明')
    response = client.get(f"/api/files/{image_doc['files'][0]['id']}/content")
    assert response.status_code == 200 and response.content == b'png-1'


def test_rerun_is_idempotent(legacy, tmp_path):
    db, uploads, _ = legacy
    run(db, uploads, tmp_path)
    again = run(db, uploads, tmp_path)
    assert again['skippedExisting'] == 6 and again['imported'] == 0
    assert db.documents.count_documents({}) == 6 and db.files.count_documents({}) == 4


def test_resume_after_partial_failure(legacy, tmp_path):
    db, uploads, _ = legacy
    run(db, uploads, tmp_path)
    db.documents.delete_one({'legacy.id': 2})  # crashed after copying files, before inserting the document
    report = run(db, uploads, tmp_path)
    assert report['imported'] == 1 and report['skippedExisting'] == 5
    assert db.files.count_documents({}) == 4


def test_dry_run_writes_nothing(legacy, tmp_path):
    db, uploads, _ = legacy
    report = run(db, uploads, tmp_path, dry_run=True)
    assert report['imported'] == 6 and report['files'] == 4
    assert 'documents' not in db.list_collection_names()
    assert not (tmp_path / 'hot').exists()


def test_reports_missing_and_corrupt_files(legacy, tmp_path):
    db, uploads, _ = legacy
    (uploads / 'b.jpg').unlink()
    (uploads / 'one.gif').write_bytes(b'changed')
    report = run(db, uploads, tmp_path)
    assert report['missingFiles'] == [{'entry': 2, 'storedName': 'b.jpg'}]
    assert [m['entry'] for m in report['sha256Mismatches']] == [3]
    assert [m['entry'] for m in report['sizeMismatches']] == [3]
    # Text and remaining files are still remembered.
    assert db.documents.find_one({'legacy.id': 2})['fileNames'] == ['a.png']
