const assert = require('node:assert/strict');
const { test } = require('node:test');
const { isoWeek, localHour, localMinute, periodOptions, targetDay, targetLabel } = require('../frontend/src/goal-time.js');
const { updateWeek } = require('../frontend/src/goal-week.js');

test('week selection and display agree across ISO year boundaries', () => {
  for (const [day, value, monday] of [
    ['2025-12-29', '2026-W01', '2025-12-29'],
    ['2026-01-04', '2026-W01', '2025-12-29'],
    ['2027-01-03', '2026-W53', '2026-12-28'],
    ['2027-01-04', '2027-W01', '2027-01-04'],
  ]) {
    assert.equal(isoWeek(day), value);
    assert.equal(targetDay({ precision: 'week', value }), monday);
  }
  assert.equal(targetLabel({ precision: 'week', value: '2026-W53' }), '2026-12-28 至 2027-01-03');
});

test('defaults use calendar time and roll over at midnight, leap day and month end', () => {
  const now = localHour('Asia/Shanghai', new Date('2026-12-31T15:58:00Z'));
  assert.equal(now, '2026-12-31T23');
  const old = { precision: 'day', value: '2025-02-03' };
  assert.deepEqual(periodOptions('hour', old, now), { min: '2027-01-01T00', suggestion: '2027-01-01T00' });
  assert.deepEqual(periodOptions('day', old, now), { min: '2026-12-31', suggestion: '2027-01-01' });
  assert.deepEqual(periodOptions('week', old, now), { min: '2026-12-28', suggestion: '2027-01-04' });
  assert.deepEqual(periodOptions('month', old, now), { min: '2026-12', suggestion: '2027-01' });
  const future = { precision: 'minute', value: '2028-02-28T23:35' };
  assert.equal(periodOptions('day', future, now).min, '2028-02-29');
  assert.equal(periodOptions('hour', future, now).min, '2028-02-29T00');
  assert.equal(periodOptions('month', future, now).min, '2028-03');
  assert.equal(periodOptions('week', { precision: 'week', value: '2026-W53' }, now).min, '2027-01-04');
});

function goal(id, precision, value) {
  return { id, version: 1, versionId: id, capturedAt: '2026-12-01T00:00:00.000Z', targetTime: { precision, value } };
}

test('minute options preserve minutes and carry across dates in the server zone', () => {
  const now = localMinute('Asia/Shanghai', new Date('2026-12-31T15:59:44Z'));
  assert.equal(now, '2026-12-31T23:59');
  assert.equal(periodOptions('minute', goal('a', 'hour', '2026-12-31T12').targetTime, now).min, '2027-01-01T00:00');
  const base = { precision: 'minute', value: '2027-01-01T12:05' };
  assert.equal(periodOptions('minute', base, now).suggestion, '2027-01-01T12:06');
  assert.equal(periodOptions('hour', base, now).suggestion, '2027-01-01T13');
});

test('pin and edit update both instances of a diary', () => {
  const diary = goal('a', 'day', '2026-12-01');
  const week = { documents: [diary, { ...diary, eventKind: 'plan' }] };
  assert.ok(updateWeek(week, { id: 'a', version: 1, pinned: true }).documents.every(d => d.pinned));
  assert.deepEqual(updateWeek(week, { id: 'a', version: 2 }).documents, []);
});

test('moves update every affected week and preserve references to unaffected weeks and cards', () => {
  const original = goal('a', 'month', '2026-12');
  const december = { weekStart: '2026-12-21', weekEnd: '2026-12-27', documents: [original] };
  const crossing = { weekStart: '2026-12-28', weekEnd: '2027-01-03', documents: [original] };
  const january = { weekStart: '2027-01-04', weekEnd: '2027-01-10', documents: [] };
  const moved = goal('a', 'month', '2027-01');
  assert.deepEqual(updateWeek(december, moved).documents, []);
  assert.deepEqual(updateWeek(crossing, moved).documents, [moved]);
  assert.deepEqual(updateWeek(january, moved).documents, [moved]);
  assert.deepEqual(crossing.documents, [original]);
  assert.equal(updateWeek(january, goal('a', 'week', '2026-W53')), january);
});

test('late prefetch replays moves and pins in order, without duplicates or resurrecting an edited goal', () => {
  const meeting = goal('b', 'minute', '2027-01-05T10:15');
  const early = goal('c', 'hour', '2027-01-05T08');
  const week = { weekStart: '2027-01-04', weekEnd: '2027-01-10', documents: [early, meeting] };
  const moved = goal('a', 'hour', '2027-01-05T10');
  const pin = { id: 'a', version: 1, pinned: true, pinnedAt: '2026-12-31T00:00:00.000Z' };
  const replayed = [moved, moved, pin].reduce(updateWeek, week);
  assert.deepEqual(replayed.documents, [early, { ...moved, ...pin }, meeting]);
  assert.equal(replayed.documents[0], early);
  assert.deepEqual(updateWeek(replayed, { id: 'a', version: 2 }).documents, [early, meeting]);
  const newer = { ...week, documents: [{ ...moved, version: 2 }] };
  assert.equal(updateWeek(newer, moved), newer);
});
