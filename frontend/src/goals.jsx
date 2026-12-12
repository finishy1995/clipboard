import { useEffect, useRef, useState } from 'react';
import { api } from './api.js';
import { moveDay, shortDay, WEEKDAYS } from './dates.js';
import { Arrow, DocumentContent, ReadState } from './shared.jsx';

function GoalEntries({ documents }) {
  return documents.map(doc => <article className="card goal-entry" key={doc.id}>
    {doc.targetTime.precision === 'hour' && <time className="hour">{doc.targetTime.value.slice(-2)}:00</time>}
    <DocumentContent doc={doc} />
  </article>);
}

export function Goals({ active, revision }) {
  const [selectedWeek, setSelectedWeek] = useState(null);
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [pending, setPending] = useState(true);
  const [retry, setRetry] = useState(0);
  const jump = useRef(null);
  const days = useRef(new Map());
  const today = data?.today;
  const start = data?.weekStart;
  const week = start ? WEEKDAYS.map((_, index) => moveDay(start, index)) : [];
  const documents = data?.documents || [];
  const months = [...new Set(week.map(day => day.slice(0, 7)))];
  const weekly = documents.filter(doc => doc.targetTime.precision === 'week');

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setError(null);
    setPending(true);
    const suffix = selectedWeek ? `?date=${encodeURIComponent(selectedWeek)}` : '';
    api('/api/target-timeline/week' + suffix, { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) setData(data);
    }).catch(error => {
      if (!controller.signal.aborted) setError(error);
    }).finally(() => {
      if (!controller.signal.aborted) setPending(false);
    });
    return () => controller.abort();
  }, [active, revision, retry, selectedWeek]);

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
    setSelectedWeek(day);
    if (day === selectedWeek) setRetry(retry + 1);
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
      <button type="button" onClick={backToToday} disabled={pending}>回到今天</button>
    </header>
    <div className="card calendar">
      <div className="section-header">
        <Arrow direction="left" label="上一周" disabled={!start || pending || !moveDay(start, -7)}
          onClick={() => changeWeek(moveDay(start, -7))} />
        <h2 aria-live="polite">{data ? `${start.slice(0, 4)}年 ${shortDay(start)} – ${data.weekEnd.slice(0, 4) !== start.slice(0, 4) ? data.weekEnd.slice(0, 4) + '年 ' : ''}${shortDay(data.weekEnd)}` : '周历'}</h2>
        <Arrow direction="right" label="下一周" disabled={!start || pending || !moveDay(start, 13)}
          onClick={() => changeWeek(moveDay(start, 7))} />
      </div>
      {!!week.length && <nav className="week-grid" aria-label="本周日期">
        {week.map((day, index) => {
          const marked = documents.some(({ targetTime }) => ['hour', 'day'].includes(targetTime.precision) && targetTime.value.startsWith(day));
          return <button key={day} type="button" className="calendar-day" aria-current={day === today ? 'date' : undefined}
            aria-label={`${day}${day === today ? '（今天）' : ''}${marked ? '，有目标' : ''}`} onClick={() => goTo(day)}>
            <span>周{WEEKDAYS[index]}</span><strong>{Number(day.slice(-2))}</strong><i className={marked ? 'has-goal' : ''} />
          </button>;
        })}
      </nav>}
    </div>
    {(error || (pending && !data)) && <ReadState error={error} retry={() => setRetry(retry + 1)} />}
    {!!weekly.length && <section className="agenda-group">
      <h2>整周目标</h2><GoalEntries documents={weekly} />
    </section>}
    {months.map(month => {
      const monthly = documents.filter(doc => doc.targetTime.precision === 'month' && doc.targetTime.value === month);
      return !!monthly.length && <section className="agenda-group" key={month}>
        <h2>{month.slice(0, 4)} 年 {Number(month.slice(5))} 月目标</h2><GoalEntries documents={monthly} />
      </section>;
    })}
    {week.map((day, index) => {
      const daily = documents.filter(({ targetTime }) => ['hour', 'day'].includes(targetTime.precision) && targetTime.value.startsWith(day));
      return <section className="agenda-group" key={day}>
        <h2 id={`agenda-${day}`} className="agenda-date" tabIndex={-1} ref={node => {
          if (node) days.current.set(day, node);
          else days.current.delete(day);
        }}>
          <time dateTime={day}>{shortDay(day)}</time> <span>周{WEEKDAYS[index]}</span>
          {day === today && <span className="today-badge">今天</span>}
        </h2>
        {daily.length ? <GoalEntries documents={daily} /> : <p className="no-goals">暂无目标</p>}
      </section>;
    })}
  </section>;
}
