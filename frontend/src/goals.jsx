import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, request } from './api.js';
import { DocumentCard } from './document-card.jsx';
import { moveDay, shortDay, WEEKDAYS } from './dates.js';
import { updateWeek } from './goal-week.js';
import { Arrow, ReadState } from './shared.jsx';

const WEEK_PATH = '/api/target-timeline/week';

export function useGoalWeeks(onRecordPage) {
  const [weeks, setWeeks] = useState({});
  const pending = useRef(new Map());
  const preview = useRef(null);

  useEffect(() => {
    if (!onRecordPage || weeks.current || navigator.connection?.saveData) return;
    const timer = setTimeout(() => {
      if (document.hidden || !navigator.onLine || pending.current.has('current')) return;
      if (preview.current?.expires > Date.now()) return;
      // Keep speculative reads out of the rendered week cache and never prompt for a token here.
      const data = request(WEEK_PATH, { priority: 'low' }, true)
        .then(response => response.ok ? response.json() : null).catch(() => null);
      preview.current = { data, expires: Date.now() + 60000 };
    }, 1000);
    return () => clearTimeout(timer);
  }, [onRecordPage, weeks.current]);

  const load = useCallback(key => {
    if (pending.current.has(key)) return;
    const changes = [];
    pending.current.set(key, changes);
    setWeeks(previous => previous[key]?.error ? { ...previous, [key]: {} } : previous);
    const suffix = key === 'current' ? '' : `?date=${encodeURIComponent(key)}`;
    const cached = key === 'current' && preview.current;
    if (key === 'current') preview.current = null;
    const read = cached?.expires > Date.now()
      ? cached.data.then(data => data || api(WEEK_PATH))
      : api(WEEK_PATH + suffix);
    read.then(data => {
      if (pending.current.get(key) !== changes) return;
      const entry = { data: changes.reduce(updateWeek, data) };
      setWeeks(previous => ({ ...previous, [key]: entry, [data.weekStart]: entry }));
    }).catch(error => {
      if (pending.current.get(key) === changes) setWeeks(previous => ({ ...previous, [key]: { error } }));
    }).finally(() => {
      if (pending.current.get(key) === changes) pending.current.delete(key);
    });
  }, []);

  const refresh = useCallback(() => {
    preview.current = null;
    pending.current.clear();
    setWeeks({});
  }, []);

  const updateDocument = useCallback(doc => {
    preview.current = null;
    // A prefetch started before a write can still finish after it. Replay changes in order.
    for (const changes of pending.current.values()) changes.push(doc);
    setWeeks(previous => {
      let next = previous;
      for (const [key, entry] of Object.entries(previous)) {
        if (!entry.data || (key !== 'current' && entry === previous.current)) continue;
        const data = updateWeek(entry.data, doc);
        if (data === entry.data) continue;
        if (next === previous) next = { ...previous };
        next[key] = { data };
        if (key === 'current') next[data.weekStart] = next[key];
      }
      return next;
    });
  }, []);

  return useMemo(() => ({ weeks, load, refresh, updateDocument }), [weeks, load, refresh, updateDocument]);
}

