from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from zipfile import BadZipFile, ZipFile

import pytest
from pymongo.errors import AutoReconnect

from app.core import ApiError
from app.filestore import FileStore
from app.services import garmin_sync
from app.services.garmin_api import GarminError
from app.services.garmin_store import GarminStore
from app.services.garmin_sync import GarminSync, due_days

NOW = datetime(2026, 12, 26, 12, tzinfo=UTC)
DAY = '2026-12-26'
MS = int(NOW.timestamp() * 1000)


def archive() -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, 'w') as files:
        files.writestr('workout.fit', b'fake fit')
    return buffer.getvalue()


class FakeApi:
    def __init__(self):
        self.replies = {'summary': {'totalSteps': 10}, 'heartRate': {'heartRateValues': [[MS, 64]]},
                        'activities': [{'activityId': 7}]}
        self.calls = []
        self.downloads = []

    def read(self, kind, day, *, start=0, activity_id=None):
        self.calls.append((kind, day, start))
        if kind == 'activity':
            return {'activityId': activity_id, 'description': 'private'}
        if start:
            return []
        result = self.replies.get((kind, day), self.replies.get(kind))
        if isinstance(result, Exception):
            raise result
        return result

    @contextmanager
    def download(self, activity_id):
        self.downloads.append(activity_id)
        yield BytesIO(archive())


def make_worker(db, settings):
    store = GarminStore(db, FileStore(settings.hot_root))
    store.ensure()
    return GarminSync(FakeApi(), store)


@pytest.fixture
def worker(db, settings):
    return make_worker(db, settings)


def test_only_incremental_after_activation_and_resume_missed_sunday():
    assert due_days(NOW, {}) == (DAY, [DAY])
    state = {'startDate': DAY, 'scheduledThrough': DAY, 'pending': []}
    assert due_days(NOW + timedelta(hours=5, minutes=59), state) == (DAY, [])
    assert due_days(NOW + timedelta(hours=6), state) == ('2026-12-27', ['2026-12-27', DAY])
    state['startDate'] = '2026-01-01'
    assert len(due_days(NOW + timedelta(days=1), state)[1]) == 30
    assert len(due_days(NOW + timedelta(days=2), state)[1]) == 31
    state['scheduledThrough'] = '2026-12-27'
    assert due_days(NOW + timedelta(days=2), state)[1] == ['2026-12-28', '2026-12-27', DAY]
    assert due_days(NOW + timedelta(days=61), state)[1][-1] == '2026-12-28'
    # An initial pre-02:00 run does not skip that morning's scheduled refresh.
    assert due_days(NOW + timedelta(hours=5), {}) == (DAY, ['2026-12-27'])


def check_incremental(worker, db):
    worker.tick(NOW)
    state = db.health_sync.find_one()
    assert state['startDate'] == DAY and state['lastSuccess'] and not state['pending']
    calls = len(worker.api.calls)
    worker.tick(NOW + timedelta(minutes=5))
    assert len(worker.api.calls) == calls
    worker.sync_day(DAY)
    assert db.health_raw.count_documents({}) == 4
    assert db.health_files.count_documents({'state': 'committed'}) == 1
    assert db.health_daily.count_documents({}) == db.health_metrics.count_documents({}) == 1
    assert worker.api.downloads == [7]
    assert worker.store.archive_exists('activity', '7')
    worker.api.replies['summary'] = {'totalSteps': 23}
    worker.api.replies['heartRate'] = {'heartRateValues': [[MS + 60000, 80]]}
    worker.sync_day(DAY)
    assert db.health_raw.count_documents({}) == 6
    assert db.health_raw.count_documents({'payload.totalSteps': 10}) == 1
    assert db.health_daily.find_one()['steps'] == 23
    metrics = db.health_metrics.find_one()
    assert metrics['samples'] == [{'at': NOW, 'value': 64}, {'at': NOW + timedelta(minutes=1), 'value': 80}]
    assert len(metrics['rawIds']) == 2
    worker.api.replies['heartRate'] = {'heartRateValues': [[MS, 63]]}
    worker.api.replies['summary'] = None
    worker.sync_day(DAY)
    assert [p['value'] for p in db.health_metrics.find_one()['samples']] == [63, 80]
    assert db.health_daily.find_one()['steps'] == 23
    assert db.documents.count_documents({}) == db.files.count_documents({}) == 0


def test_raw_versions_dedupe_and_no_public_documents(worker, db, client):
    check_incremental(worker, db)
    assert client.get('/api/documents').json()['documents'] == []
    assert client.get('/api/files/' + db.health_files.find_one()['_id'] + '/content').status_code == 404


@pytest.mark.integration
def test_real_mongo_garmin_upserts_and_binary_separation(real_db, settings):
    worker = make_worker(real_db, settings)
    check_incremental(worker, real_db)
    worker.store.raw(DAY, 'heartRate', {'userProfilePK': 42})
    assert make_worker(real_db, settings).profile == '42'


