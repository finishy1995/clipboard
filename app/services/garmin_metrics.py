"""Project a Garmin calendar day's raw responses into daily values and UTC samples."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from math import isfinite


def _utc(value: object, *, wall_clock: bool = False) -> datetime | None:
    # Garmin sends both epoch milliseconds and GMT strings without a trailing Z.
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return datetime.fromtimestamp(value / 1000, UTC)
        if isinstance(value, str) and len(value) > 10:
            stamp = datetime.fromisoformat(value)
            if wall_clock or stamp.tzinfo is None:
                return stamp.replace(tzinfo=UTC)
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _number(*values: object, positive: bool = False, maximum: float = float('inf')) -> int | float | None:
    for value in values:
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and isfinite(value) and 0 <= value <= maximum and (value or not positive)):
            return value
    return None


def _pairs(data: dict, field: str, descriptors: str, prefix: str, metric: str) -> Iterator[tuple]:
    # Each chart has its own descriptor names. SpO2 can also include an altitude column.
    key, index = (prefix + 'Key', prefix + 'Index') if prefix else ('key', 'index')
    columns = {str(item.get(key)).lower(): item[index] for item in data.get(descriptors) or []
               if isinstance(item, dict) and isinstance(item.get(index), int) and item[index] >= 0}
    time_col, value_col = columns.get('timestamp', 0), columns.get(metric, 1)
    for row in data.get(field) or []:
        if isinstance(row, list) and len(row) > max(time_col, value_col):
            yield row[time_col], row[value_col]


def _samples(pairs: Iterable[tuple], *, positive: bool = True, maximum: float = float('inf')) -> list[dict]:
    # Body Battery may have two different values for the same instant.
    points = {}
    for timestamp, value in pairs:
        at = _utc(timestamp)
        if at and _number(value, positive=positive, maximum=maximum) is not None:
            points[at, value] = {'at': at, 'value': value}
    return sorted(points.values(), key=lambda point: point['at'])


def normalize(day: str, payloads: dict) -> tuple[dict, dict]:
    """Return derived fields only. Missing readings and negative sentinels stay absent."""
    summary = payloads.get('summary') or {}
    if summary.get('includesWellnessData') is False and not summary.get('includesActivityData'):
        summary = {}
    heart = payloads.get('heartRate') or {}
    sleep = payloads.get('sleep') or {}
    hrv = payloads.get('hrv') or {}
    oxygen = payloads.get('spo2') or {}
    batteries = [row for row in payloads.get('bodyBattery') or []
                 if isinstance(row, dict) and row.get('date', day) == day]

    metrics = {
        'heartRate': _samples(_pairs(heart, 'heartRateValues', 'heartRateValueDescriptors', '', 'heartrate')),
        'hrv': _samples((row.get('readingTimeGMT'), row.get('hrvValue')) for row in hrv.get('hrvReadings') or []
                        if isinstance(row, dict)),
        'spo2': _samples(_pairs(oxygen, 'spO2SingleValues', 'spO2SingleValuesDescriptorList',
                                'spo2ValueDescriptor', 'spo2level'), maximum=100),
        'spo2Hourly': _samples(_pairs(oxygen, 'spO2HourlyAverages', 'spO2HourlyAveragesDescriptorList',
                                      'spo2ValueDesc', 'spo2level'), maximum=100),
        'bodyBattery': _samples((point for row in batteries for point in _pairs(
            row, 'bodyBatteryValuesArray', 'bodyBatteryValueDescriptorDTOList', 'bodyBatteryValueDescriptor',
            'bodybatterylevel')), positive=False, maximum=100),
    }
    daily = {
        'steps': _number(summary.get('totalSteps')),
        'distanceMeters': _number(summary.get('totalDistanceMeters')),
        'totalKilocalories': _number(summary.get('totalKilocalories')),
        'activeKilocalories': _number(summary.get('activeKilocalories')),
        'bmrKilocalories': _number(summary.get('bmrKilocalories')),
        'hrvMs': _number((hrv.get('hrvSummary') or {}).get('lastNightAvg'), positive=True),
        'avgSpo2': _number(oxygen.get('averageSpO2'), summary.get('averageSpo2'), positive=True, maximum=100),
        'lowestSpo2': _number(oxygen.get('lowestSpO2'), summary.get('lowestSpo2'), positive=True, maximum=100),
        'avgStress': _number(summary.get('averageStressLevel'), maximum=100),
        'maxStress': _number(summary.get('maxStressLevel'), maximum=100),
        'bodyBatteryMax': _number(summary.get('bodyBatteryHighestValue'), maximum=100),
        'bodyBatteryMin': _number(summary.get('bodyBatteryLowestValue'), maximum=100),
        'avgWakingRespiration': _number(summary.get('avgWakingRespirationValue'), positive=True),
    }
    for field in ('restingHeartRate', 'minHeartRate', 'maxHeartRate'):
        daily[field] = _number(heart.get(field), summary.get(field), positive=True)
    # Garmin's "Local" clock represents wall time. Preserve its offset without
    # applying the server's time zone to samples or shifting a night to another day.
    for data, field, suffix in ((summary, 'wellnessStartTime', 'Gmt'), (heart, 'startTimestamp', 'GMT'),
                                (oxygen, 'startTimestamp', 'GMT')):
        start = _utc(data.get(field + suffix))
        local = _utc(data.get(field + 'Local'), wall_clock=True)
        if start and local:
            daily['sourceOffsetMinutes'] = int((local - start).total_seconds() / 60)
            break

    night = {
        'startAt': _utc(sleep.get('sleepStartTimestampGMT')),
        'endAt': _utc(sleep.get('sleepEndTimestampGMT')),
        'avgRespiration': _number(sleep.get('averageRespirationValue'), positive=True),
        'avgSpo2': _number(sleep.get('averageSpO2Value'), oxygen.get('avgSleepSpO2'), positive=True, maximum=100),
    }
    for stage, field in (('duration', 'sleepTime'), ('deep', 'deepSleep'), ('light', 'lightSleep'),
                         ('rem', 'remSleep'), ('awake', 'awakeSleep'), ('nap', 'napTime'),
                         ('unmeasurable', 'unmeasurableSleep')):
        seconds = _number(sleep.get(field + 'Seconds'))
        if seconds is not None:
            night[stage + 'Minutes'] = seconds / 60
    if any(value is not None for value in night.values()):
        daily['sleep'] = {key: value for key, value in night.items() if value is not None}

    for event in payloads.get('vo2Max') or []:
        if not isinstance(event, dict):
            continue
        for sport in ('generic', 'cycling', 'rowing'):
            row = event.get(sport) or {}
            value = _number(row.get('vo2MaxPreciseValue'), row.get('vo2MaxValue'), positive=True)
            if row.get('calendarDate', day) == day and value is not None:
                daily.setdefault('vo2Max', {})[sport] = value
    return ({key: value for key, value in daily.items() if value is not None},
            {key: points for key, points in metrics.items() if points})
