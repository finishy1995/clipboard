import { moveDay } from './dates.js';

// Calendar strings are wall-clock values in TIMEZONE. Use UTC only for date arithmetic.
const two = value => String(value).padStart(2, '0');

export function localMinute(timeZone, now = new Date()) {
  const parts = new Intl.DateTimeFormat('en', {
    timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(now);
  const { year, month, day, hour, minute } = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${year}-${month}-${day}T${hour}:${minute}`;
}

export function localHour(timeZone, now) {
  return localMinute(timeZone, now).slice(0, 13);
}

function monday(day) {
  const weekday = new Date(day + 'T12:00:00Z').getUTCDay() || 7;
  return moveDay(day, 1 - weekday);
}

function firstMonday(year) {
  return monday(year + '-01-04');
}

export function isoWeek(day) {
  // The Thursday determines the ISO year even when Monday is in December.
  const start = monday(day);
  const year = moveDay(start, 3).slice(0, 4);
  const number = 1 + (Date.parse(start) - Date.parse(firstMonday(year))) / (7 * 86400000);
  return `${year}-W${two(number)}`;
}

export function targetDay({ precision, value }) {
  if (precision === 'month') return value + '-01';
  if (precision === 'week') return moveDay(firstMonday(value.slice(0, 4)), 7 * (Number(value.slice(6)) - 1));
  return value.slice(0, 10);
}

export function targetLabel(target) {
  const { precision, value } = target;
  if (precision === 'month') return `${value.slice(0, 4)} 年 ${Number(value.slice(5))} 月`;
  if (precision === 'week') {
    const start = targetDay(target);
    return `${start} 至 ${moveDay(start, 6)}`;
  }
  return value.replace('T', ' ') + (precision === 'hour' ? ':00' : '');
}

function nextPeriod(precision, stamp) {
  const day = stamp.slice(0, 10);
  if (precision === 'month') return moveDay(day.slice(0, 7) + '-01', 31)?.slice(0, 7);
  if (precision === 'week') return moveDay(monday(day), 7);
  if (precision === 'day') return moveDay(day, 1);
  if (precision === 'minute') {
    const minute = Number(stamp.slice(14) || '00');
    if (minute < 59) return stamp.slice(0, 13) + ':' + two(minute + 1);
    const hour = nextPeriod('hour', stamp);
    return hour && hour + ':00';
  }
  const hour = Number(stamp.slice(11, 13));
  if (hour < 23) return day + 'T' + two(hour + 1);
  const tomorrow = moveDay(day, 1);
  return tomorrow && tomorrow + 'T00';
}

export function periodOptions(precision, base, now) {
  const start = targetDay(base) + 'T' + (base.value.slice(11) || '00');
  const suggestion = nextPeriod(precision, start > now ? start : now);
  const today = now.slice(0, 10);
  const current = precision === 'month' ? today.slice(0, 7) : precision === 'week' ? monday(today) : today;
  const earliest = nextPeriod(precision, start);
  const min = ['hour', 'minute'].includes(precision) ? suggestion : earliest < current ? current : earliest;
  return { suggestion, min };
}
