from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from app.core import ApiError
from app.services import garmin_api
from app.services.garmin_api import BASE, PAGE_SIZE, TOKEN, GarminApi, GarminError

DAY = '2026-12-26'


def reply(body: bytes = b'{}', status: int = 200, **headers) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result.raw = BytesIO(body)
    result.headers.update(headers)
    return result


@pytest.fixture
def transport(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, 'now', clock.now + seconds)
    monkeypatch.setattr(garmin_api, 'time', clock)
    session = Mock(spec=requests.Session)
    api = GarminApi('fake', session=session)
    yield api, session, clock
    api.close()
    session.close.assert_called_once()


def test_china_only_pacing_token_refresh_and_daily_queries(transport):
    api, session, clock = transport
    session.request.side_effect = [
        reply(b'a.b.c\n'), reply(b'{"totalSteps":0}'), reply(status=401), reply(b'd.e.f'), reply(b'[]'),
        reply(status=204), reply(b'g.h.i'), reply(b'null'),
    ]
    assert api.read('summary', DAY) == {'totalSteps': 0}
    assert api.read('activities', DAY, start=50) == []
    assert api.read('hrv', DAY) is None
    assert clock.now == 5
    clock.now += 24 * 3600
    assert api.read('heartRate', DAY) is None
    assert session.trust_env is False
    calls = session.request.call_args_list
    assert BASE == 'https://personal.connectapi.garmin.cn'
    assert calls[0].args == ('POST', BASE + TOKEN)
    assert calls[0].kwargs['headers']['Authorization'] == 'ApiKey fake'
    for call in calls:
        assert call.args[1].startswith(BASE + '/')
        assert call.kwargs['allow_redirects'] is False
        assert call.kwargs['stream'] and call.kwargs['timeout']
    assert calls[1].kwargs['params'] == {'calendarDate': DAY}
    assert calls[1].kwargs['headers']['Authorization'] == 'Bearer a.b.c'
    assert calls[4].kwargs['headers']['Authorization'] == 'Bearer d.e.f'
    assert calls[4].kwargs['params'] == {'startDate': DAY, 'endDate': DAY, 'start': 50, 'limit': PAGE_SIZE}
    assert calls[7].kwargs['headers']['Authorization'] == 'Bearer g.h.i'


@pytest.mark.parametrize('responses,status,delay', [
    ([reply(b'fake')], 0, 0),
    ([reply(b'fake', 401)], 401, 0),
    ([reply(b'a.b.c'), reply(b'fake', 401), reply(b'd.e.f'), reply(b'fake', 401)], 401, 0),
    ([reply(b'a.b.c'), reply(b'fake', 302, Location='https://example.org/')], 302, 0),
    ([reply(b'a.b.c'), reply(b'fake', 429, **{'Retry-After': '720'})], 429, 720),
    ([reply(b'{"retryInSeconds":82}', 429)], 429, 82),
    ([reply(b'a.b.c'), reply(b'fake', 404)], 404, 0),
    ([reply(b'a.b.c'), reply(b'fake')], 0, 0),
    ([reply(b'a.b.c'), reply(b'{"error":"fake"}')], 0, 0),
    ([reply(b'a.b.c'), requests.Timeout('fake')], 0, 0),
])
def test_no_response_in_errors_or_redirects(transport, responses, status, delay):
    api, session, _ = transport
    session.request.side_effect = responses
    with pytest.raises(GarminError) as error:
        api.read('sleep', DAY)
    assert error.value.status == status
    assert error.value.retry_after == delay
    assert 'fake' not in str(error.value)
    assert session.request.call_count == len(responses)


def test_archive_stream_and_unavailable_files(transport):
    api, session, _ = transport
    session.request.side_effect = [reply(b'a.b.c'), reply(b'PK...'), reply(status=404), reply(status=204),
                                   reply(status=503)]
    with api.download(17) as stream:
        assert stream.read(2) == b'PK'
    assert stream.closed
    assert session.request.call_args.args == ('GET', BASE + '/download-service/files/activity/17')
    for _ in range(2):
        with api.download(17) as missing:
            assert missing is None
    with pytest.raises(GarminError):
        with api.download(17):
            pytest.fail('unexpected archive')
    with pytest.raises(ApiError):
        api.read('activity', DAY, activity_id=-1)


def test_only_single_day_queries(transport):
    api, session, _ = transport
    session.request.side_effect = [reply(b'a.b.c'), reply(), reply(), reply(b'[{}]'), reply(b'[]'), reply()]
    for kind in ('sleep', 'spo2', 'bodyBattery', 'vo2Max'):
        api.read(kind, DAY)
    api.read('activity', DAY, activity_id=17)
    _, sleep, spo2, battery, vo2, activity = session.request.call_args_list
    assert sleep.kwargs['params'] == {'date': DAY}
    assert spo2.args[1].endswith('/spo2acclimation/' + DAY)
    assert battery.kwargs['params'] == {'startDate': DAY, 'endDate': DAY, 'chunks': 1440}
    assert vo2.args[1].endswith(f'/maxmet/daily/{DAY}/{DAY}')
    assert activity.args[1].endswith('/activity/17')


def test_empty_success_body_is_not_a_broken_response(transport):
    api, session, _ = transport
    session.request.side_effect = [reply(b'a.b.c'), reply(b'')]
    assert api.read('sleep', DAY) is None
