import { useState } from 'react';
import { moveDay } from './dates.js';
import { Arrow, Icon } from './shared.jsx';
import { useRead } from './private.jsx';
import { LimitNotice, Milestones, ProjectEditor, Projects, RecordLine } from './projects.jsx';

const views = { week: '周报', month: '月报', projects: '项目' };
const sources = { manual: '手动', calendar: '日程', import: '导入', api: '接口' };

function Digest({ period, date, setDate, revision, mark, openProject }) {
  const path = '/api/reviews?period=' + period + (date ? '&date=' + date : '');
  const { data, pending, error } = useRead(path, revision);
  if (!data) return <>{pending}{error && date && <button type="button" onClick={() => setDate('')}>回到今天</button>}</>;
  const { start, end, today, counts, entries, records, calendar, topics } = data;
  const week = period === 'week';
  const prev = moveDay(start, -1);
  const next = moveDay(end, 1);
  const current = start <= today && today <= end;
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  const highlights = records.filter(r => r.pinned);
  const rest = records.filter(r => !r.pinned);

  return <>
    <div className="card digest">
      <header className="section-header">
        <Arrow direction="left" label={week ? '前一周' : '前一月'} disabled={!prev} onClick={() => setDate(prev)} />
        <h2>{week ? <><time dateTime={start}>{start}</time> 至{' '}
          <time dateTime={end}>{end.slice(start.slice(0, 4) === end.slice(0, 4) ? 5 : 0)}</time></> :
          start.slice(0, 4) + ' 年 ' + Number(start.slice(5, 7)) + ' 月'}</h2>
        <Arrow direction="right" label={week ? '后一周' : '后一月'} disabled={!next} onClick={() => setDate(next)} />
      </header>
      <div className="digest-jump"><input aria-label="跳至日期" type="date" value={date || today}
        min="0001-01-01" max="9999-12-31" onChange={e => setDate(e.target.value)} />
        <button type="button" className="text-button" disabled={current} onClick={() => setDate('')}>{week ? '本周' : '本月'}</button>
      </div>
      <dl className="digest-counts">{Object.entries(sources).map(([key, name]) =>
        <div key={key}><dt>{name}</dt><dd>{counts[key]}</dd></div>)}</dl>
      {total > 0 && <div className="digest-bars" aria-hidden="true">{Object.keys(sources).map(key =>
        counts[key] > 0 && <i key={key} className={key + '-bar'} style={{ flex: counts[key] }} />)}</div>}
      {data.summary && <p className="digest-summary">{data.summary}</p>}
      <small>按 {data.timezone} 自动汇总。记录按写入时间，日程按安排时间，项目按标记时间。</small>
      <LimitNotice data={data} />
      {!!topics.length && <p className="review-tags">{topics.map(t => <span key={t.tag}>{t.tag} · {t.count}</span>)}</p>}
    </div>
    {entries.length > 0 && <div className="card">
      <h2>项目动态</h2><Milestones entries={entries} openProject={openProject} />
    </div>}
    <div className="card">
      <h2>记忆摘录</h2>
      {!records.length && <p className="read-state">这段时间没有写入记录</p>}
      {!!highlights.length && <h3>置顶</h3>}
      {highlights.map(item => <RecordLine key={item.versionId} item={item} mark={mark} />)}
      {!!highlights.length && !!rest.length && <h3>其他记录</h3>}
      {rest.slice(0, 6).map(item => <RecordLine key={item.versionId} item={item} mark={mark} />)}
      {rest.length > 6 && <details><summary>其余 {rest.length - 6} 条记录</summary>
        {rest.slice(6).map(item => <RecordLine key={item.versionId} item={item} mark={mark} />)}</details>}
    </div>
    {!!calendar.length && <div className="card">
      <h2>日历安排</h2><small>同名日程已归组，出席和结果以实际记录为准。</small>
      {calendar.map(group => <details key={group.records[0].versionId} className="calendar-group">
        <summary>{group.title} · {group.count} 次</summary>
        {group.records.map(item => <RecordLine key={item.versionId} item={item} mark={mark} grouped />)}
      </details>)}
    </div>}
  </>;
}

export function Review({ revision, changed, back }) {
  const [view, setView] = useState('week');
  const [date, setDate] = useState('');
  const [selected, select] = useState(null);
  const [editor, setEditor] = useState(null);
  const mark = (record, project) => setEditor({ record, project });
  function openProject(id) {
    select(id);
    setView('projects');
    window.scrollTo(0, 0);
  }
  return <section className="insights settings">
    <header className="page-heading">
      <h1>回顾</h1>
      <a {...back}><Icon name="left" />返回设置</a>
    </header>
    <div className="segments review-views" role="group" aria-label="回顾视图">
        {Object.entries(views).map(([key, label]) => <button key={key} type="button"
          aria-pressed={view === key} onClick={() => setView(key)}>{label}</button>)}
    </div>
    {view === 'projects' ? <Projects {...{ selected, select, revision, mark }} create={() => setEditor({})} /> :
      <Digest key={view + date} period={view} {...{ date, setDate, revision, mark, openProject }} />}
    {editor && <ProjectEditor {...editor} close={() => setEditor(null)} saved={(id, keepOpen) => {
      changed();
      if (!keepOpen) {
        setEditor(null);
        if (!editor.record || view === 'projects') openProject(id);
      }
    }} />}
  </section>;
}
