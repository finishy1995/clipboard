from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.config import _token_hashes
from app.services import calendar_worker, google_calendar
from app.services.calendar_worker import two_months_before

NOW = datetime(2026, 1, 1, 18, 20, tzinfo=timezone.utc)
EVENT = {'id': 'a', 'summary': '会议', 'start': {'dateTime': '2026-01-03T01:35:00Z'},
         'end': {'dateTime': '2026-01-03T02:30:00Z'}}
URL = '/api/calendar-worker'


class Calendar(google_calendar.GoogleCalendar):
    def __init__(self):
        self.items = [EVENT]
        self.instances = []
        self.calls = []

    def pages(self, path, **params):
        yield {'items': [{'id': 'skip', 'summary': '工作', 'summaryOverride': '不导入'}]}
        yield {'items': [{'id': 'chosen', 'summary': '生活'}]}

    def events(self, cid, **params):
        assert cid == 'chosen'
        self.calls.append(params)
        if params.get('singleEvents'):
            yield {'items': self.instances}
        else:
            yield {'items': self.items}
            yield {'nextSyncToken': 'next'}


@pytest.fixture
def calendar(state, monkeypatch):
    remote = Calendar()
    monkeypatch.setattr(calendar_worker, 'GoogleCalendar', lambda _: remote)
    worker = state.calendar
    worker.configure({'excludePatterns': ['^不']})
    worker.wake.clear()
    return worker, remote


def test_owner_controls(make_client, client):
    assert client.get(URL).status_code == 403
    owner = make_client(api_token_hashes=_token_hashes('owner'), assistant_token_hashes=_token_hashes('helper'))
    assert owner.get(URL).status_code == 401
    assert owner.patch(URL, headers={'Authorization': 'Bearer helper'}, json={'paused': True}).status_code == 403
    owner.headers['Authorization'] = 'Bearer owner'
    for payload in [{'paused': 1}, {'excludePatterns': ['[']}, {'unknown': True}]:
        assert owner.patch(URL, json=payload).status_code == 400
    assert owner.patch(URL, json={'paused': True, 'excludePatterns': ['假日']}).json()['paused']
    assert owner.patch(URL, json={'paused': False}).json()['excludePatterns'] == ['假日']
    assert owner.get(URL).json()['paused'] is False


def test_schedule_revisions_and_minutes(calendar, db, client):
    worker, remote = calendar
    worker.tick(NOW - timedelta(seconds=1))
    worker.configure({'paused': True})
    worker.tick(NOW)
    assert not remote.calls
    worker.configure({'paused': False})
    worker.wake.clear()
    worker.tick(NOW)
    assert worker.status()['counts'] == {'created': 1, 'updated': 0, 'excluded': 1}
    assert remote.calls[0]['timeMin'] == remote.calls[1]['timeMin'] == '2025-11-02T00:00:00+08:00'
    first = db.documents.find_one()
    assert first['capturedAt'] == first['createdAt']
    assert first['version'] == 1
    target = client.get('/api/target-timeline/week?date=2026-01-03').json()['documents'][0]['targetTime']
    assert target == {'precision': 'minute', 'value': '2026-01-03T09:35'}
    worker.tick(NOW + timedelta(hours=1))
    assert len(remote.calls) == 2
    worker.tick(NOW + timedelta(days=1))
    assert remote.calls[2]['syncToken'] == 'next'
    assert db.documents.count_documents({}) == 1
    remote.items = [dict(EVENT, start={'date': '2026-01-04'}, end={'date': '2026-01-05'})]
    worker.tick(NOW + timedelta(days=2))
    active = db.documents.find_one({'status': 'active'})
    assert active['version'] == 2 and active['rootId'] == first['_id']
    assert first['capturedAt'] == active['capturedAt']
    assert db.documents.find_one({'_id': first['_id']}) == dict(first, status='superseded')
    assert client.get('/api/target-timeline?date=2026-01-03').json()['documents'] == []
    assert db.document_target_times.find_one({'_id': active['_id']})['targetTime'] == {
        'precision': 'day', 'value': '2026-01-04'}
    remote.items = [{'id': 'a', 'status': 'cancelled'}, {'id': 'other', 'status': 'cancelled'}]
    worker.tick(NOW + timedelta(days=3))
    assert db.documents.count_documents({}) == 3
    assert worker.analysis.get_target_time(first['_id'])['targetTime'] is None


