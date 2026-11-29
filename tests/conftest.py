from __future__ import annotations

import os
import uuid
from dataclasses import replace

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

MB = 1024 * 1024


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(mongo_uri='mongodb://unused/test', hot_root=tmp_path / 'hot', chunk_bytes=64 * 1024)


@pytest.fixture
def db():
    return mongomock.MongoClient(tz_aware=True).get_database('memory_test')


@pytest.fixture
def make_client(settings, db):
    clients = []

    def make(**overrides) -> TestClient:
        client = TestClient(create_app(replace(settings, **overrides), db))
        client.__enter__()
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()


@pytest.fixture
def state(client):
    return client.app.state


def upload(client: TestClient, data: bytes, name: str = 'a.bin', mime: str = 'application/octet-stream') -> dict:
    """Runs the full chunked upload protocol and returns the committed file."""
    created = client.post('/api/uploads', json={'filename': name, 'size': len(data), 'mimeType': mime})
    assert created.status_code == 201, created.text
    info = created.json()
    offset, chunk = 0, info['chunkSize']
    while offset < len(data):
        part = data[offset:offset + chunk]
        response = client.patch(f"/api/uploads/{info['uploadId']}", content=part,
                                headers={'Upload-Offset': str(offset)})
        assert response.status_code == 200, response.text
        offset += len(part)
    done = client.post(f"/api/uploads/{info['uploadId']}/complete")
    assert done.status_code == 200, done.text
    return done.json()['file']


@pytest.fixture
def real_db():
    uri = os.environ.get('TEST_MONGO_URI')
    if not uri:
        pytest.skip('TEST_MONGO_URI not set')
    from pymongo import MongoClient
    mongo = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=3000)
    name = f'memory_test_{uuid.uuid4().hex[:12]}'
    yield mongo[name]
    mongo.drop_database(name)
    mongo.close()