export const Goals = memo(function Goals({ active, goalWeeks, actions }) {
  const { weeks, load } = goalWeeks;
  const [selectedWeek, setSelectedWeek] = useState(null);
  const jump = useRef(null);
  const days = useRef(new Map());
  const home = weeks.current?.data;
  const next = home ? moveDay(home.weekStart, 7) : null;
  const key = selectedWeek || 'current';
  const { data, error } = weeks[key] || {};
  const pending = !data && !error;
  const today = home?.today || data?.today;
  const start = data?.weekStart;
  const navigationStart = start || selectedWeek;
  const previousWeek = navigationStart && moveDay(navigationStart, -7);
  const followingWeek = navigationStart && moveDay(navigationStart, 13) && moveDay(navigationStart, 7);
  const week = start ? WEEKDAYS.map((_, index) => moveDay(start, index)) : [];
  const todayIndex = week.indexOf(today);
  const agenda = todayIndex > 0 ? [...week.slice(todayIndex), ...week.slice(0, todayIndex)] : week;
  const months = [...new Set(week.map(day => day.slice(0, 7)))];
  const groups = useMemo(() => {
    const result = new Map();
    for (const doc of data?.documents || []) {
      const { precision, value } = doc.targetTime;
      const key = precision === 'week' ? 'week' : value.slice(0, 10);
      if (!result.has(key)) result.set(key, []);
      result.get(key).push(doc);
    }
    return result;
  }, [data]);
  const weekly = groups.get('week') || [];

  useEffect(() => {
    if (!active) return;
    if (!weeks.current) load('current');
    if (next && !weeks[next]) load(next);
    if (selectedWeek && !weeks[selectedWeek]) load(selectedWeek);
  }, [active, load, next, selectedWeek, weeks]);

  function entries(documents) {
    return documents.map(doc => {
      const key = doc.id + (doc.eventKind || '');
      const card = <DocumentCard key={key} doc={doc} actions={actions} targetZone={data.timezone} />;
      if (doc.eventKind !== 'original') return card;
      return <details className="previous-ticket" key={key}>
        <summary>已改签 · 展开原票 {doc.targetTime.value.slice(11)}</summary>{card}
      </details>;
    });
  }

  function goTo(day) {
    const target = days.current.get(day);
    if (!target) return;
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: 'start' });
  }

  useEffect(() => {
    if (!active || pending || !data || !jump.current || !week.includes(today)) return;
    jump.current = null;
    goTo(today);
  }, [active, data, pending]);

  function changeWeek(day) {
    jump.current = null;
    setSelectedWeek(day === home?.weekStart ? null : day);
    window.scrollTo(0, 0);
  }

  function backToToday() {
    if (week.includes(today)) {
      goTo(today);
      return;
    }
    changeWeek(null);
    jump.current = true;
  }

  return <section aria-labelledby="goals-heading">
    <header className="page-heading">
      <h1 id="goals-heading">目标</h1>
      <button type="button" className="today-button" onClick={backToToday} disabled={!selectedWeek && pending}>回到今天</button>
    </header>
    <div className="card calendar">
      <div className="section-header">
        <Arrow direction="left" label="上一周" disabled={pending || !previousWeek} onClick={() => changeWeek(previousWeek)} />
        <h2 aria-live="polite">{data ? `${start.slice(0, 4)}年 ${shortDay(start)} – ${data.weekEnd.slice(0, 4) !== start.slice(0, 4) ? data.weekEnd.slice(0, 4) + '年 ' : ''}${shortDay(data.weekEnd)}` : '周历'}</h2>
        <Arrow direction="right" label="下一周" disabled={pending || !followingWeek} onClick={() => changeWeek(followingWeek)} />
      </div>
      {!!week.length && <nav className="week-grid" aria-label="本周日期">
        {week.map((day, index) => {
          const marked = groups.has(day);
          return <button key={day} type="button" className="calendar-day" aria-current={day === today ? 'date' : undefined}
            aria-label={`${day}${day === today ? '（今天）' : ''}${marked ? '，有目标' : ''}`} onClick={() => goTo(day)}>
            <span>周{WEEKDAYS[index]}</span><strong>{Number(day.slice(-2))}</strong><i className={marked ? 'has-goal' : ''} />
          </button>;
        })}
      </nav>}
    </div>
    {(error || (pending && !data)) && <ReadState error={error} retry={() => load(key)} />}
    {!!weekly.length && <section className="agenda-group">
      <h2>整周目标</h2>{entries(weekly)}
    </section>}
    {agenda.map(day => {
      const index = week.indexOf(day);
      const daily = groups.get(day) || [];
      return <section className={`agenda-group${daily.length ? '' : ' empty-day'}`} key={day}>
        <h2 id={`agenda-${day}`} className="agenda-date" tabIndex={-1} ref={node => {
          if (node) days.current.set(day, node);
          else days.current.delete(day);
        }}>
          <time dateTime={day}>{shortDay(day)}</time> <span>周{WEEKDAYS[index]}</span>
          {day === today && <span className="today-badge">今天</span>}
        </h2>
        {daily.length ? entries(daily) : <p className="no-goals">暂无目标</p>}
      </section>;
    })}
    {months.map(month => {
      const monthly = groups.get(month) || [];
      return !!monthly.length && <section className="agenda-group" key={month}>
        <h2>{month.slice(0, 4)} 年 {Number(month.slice(5))} 月目标</h2>{entries(monthly)}
      </section>;
    })}
  </section>;
});
