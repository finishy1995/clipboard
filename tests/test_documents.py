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
    image = upload(client, b'x', name='Quarterly-Chart.png', mime='image/png')
    hit = add(client, '季度 总结', [file['id'], image['id']])
    add(client, '季度 计划')
    add(client, 'unrelated')
    assert ids(client.get('/api/documents', params={'q': '季度 report'})) == [hit['id']]
    assert ids(client.get('/api/documents', params={'q': '季度 chart'})) == [hit['id']]
    assert len(ids(client.get('/api/documents', params={'q': '季度'}))) == 2
    assert ids(client.get('/api/documents', params={'q': 'a.b*'})) == []


def test_search_query_too_long(client):
    assert client.get('/api/documents', params={'q': 'x' * 201}).status_code == 400


def test_limit(client):
    for i in range(5):
        add(client, str(i))
    assert len(ids(client.get('/api/documents', params={'limit': 2}))) == 2


def test_pinned_section_only_pinned_newest_pin_first(client):
    a = add(client, 'a', captured_at='2026-11-01T00:00:00Z')
    b = add(client, 'b', captured_at='2026-11-02T00:00:00Z')
    add(client, 'c', captured_at='2026-11-03T00:00:00Z')
    client.patch(f"/api/documents/{b['id']}/pin", json={'pinned': True})
    client.patch(f"/api/documents/{a['id']}/pin", json={'pinned': True})
    assert ids(client.get('/api/documents', params={'section': 'pinned'})) == [a['id'], b['id']]
    assert ids(client.get('/api/documents', params={'section': 'pinned', 'q': 'b'})) == [b['id']]


def test_latest_section_excludes_pinned(client):
    a = add(client, 'a', captured_at='2026-11-01T00:00:00Z')
    b = add(client, 'b', captured_at='2026-11-02T00:00:00Z')
    client.patch(f"/api/documents/{b['id']}/pin", json={'pinned': True})
    data = client.get('/api/documents', params={'section': 'latest'}).json()
    assert [d['id'] for d in data['documents']] == [a['id']] and data['nextCursor'] is None


def test_latest_section_keyset_pages_without_gaps(client):
    docs = [add(client, f'n{i}', captured_at=f'2026-11-{1 + i // 3:02d}T00:00:00Z') for i in range(45)]
    client.patch(f"/api/documents/{docs[10]['id']}/pin", json={'pinned': True})
    expected = sorted((d for i, d in enumerate(docs) if i != 10),
                      key=lambda d: (d['capturedAt'], d['id']), reverse=True)

    pages, cursor = [], None
    while True:
        params = {'section': 'latest'} | ({'before': cursor} if cursor else {})
        data = client.get('/api/documents', params=params).json()
        pages.append([d['id'] for d in data['documents']])
        cursor = data['nextCursor']
        if cursor is None:
            break
    assert [len(p) for p in pages] == [20, 20, 4]
    assert [i for p in pages for i in p] == [d['id'] for d in expected]


def test_latest_section_search_and_limit(client):
    for i in range(5):
        add(client, f'hit {i}', captured_at=f'2026-11-0{i + 1}T00:00:00Z')
        add(client, f'miss {i}', captured_at=f'2026-11-0{i + 1}T00:00:00Z')
    first = client.get('/api/documents', params={'section': 'latest', 'q': 'hit', 'limit': 3}).json()
    assert [d['content'] for d in first['documents']] == ['hit 4', 'hit 3', 'hit 2']
    rest = client.get('/api/documents', params={'section': 'latest', 'q': 'hit', 'limit': 3,
                                                'before': first['nextCursor']}).json()
    assert [d['content'] for d in rest['documents']] == ['hit 1', 'hit 0'] and rest['nextCursor'] is None


def test_latest_section_invalid_params(client):
    for before in ('nope', '2026-11-01|', 'x|doc_1', '2026-11-01T00:00:00|doc_1'):
        response = client.get('/api/documents', params={'section': 'latest', 'before': before})
        assert response.status_code == 400, before
    assert client.get('/api/documents', params={'section': 'other'}).status_code == 400
    assert client.get('/api/documents', params={'section': 'latest', 'limit': -1}).status_code == 400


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


