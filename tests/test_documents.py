from conftest import upload

from app import __version__


def add(client, content='', file_ids=(), captured_at=None):
    body = {'content': content, 'fileIds': list(file_ids)}
    if captured_at:
        body['capturedAt'] = captured_at
    response = client.post('/api/ingest', json=body)
    assert response.status_code == 201, response.text
    return response.json()['document']


def ids(response):
    return [d['id'] for d in response.json()['documents']]


def test_list_newest_first_and_pinned_on_top(client):
    a = add(client, 'a', captured_at='2026-11-01T00:00:00Z')
    b = add(client, 'b', captured_at='2026-11-02T00:00:00Z')
    c = add(client, 'c', captured_at='2026-11-03T00:00:00Z')
    assert ids(client.get('/api/documents')) == [c['id'], b['id'], a['id']]

    pinned = client.patch(f"/api/documents/{a['id']}/pin", json={'pinned': True})
    assert pinned.status_code == 200 and pinned.json()['document']['pinned'] is True
    assert ids(client.get('/api/documents')) == [a['id'], c['id'], b['id']]

    client.patch(f"/api/documents/{b['id']}/pin", json={'pinned': True})
    assert ids(client.get('/api/documents')) == [b['id'], a['id'], c['id']]

    client.patch(f"/api/documents/{b['id']}/pin", json={'pinned': False})
    assert ids(client.get('/api/documents')) == [a['id'], c['id'], b['id']]


def test_pin_keeps_original_content(client, state):
    doc = add(client, '原文')
    client.patch(f"/api/documents/{doc['id']}/pin", json={'pinned': True})
    stored = state.db.documents.find_one({'_id': doc['id']})
    assert stored['content'] == '原文' and stored['createdAt'] is not None


def test_pin_validation(client):
    doc = add(client, 'x')
    assert client.patch(f"/api/documents/{doc['id']}/pin", json={'pinned': 1}).status_code == 400
    assert client.patch('/api/documents/doc_missing/pin', json={'pinned': True}).status_code == 404


def test_search_all_terms_across_text_and_filenames(client):
    file = upload(client, b'x', name='Quarterly-Report.pdf')
    hit = add(client, '季度 总结', [file['id']])
    add(client, '季度 计划')
    add(client, 'unrelated')
    assert ids(client.get('/api/documents', params={'q': '季度 report'})) == [hit['id']]
    assert len(ids(client.get('/api/documents', params={'q': '季度'}))) == 2
    assert ids(client.get('/api/documents', params={'q': 'a.b*'})) == []


def test_search_query_too_long(client):
    assert client.get('/api/documents', params={'q': 'x' * 201}).status_code == 400


def test_limit(client):
    for i in range(5):
        add(client, str(i))
    assert len(ids(client.get('/api/documents', params={'limit': 2}))) == 2


def test_timeline_uses_local_day(client):
    early = add(client, 'early', captured_at='2026-11-28T16:30:00Z')   # 11-29 00:30 Shanghai
    late = add(client, 'late', captured_at='2026-11-29T15:59:00Z')     # 11-29 23:59 Shanghai
    add(client, 'other', captured_at='2026-11-28T15:59:00Z')           # 11-28 23:59 Shanghai
    assert ids(client.get('/api/timeline', params={'date': '2026-11-29'})) == [late['id'], early['id']]
    assert client.get('/api/timeline', params={'date': '11/29'}).status_code == 400


def test_get_document(client):
    doc = add(client, 'x')
    assert client.get(f"/api/documents/{doc['id']}").json()['document'] == doc
    assert client.get('/api/documents/doc_missing').status_code == 404


def test_file_content_inline_download_and_range(client):
    data = bytes(range(256)) * 10
    image = upload(client, data, name='照片.png', mime='image/png')
    other = upload(client, b'<script>', name='x.html', mime='text/html')
    add(client, '', [image['id'], other['id']])

    inline = client.get(f"/api/files/{image['id']}/content")
    assert inline.status_code == 200 and inline.content == data
    assert inline.headers['content-type'] == 'image/png'
    assert inline.headers['content-disposition'].startswith('inline;')
    assert "filename*=UTF-8''%E7%85%A7%E7%89%87.png" in inline.headers['content-disposition']

    download = client.get(f"/api/files/{image['id']}/content", params={'download': 1})
    assert download.headers['content-disposition'].startswith('attachment;')

    html = client.get(f"/api/files/{other['id']}/content")
    assert html.headers['content-disposition'].startswith('attachment;')
    assert html.headers['x-content-type-options'] == 'nosniff'

    partial = client.get(f"/api/files/{image['id']}/content", headers={'Range': 'bytes=10-19'})
    assert partial.status_code == 206 and partial.content == data[10:20]
    assert partial.headers['content-range'] == f'bytes 10-19/{len(data)}'


def test_unattached_file_is_not_readable(client):
    file = upload(client, b'x')
    assert client.get(f"/api/files/{file['id']}/content").status_code == 404
    assert client.get('/api/files/file_missing/content').status_code == 404


def test_health(client, state):
    assert client.get('/health').json() == {'status': 'ok', 'version': __version__}
    storage = client.get('/api/health/storage').json()
    assert storage['status'] == 'ok' and storage['mongo'] and storage['hotWritable']
    assert storage['hotFreeBytes'] > 0
