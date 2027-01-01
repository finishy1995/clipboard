from app import __version__


def test_index_and_static(client):
    index = client.get('/')
    assert index.status_code == 200
    assert 'text/html' in index.headers['content-type']
    assert "frame-ancestors 'none'" in index.headers['content-security-policy']
    assert client.get('/manifest.webmanifest').status_code == 200
    assert client.get('/service-worker.js').status_code == 200
    icon = client.get('/icons/icon-192.png')
    assert icon.status_code == 200 and 'immutable' in icon.headers['cache-control']


def test_app_shell_carries_version(client):
    for path in ('/', '/manifest.webmanifest', '/service-worker.js'):
        body = client.get(path).text
        assert __version__ in body, path
        assert '__APP_VERSION__' not in body, path
    assert client.get('/openapi.json').json()['info']['version'] == __version__


def test_recall_and_existing_all_memories_links_load_app_shell(client):
    shell = client.get('/').content
    for page in ('recall', 'memory'):
        response = client.get('/', params={'page': page})
        assert response.status_code == 200 and response.content == shell


def test_openapi_docs(client):
    paths = client.get('/openapi.json').json()['paths']
    assert '/api/ingest' in paths and '/api/uploads/{upload_id}' in paths


def test_unknown_route_is_404(client):
    assert client.get('/api/nope').status_code == 404


def test_validation_error_uses_error_shape(client):
    response = client.get('/api/timeline')
    assert response.status_code == 400
    assert response.json()['error'] == '请求参数无效'