def test_bulk_reads_project_internal_fields_and_preserve_card_details(client, state, monkeypatch):
    file = upload(client, b'example', name='附件.txt', mime='text/plain')
    doc = add(client, '原文', [file['id']])
    path = f"/api/documents/{doc['id']}"
    edit = client.post(f'{path}/versions', json={'baseVersionId': doc['versionId'], 'content': '修改后'})
    assert edit.status_code == 201
    current = client.patch(f'{path}/pin', json={'pinned': True}).json()['document']
    assert current['files'] == [file]
    target = {'precision': 'hour', 'value': '2026-12-21T09'}
    state.analysis.put_target_time(doc['id'], {'versionId': current['versionId'], 'targetTime': target})

    public = state.documents.public

    def check_rows(rows):
        for row in rows:
            assert 'derived' not in row and 'fileNames' not in row
            assert 'clientRequestId' not in row['source']
        return public(rows)

    monkeypatch.setattr(state.documents, 'public', check_rows)
    for url in ('/api/documents?section=pinned&order=revised', '/api/documents?q=附件'):
        assert client.get(url).json()['documents'] == [current]
    for url in ('/api/target-timeline', '/api/target-timeline/week'):
        rows = client.get(url, params={'date': '2026-12-21'}).json()['documents']
        assert rows == [current | {'targetTime': target}]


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


def test_revised_pinned_page_skips_analysis_and_target_reads(client, state, monkeypatch):
    doc = add(client, 'pin')
    client.patch(f"/api/documents/{doc['id']}/pin", json={'pinned': True})

    def unexpected(*args, **kwargs):
        raise AssertionError('置顶首屏不应查询整理状态或目标时间')

    monkeypatch.setattr(state.documents.analysis, 'find', unexpected)
    monkeypatch.setattr(state.documents.target_times, 'find', unexpected)
    response = client.get('/api/documents?section=pinned&order=revised')
    assert ids(response) == [doc['id']]
    assert 'analyzed' not in response.json()['documents'][0]


def test_card_view_keeps_pagination_and_skips_unused_status_queries(client, state, monkeypatch):
    pinned = add(client, '置顶', captured_at='2026-12-02T00:00:00Z')
    other = add(client, '普通', captured_at='2026-12-01T00:00:00Z')
    client.patch(f"/api/documents/{pinned['id']}/pin", json={'pinned': True})
    state.analysis.put(pinned['id'], {'versionId': pinned['versionId'], 'tags': ['整理标签']})
    params = {'section': 'all', 'limit': 1}
    full = client.get('/api/documents', params=params).json()
    assert full['documents'][0]['analyzed'] is True
    assert full['documents'][0]['targetTimeAnalyzed'] is False
    assert client.get('/api/documents?view=unknown').status_code == 400

    def unexpected(*args, **kwargs):
        raise AssertionError('普通卡片无需整理状态和目标时间')

    with monkeypatch.context() as patch:
        patch.setattr(state.documents.analysis, 'find', unexpected)
        patch.setattr(state.documents.target_times, 'find', unexpected)
        params['view'] = 'card'
        first = client.get('/api/documents', params=params).json()
        assert first['nextCursor'] == full['nextCursor']
        assert first['documents'][0]['pinned'] is True
        assert set(full['documents'][0]) - set(first['documents'][0]) == {
            'analyzed', 'targetTimeAnalyzed', 'targetTime'}
        second = client.get('/api/documents', params=params | {'before': first['nextCursor']}).json()
        assert second == {'documents': [other], 'nextCursor': None}
    hit = client.get('/api/documents', params=params | {'q': '整理标签'}).json()['documents'][0]
    assert hit == first['documents'][0] | {'searchMatches': ['整理标签']}


