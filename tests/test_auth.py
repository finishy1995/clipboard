import hashlib

import pytest

from app.config import _token_hashes


@pytest.fixture
def secured(make_client):
    return make_client(api_token_hashes=_token_hashes('secret-one, secret-two'))


def test_open_when_no_tokens_configured(client):
    assert client.get('/api/documents').status_code == 200


def test_api_requires_token(secured):
    response = secured.get('/api/documents')
    assert response.status_code == 401
    assert response.json()['error'] == '需要有效的 API Token'
    assert secured.get('/api/documents', headers={'Authorization': 'Bearer wrong'}).status_code == 401


@pytest.mark.parametrize('token', ['secret-one', 'secret-two'])
def test_bearer_tokens_accepted(secured, token):
    assert secured.get('/api/documents', headers={'Authorization': f'Bearer {token}'}).status_code == 200


def test_cookie_token_accepted_for_web_links(secured):
    secured.cookies.set('memory_token', 'secret-one')
    assert secured.get('/api/documents').status_code == 200


def test_health_and_shell_stay_public(secured):
    assert secured.get('/health').status_code == 200
    assert secured.get('/').status_code == 200
    assert secured.get('/manifest.webmanifest').status_code == 200


def test_tokens_are_stored_hashed():
    assert _token_hashes(' a ,,b') == {hashlib.sha256(b'a').hexdigest(), hashlib.sha256(b'b').hexdigest()}