def test_month_end_and_target_failure(calendar, db, monkeypatch):
    worker, remote = calendar
    assert two_months_before(datetime(2024, 4, 30)) == datetime(2024, 2, 29)
    remote.instances = [dict(EVENT, id='repeat_1', recurringEventId='repeat')]
    with monkeypatch.context() as patch:
        def fail(*args):
            raise RuntimeError('secret')
        patch.setattr(worker.analysis, 'put_target_time', fail)
        worker.tick(NOW)
    assert 'secret' not in worker.status()['error']
    assert db.calendar_worker.count_documents({'token': {'$exists': True}}) == 0
    worker.tick(NOW + timedelta(minutes=15))
    assert worker.status()['error'] is None
    assert db.documents.count_documents({}) == db.document_target_times.count_documents({}) == 2


def test_transport_refresh_pagination_and_expiry(monkeypatch, tmp_path):
    credentials = tmp_path / 'test.json'
    credentials.write_text('{"client_id":"test","client_secret":"stub","refresh_token":"fake"}')

    class Response:
        def __init__(self, data, status=200):
            self.status_code = status
            self.json = lambda: data

    def post(url, **kwargs):
        assert kwargs['data']['grant_type'] == 'refresh_token'
        return Response({'access_token': 'mock'})

    def get(url, **kwargs):
        assert '/calendars/a%2Fb/events' in url
        assert kwargs['headers']['Authorization'] == 'Bearer mock'
        params = kwargs['params']
        if params.get('syncToken'):
            return Response({}, 410)
        return Response({} if params.get('pageToken') == 'page2' else {'nextPageToken': 'page2'})

    monkeypatch.setattr(google_calendar.requests, 'post', post)
    monkeypatch.setattr(google_calendar.requests, 'get', get)
    google = google_calendar.GoogleCalendar(str(credentials))
    assert len(list(google.events('a/b'))) == 2
    with pytest.raises(google_calendar.ExpiredCursor):
        list(google.events('a/b', syncToken='expired'))


def test_cursor_recovery_and_series_cancellation(calendar, db, monkeypatch):
    worker, remote = calendar
    remote.instances = [dict(EVENT, id='repeat_1', recurringEventId='repeat')]
    worker.tick(NOW)
    original = remote.events

    def expired(cid, **params):
        if 'syncToken' in params:
            raise google_calendar.ExpiredCursor
        return original(cid, **params)

    monkeypatch.setattr(remote, 'events', expired)
    remote.instances = []
    remote.items.append({'status': 'cancelled', 'id': 'repeat'})
    worker.tick(NOW + timedelta(days=1))
    assert worker.status()['error'] is None
    assert remote.calls[2]['timeMin'] == remote.calls[0]['timeMin']
    assert db.documents.count_documents({}) == 3
    assert db.documents.count_documents({'status': 'active'}) == 2
    assert db.documents.find_one({'version': 2})['content'].startswith('已取消')


def test_lifespan_starts_and_stops_isolated_worker(make_client, monkeypatch):
    from threading import Event

    ran = Event()
    monkeypatch.setattr(calendar_worker.CalendarWorker, 'tick', lambda self, now: ran.set())
    client = make_client(google_calendar_credentials='unused-test-path', api_token_hashes=_token_hashes('owner'))
    worker = client.app.state.calendar
    assert ran.wait(2)
    worker.close()
    assert not worker.thread.is_alive()


def test_exclude_only_all_day_home(calendar, db):
    worker, remote = calendar
    home = {'id': 'home', 'summary': 'Home', 'start': {'date': '2026-01-03'}}
    remote.items = [home, dict(EVENT, summary='Home'), dict(home, id='other', summary='Home Office')]
    remote.instances = [dict(home, id='repeat_1', recurringEventId='repeat')]
    worker.tick(NOW)
    assert worker.status()['error'] is None
    assert sorted(d['content'].splitlines()[0] for d in db.documents.find({'status': 'active'})) == [
        'Home', 'Home Office']
    assert db.calendar_events.count_documents({}) == 2


def test_explicit_calendar_id(calendar, monkeypatch):
    worker, remote = calendar
    worker.calendar_id = 'a/b'

    def pages(path, **params):
        assert path == 'calendars/a%2Fb'
        yield {'id': 'chosen', 'summary': '生活'}

    monkeypatch.setattr(remote, 'pages', pages)
    worker.tick(NOW)
    assert worker.status()['counts']['created'] == 1