def test_search_beyond_recent_window_checks_all_terms_and_falls_back_for_broad_tags(client, state, monkeypatch):
    monkeypatch.setattr('app.services.documents.SEARCH_WINDOW', 2)
    monkeypatch.setattr('app.services.documents.MAX_ANALYSIS_IDS', 2)
    old = add(client, '会议', captured_at='2026-12-01T00:00:00Z')
    middle = add(client, '会议', captured_at='2026-12-02T00:00:00Z')
    recent = add(client, '会议 文档[A].pdf', captured_at='2026-12-03T00:00:00Z')
    wrong = add(client, '无关 文档[A].pdf', captured_at='2026-12-04T00:00:00Z')
    add(client, '无关', captured_at='2026-12-05T00:00:00Z')
    for doc in (recent, wrong, old, middle):
        aliases = ['文档[A].PDF'] if doc in (old, middle) else []
        state.analysis.put(doc['id'], {'versionId': doc['versionId'], 'tags': ['共享的关键字'], 'aliases': aliases})
    params = {'section': 'all', 'q': '会议 文档[A].pdf 会议', 'limit': 1}
    for index, doc in enumerate((recent, middle, old)):
        page = client.get('/api/documents', params=params).json()
        assert [item['id'] for item in page['documents']] == [doc['id']]
        assert page['documents'][0]['analyzed'] is True
        assert bool(page['nextCursor']) == (index < 2)
        params['before'] = page['nextCursor']
    broad = {'section': 'all', 'q': '会议 共享的关键字'}
    assert ids(client.get('/api/documents', params=broad)) == [recent['id'], middle['id'], old['id']]
    state.analysis.put(old['id'], {'versionId': old['versionId'], 'tags': ['已调整']})
    assert ids(client.get('/api/documents', params=broad)) == [recent['id'], middle['id']]


def test_revised_pinned_section_paginates_in_revision_order(client):
    older = add(client, 'first', captured_at='2026-11-01T00:00:00Z')
    newer = add(client, 'second', captured_at='2026-11-02T00:00:00Z')
    add(client, 'unpinned', captured_at='2026-11-03T00:00:00Z')
    for doc in (newer, older):
        assert client.patch(f"/api/documents/{doc['id']}/pin", json={'pinned': True}).status_code == 200
    params = {'section': 'pinned', 'order': 'revised', 'limit': 1}
    first = client.get('/api/documents', params=params).json()
    assert [doc['id'] for doc in first['documents']] == [newer['id']]
    second = client.get('/api/documents', params=params | {'before': first['nextCursor']}).json()
    assert [doc['id'] for doc in second['documents']] == [older['id']]
    assert second['nextCursor'] is None


def test_all_first_page_can_include_older_pinned_search_results(client):
    older = add(client, 'match first', captured_at='2026-11-01T00:00:00Z')
    newer = add(client, 'match second', captured_at='2026-11-02T00:00:00Z')
    latest = add(client, 'match unpinned', captured_at='2026-11-03T00:00:00Z')
    excluded = add(client, 'unrelated', captured_at='2026-11-04T00:00:00Z')
    for doc in (older, newer, excluded):
        assert client.patch(f"/api/documents/{doc['id']}/pin", json={'pinned': True}).status_code == 200

    params = {'section': 'all', 'q': 'match', 'limit': 1, 'pinned_page': True}
    first = client.get('/api/documents', params=params).json()
    assert [doc['id'] for doc in first['documents']] == [latest['id']]
    assert [doc['id'] for doc in first['pinnedPage']['documents']] == [newer['id']]

    next_pinned = client.get('/api/documents', params={
        'section': 'pinned', 'order': 'revised', 'q': 'match',
        'before': first['pinnedPage']['nextCursor'],
    }).json()
    assert [doc['id'] for doc in next_pinned['documents']] == [older['id']]
    assert next_pinned['nextCursor'] is None
    assert 'pinnedPage' not in client.get('/api/documents', params=params | {'before': first['nextCursor']}).json()
