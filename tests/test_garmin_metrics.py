from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.services.garmin_metrics import normalize

DAY = '2025-01-01'
START = datetime(2024, 12, 31, 16, tzinfo=UTC)
MS = int(START.timestamp() * 1000)


def test_daily_fields_use_source_day_and_utc_instants():
    daily, metrics = normalize(DAY, {
        'summary': {
            'totalSteps': 0, 'totalDistanceMeters': 0.0, 'totalKilocalories': 1430.5,
            'activeKilocalories': 0, 'bmrKilocalories': 1430.5, 'restingHeartRate': 50,
            'averageStressLevel': 0, 'maxStressLevel': 46, 'bodyBatteryHighestValue': 80,
            'bodyBatteryLowestValue': 17, 'avgWakingRespirationValue': 12.5, 'averageSpo2': 98,
            'wellnessStartTimeGmt': '2024-12-31T16:00:00.0', 'wellnessStartTimeLocal': '2025-01-01T00:00:00.0',
        },
        'heartRate': {'restingHeartRate': None, 'minHeartRate': 43, 'maxHeartRate': 145},
        'sleep': {
            'sleepStartTimestampGMT': MS - 3600000, 'sleepEndTimestampGMT': '2025-01-01T06:00:00+08:00',
            'sleepTimeSeconds': 25200, 'deepSleepSeconds': 3660, 'remSleepSeconds': 3600,
            'lightSleepSeconds': 17940, 'awakeSleepSeconds': 0, 'napTimeSeconds': 30,
            'averageRespirationValue': 11.5, 'averageSpO2Value': 97,
        },
        'hrv': {'hrvSummary': {'lastNightAvg': 42, 'weeklyAvg': 49}},
        'vo2Max': [{'generic': {'calendarDate': DAY, 'vo2MaxPreciseValue': 49.8, 'vo2MaxValue': 50},
                    'cycling': {'vo2MaxValue': 51}, 'rowing': {'calendarDate': '2025-01-02', 'vo2MaxValue': 47}}],
    })
    assert not metrics
    assert daily == {
        'steps': 0, 'distanceMeters': 0.0, 'totalKilocalories': 1430.5, 'activeKilocalories': 0,
        'bmrKilocalories': 1430.5, 'restingHeartRate': 50, 'minHeartRate': 43, 'maxHeartRate': 145,
        'avgStress': 0, 'maxStress': 46, 'bodyBatteryMax': 80, 'bodyBatteryMin': 17,
        'avgWakingRespiration': 12.5, 'avgSpo2': 98, 'sourceOffsetMinutes': 480, 'hrvMs': 42,
        'sleep': {'startAt': START - timedelta(hours=1), 'endAt': START + timedelta(hours=6),
                  'durationMinutes': 420, 'deepMinutes': 61, 'remMinutes': 60, 'lightMinutes': 299,
                  'awakeMinutes': 0, 'napMinutes': 0.5, 'avgRespiration': 11.5, 'avgSpo2': 97},
        'vo2Max': {'generic': 49.8, 'cycling': 51},
    }


def test_samples_distinguish_hourly_averages_and_preserve_distinct_points():
    daily, metrics = normalize(DAY, {
        'heartRate': {
            'heartRateValueDescriptors': [{'key': 'timestamp', 'index': 1}, {'key': 'heartrate', 'index': 0}],
            'heartRateValues': [[62, MS + 60000], [None, MS], [58, MS], [58, MS], [0, MS], [-1, MS]],
        },
        'hrv': {'hrvReadings': [{'readingTimeGMT': '2024-12-31T16:00:00.000',
                                 'readingTimeLocal': '2025-01-01T00:00:00', 'hrvValue': 48}]},
        'spo2': {
            'spO2SingleValues': [[MS, 97], [MS + 1000, 0]],
            'spO2HourlyAveragesDescriptorList': [{'spo2ValueDescKey': 'spo2Level', 'spo2ValueDescIndex': 2}],
            'spO2HourlyAverages': [[MS, 14, 96], [MS + 3600000, 22, None]],
        },
        'bodyBattery': [
            {'date': DAY, 'bodyBatteryValuesArray': [[MS, 75], [MS, 75], [MS, 78], [MS + 60000, 0]]},
            {'date': '2025-01-02', 'bodyBatteryValuesArray': [[MS + 86400000, 95]]},
        ],
    })
    assert not daily
    later = START + timedelta(minutes=1)
    assert metrics == {
        'heartRate': [{'at': START, 'value': 58}, {'at': later, 'value': 62}],
        'hrv': [{'at': START, 'value': 48}],
        'spo2': [{'at': START, 'value': 97}],
        'spo2Hourly': [{'at': START, 'value': 96}],
        'bodyBattery': [{'at': START, 'value': 75}, {'at': START, 'value': 78}, {'at': later, 'value': 0}],
    }


def test_no_measurements_and_invalid_sentinels_are_absent():
    assert normalize(DAY, {}) == ({}, {})
    assert normalize(DAY, {
        'summary': {'totalSteps': None, 'averageStressLevel': -1, 'totalDistanceMeters': False},
        'sleep': {'sleepStartTimestampGMT': 'invalid', 'sleepTimeSeconds': -1},
        'heartRate': {'restingHeartRate': 0, 'heartRateValues': [None, [], [MS], ['bad', 60], [MS, -1]]},
        'spo2': {'averageSpO2': 0, 'spO2SingleValues': None, 'spO2HourlyAverages': [[MS, 255, 15]]},
        'hrv': {'hrvSummary': None, 'hrvReadings': None},
        'bodyBattery': None, 'vo2Max': [],
    }) == ({}, {})


def test_offset_uses_the_source_clock_when_daily_summary_is_missing():
    daily, _ = normalize(DAY, {
        'heartRate': {'startTimestampGMT': '2025-01-01T05:00:00Z',
                      'startTimestampLocal': '2025-01-01T00:00:00-05:00'},
    })
    assert daily['sourceOffsetMinutes'] == -300