def test_replay_after_rate_limit_respects_delay_and_does_not_expose_errors(worker, db, monkeypatch, caplog):
    monkeypatch.setattr(garmin_sync, 'utcnow', lambda: NOW)
    worker.api.replies['hrv'] = GarminError(429, 3600)
    worker.tick(NOW)
    state = db.health_sync.find_one()
    assert state['pending'] == [DAY] and 'lastSuccess' not in state
    assert state['error']['status'] == 429
    assert worker.api.calls[-1][0] == 'hrv'
    count = len(worker.api.calls)
    worker.tick(NOW + timedelta(minutes=59))
    assert len(worker.api.calls) == count
    worker.api.replies['hrv'] = RuntimeError('private credentials')
    worker.tick(NOW + timedelta(hours=1))
    assert 'private credentials' not in str(db.health_sync.find_one()) + caplog.text
    del worker.api.replies['hrv']
    GarminSync(worker.api, worker.store).tick(NOW + timedelta(hours=2))
    assert not db.health_sync.find_one()['pending']
    assert db.health_raw.count_documents({}) == 4


def test_isolated_endpoint_failure_keeps_other_days_and_retries_only_pending(worker, db, monkeypatch):
    monkeypatch.setattr(garmin_sync, 'utcnow', lambda: NOW)
    db.health_sync.insert_one({'_id': 'garmin', 'startDate': '2026-12-25', 'scheduledThrough': '2026-12-25'})
    worker.api.replies['sleep', DAY] = GarminError(500)
    worker.tick(NOW)
    state = db.health_sync.find_one()
    assert state['pending'] == [DAY] and state['error']['stage'] == 'sleep'
    assert db.health_daily.count_documents({}) == 2
    worker.api.replies['sleep', DAY] = {'sleepTimeSeconds': 60}
    worker.api.calls.clear()
    worker.tick(state['retryAt'])
    assert {day for _, day, _ in worker.api.calls} == {DAY}
    assert db.health_daily.find_one({'date': DAY})['sleep']['durationMinutes'] == 1


def test_empty_days_or_mismatched_responses_do_not_create_measurements(worker, db):
    worker.api.replies = {'summary': {'includesWellnessData': False, 'totalSteps': 0},
                          'hrv': None, 'bodyBattery': [], 'sleep': {}}
    worker.sync_day(DAY)
    assert db.health_daily.count_documents({}) == db.health_metrics.count_documents({}) == 0
    worker.api.replies['heartRate'] = {'calendarDate': '2026-12-25'}
    with pytest.raises(ApiError):
        worker.sync_day(DAY)


def test_activity_pagination_and_crash_after_rename(worker, db, monkeypatch):
    monkeypatch.setattr(garmin_sync, 'PAGE_SIZE', 1)
    with monkeypatch.context() as crash:
        def fail(*args, **kwargs):
            raise AutoReconnect('fake interruption')
        crash.setattr(db.health_files, 'update_one', fail)
        with pytest.raises(AutoReconnect):
            worker.sync_day(DAY)
    row = db.health_files.find_one()
    assert row['state'] == 'pending'
    path = worker.store.files.final_path(row['_id'])
    first_bytes = path.read_bytes()
    worker.sync_day(DAY)
    assert path.read_bytes() == first_bytes
    assert db.health_files.count_documents({'state': 'committed'}) == 1
    assert ('activities', DAY, 1) in worker.api.calls
    assert worker.store.archive_exists('activity', '7')


def test_invalid_zip_never_committed(worker, db):
    with pytest.raises(BadZipFile):
        worker.store.archive('activity', '19', BytesIO(b'not a zip'))
    assert not worker.store.archive_exists('activity', '19')
    assert not list(worker.store.files.tmp.iterdir())
    assert not db.health_files.find_one({'state': 'committed'})
    corrupt = archive().replace(b'fake fit', b'bad data')
    with pytest.raises(ApiError):
        worker.store.archive('activity', '19', BytesIO(corrupt))
    assert not worker.store.archive_exists('activity', '19')


def test_replaced_key_cannot_mix_profiles_after_restart(worker, db):
    worker.api.replies['summary'] = {'userProfileId': 42, 'totalSteps': 12}
    worker.sync_day(DAY)
    worker.api.replies['summary'] = {'userProfileId': 43, 'totalSteps': 99}
    with pytest.raises(ApiError) as error:
        GarminSync(worker.api, worker.store).sync_day(DAY)
    assert error.value.status == 409
    assert db.health_raw.count_documents({'kind': 'summary'}) == 1
    assert db.health_daily.find_one()['steps'] == 12


def test_overlap_with_offline_export_retains_finer_samples(worker, db):
    ref = worker.store.raw(DAY, 'export', {'archiveId': 'offline'})
    worker.store.project(DAY, {'steps': 1, 'sleep': {'deepMinutes': 33}},
                         {'heartRate': [{'at': NOW - timedelta(minutes=1), 'value': 58}]}, {'export': ref})
    worker.api.replies['sleep'] = {'sleepTimeSeconds': 3600}
    worker.sync_day(DAY)
    assert db.health_daily.count_documents({}) == 1
    row = db.health_daily.find_one()
    assert row['steps'] == 10 and row['sleep'] == {'durationMinutes': 60, 'deepMinutes': 33}
    assert [p['value'] for p in db.health_metrics.find_one()['samples']] == [58, 64]
    assert ref in db.health_metrics.find_one()['rawIds']
