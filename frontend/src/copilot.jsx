import { useEffect, useRef, useState } from 'react';
import { moveDay, shortDay } from './dates.js';
import { formatShortTime } from './format.js';
import { Citations, useRead, useWrite } from './private.jsx';
import { ProjectProfiles } from './project-profile.jsx';
import { Icon, Modal, useWorkspace } from './shared.jsx';

const sections = { tasks: '事项', projects: '项目', day: '每天', week: '每周' };
const statuses = { open: '待处理', waiting: '等待中', paused: '暂缓', done: '已完成', cancelled: '已取消' };

function Task({ item, update, busy }) {
  const done = item.status === 'done';
  return <article className="assistant-row assistant-task">
    <label className="check-task">
      <input type="checkbox" checked={done} disabled={busy}
        aria-label={(done ? '重新打开' : '完成') + item.title}
        onChange={() => update(item, done ? 'open' : 'done')} />
    </label>
    <div>
      <div className="section-header">
        <h3>{item.title}</h3>
        <select aria-label={item.title + '的状态'} value={item.status} disabled={busy}
          onChange={e => update(item, e.target.value)}>
          {Object.entries(statuses).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
        </select>
      </div>
      {item.project && <small>{item.project}</small>}
      {item.reason && <p>{item.reason}</p>}
      <Citations sources={item.sources} />
    </div>
  </article>;
}

function Tasks({ tasks, saved }) {
  const { busy, write, error } = useWrite();
  const active = [], inactive = [];
  for (const item of tasks) (['open', 'waiting'].includes(item.status) ? active : inactive).push(item);
  const update = (item, status) => write('/api/copilot/tasks/' + encodeURIComponent(item.id), { status }, saved);
  const row = item => <Task key={item.id} {...{ item, update, busy }} />;
  return <>
    {error}
    {active.length ? active.map(row) : <p className="read-state">暂时没有要跟进的事</p>}
    {!!inactive.length && <details className="past-tasks">
      <summary>暂缓、已完成和已取消</summary>
      {inactive.map(row)}
    </details>}
  </>;
}

function Suggestions({ items }) {
  if (!items?.length) return null;
  return <ol className="suggestions">{items.map((item, i) => <li key={i}>{item}</li>)}</ol>;
}

function Overview({ data, section, setSection, profileLink }) {
  const { notify } = useWorkspace();
  const [tasks, setTasks] = useState(data.tasks);
  const [projects, setProjects] = useState(data.projects);
  useEffect(() => setTasks(data.tasks), [data.tasks]);
  useEffect(() => setProjects(data.projects), [data.projects]);
  const reviews = data.reviews.filter(row => row.kind === section);
  function saved({ task }) {
    setTasks(list => list.map(row => row.id === task.id ? task : row));
    notify('已改为“' + statuses[task.status] + '”');
  }
  return <section className="card assistant-overview">
    <div className="segments" role="group" aria-label="助理整理">
      {Object.entries(sections).map(([value, text]) => <button type="button" key={value}
        aria-pressed={section === value} onClick={() => setSection(value)}>{text}</button>)}
    </div>
    {section === 'tasks' ? <Tasks tasks={tasks} saved={saved} /> :
      section === 'projects' ? <ProjectProfiles projects={projects}
        changed={project => setProjects(list => list.map(row => row.id === project.id ? project : row))} /> :
        reviews.length ? reviews.map(row => (
          <article key={row.kind + row.date} className="assistant-row">
            <h3>{row.date}{section === 'week' && ' 至 ' + moveDay(row.date, 6)}</h3>
            <p>{row.summary}</p>
            <Suggestions items={row.suggestions} />
            {section === 'week' && !!row.profileChanges?.length &&
              <section className="profile-changes" aria-label="本周画像变化">
                <h3>对你的新认识</h3>
                {row.profileChanges.map(item => <div key={item.id}>
                  <p><small>{item.context}</small>{item.value}</p>
                  <Citations sources={item.sources} />
                </div>)}
                <a {...profileLink}>查看或纠正画像<Icon name="right" /></a>
              </section>}
            <Citations sources={row.sources} />
          </article>
        )) : <p className="read-state">还没有{section === 'day' ? '每日' : '每周'}整理</p>}
  </section>;
}

function Threads({ messages, select, close }) {
  const threads = new Map(messages.map(row => [row.threadId, row]));
  return <Modal title="最近对话" onClose={close} className="assistant-threads">
    <small>每轮对话只保留 24 小时，服务重启后清空。明确保存的画像修改会保留。</small>
    {[...threads.values()].sort((a, b) => b.createdAt.localeCompare(a.createdAt)).map(row =>
      <button type="button" key={row.threadId} className="project-link" onClick={() => select(row.threadId)}>
        <span>{row.question}<small>{formatShortTime(row.createdAt)}</small></span>
        <Icon name="right" />
      </button>)}
  </Modal>;
}

function ProfileChanges({ changes, profileLink }) {
  if (!changes?.length) return null;
  return <section className="profile-changes" aria-label="个人画像变更">
    {changes.map(change => <p key={change.id}>
      <small>{change.action === 'disable' ? '已停用' : '已更新'} · {change.context}</small>
      {change.value}
    </p>)}
    <a {...profileLink}>查看个人画像<Icon name="right" /></a>
  </section>;
}

const toolLabels = { read_notes: '笔记', read_projects: '项目', read_tasks: '事项', read_schedule: '日程' };

function Retrieval({ info }) {
  if (!info) return null;
  const tools = info.tools.map(key => toolLabels[key]).filter(Boolean);
  return <small className="retrieval">
    {tools.length > 0 && '查阅' + tools.join('、') + ' · '}
    {info.searchRounds > 0 && '补查 ' + info.searchRounds + ' 轮 · '}
    模型调用 {info.calls} 次
  </small>;
}

export function Copilot({ active, revision, onDirty, profileLink }) {
  const { data, pending, update, retry } = useRead(active ? '/api/copilot' : null, revision);
  const [section, setSection] = useState('tasks');
  const { busy, write, error } = useWrite();
  const [input, setInput] = useState('');
  const [threadId, setThreadId] = useState(null);
  const [history, setHistory] = useState(false);
  const editor = useRef();
  const latest = useRef();

  useEffect(() => { onDirty(Boolean(busy || input)); }, [busy, input, onDirty]);
  useEffect(() => {
    if (!active) setHistory(false);
  }, [active]);
  useEffect(() => {
    if (active && data && threadId) latest.current?.scrollIntoView({ block: 'start' });
  }, [active, threadId, data]);
  useEffect(() => {
    if (!data) return;
    if (!data.messages.length) setHistory(false);
    if (!busy && threadId && !data.messages.some(row => row.threadId === threadId)) setThreadId(null);
    if (!data.messages.length) return;
    const expiry = row => Date.parse(row.expiresAt) || Date.parse(row.createdAt) + 86400000;
    const expire = () => {
      const now = Date.now();
      if (data.messages.some(row => expiry(row) <= now)) {
        update(old => ({ ...old, messages: old.messages.filter(row => expiry(row) > now) }));
      }
    };
    const timer = setTimeout(expire, Math.max(0, Math.min(...data.messages.map(expiry)) - Date.now()) + 10);
    document.addEventListener('visibilitychange', expire);
    return () => { clearTimeout(timer); document.removeEventListener('visibilitychange', expire); };
  }, [data, busy, threadId, update]);

  if (!data) return pending;
  const messages = data.messages;
  const turns = messages.filter(row => row.threadId === threadId);
  const digest = data.reviews.find(row => row.kind === 'day' && row.suggestions?.length);

  function ask(text) {
    const question = text.trim();
    if (!question || busy || !data.enabled) return;
    setInput(question);
    write('/api/copilot/ask', { question, ...(threadId ? { threadId } : {}) }, ({ message }) => {
      update(old => ({ ...old, messages: [...old.messages.filter(row => row.id !== message.id), message].slice(-60) }));
      setThreadId(message.threadId);
      setInput('');
    }).then(failure => {
      if (failure?.status === 404 && threadId) { setThreadId(null); retry(); }
    });
  }

  return <><section className="assistant" aria-labelledby="assistant-heading">
    <header className="page-heading">
      <h1 id="assistant-heading">助理</h1>
      <div className="actions">
        {!!messages.length && <button type="button" className="text-button" disabled={busy}
          onClick={() => setHistory(true)}><Icon name="history" />最近对话</button>}
        {threadId && <button type="button" disabled={busy} onClick={() => {
          setThreadId(null);
          window.scrollTo(0, 0);
        }}>新对话</button>}
      </div>
    </header>
    {data.message && <p role="status" className="assistant-message">{data.message}</p>}
    {!!turns.length && <div role="log" aria-label="当前对话">
      {turns.map((row, i) => <article className="assistant-turn" key={row.id}
        ref={i === turns.length - 1 ? latest : null}>
        <p className="asked">{row.question}</p>
        <div className="card">
          <pre>{row.answer}</pre>
          <ProfileChanges changes={row.profileChanges} profileLink={profileLink} />
          <Citations sources={row.sources} />
          <Retrieval info={row.retrieval} />
        </div>
      </article>)}
    </div>}
    {data.enabled && <form className="card assistant-input" onSubmit={e => { e.preventDefault(); ask(input); }}>
      <textarea ref={editor} rows={2} maxLength={2000} value={input} readOnly={busy}
        aria-label="问助理" placeholder={turns.length ? '继续追问，或直接告诉我哪里需要更正…' : '找笔记、问下一步，或直接更正我的理解…'}
        onChange={e => setInput(e.target.value)} onKeyDown={e => {
          if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.nativeEvent.isComposing) {
            e.preventDefault();
            ask(input);
          }
        }} />
      <div className="actions">
        {!input && !turns.length && <>
          <button className="text-button" type="button" onClick={() => {
            setInput('帮我找一下');
            editor.current.focus();
          }}><Icon name="search" />找笔记</button>
          <button className="text-button" type="button" onClick={() => ask('今天先做什么？')}>今天先做什么？</button>
        </>}
        {busy && <small role="status">正在查找和整理…</small>}
        <button className="primary" aria-label="发送" disabled={busy || !input.trim()}><Icon name="send" />发送</button>
      </div>
      {error}
    </form>}
    {!threadId && digest && <section className="card assistant-recommendation">
      <header className="section-header">
        <h2>行动建议</h2><small>来自 {shortDay(digest.date)} 的整理</small>
      </header>
      <Suggestions items={digest.suggestions} />
      <Citations sources={digest.sources} />
    </section>}
    {history && <Threads messages={messages} close={() => setHistory(false)}
      select={id => { setHistory(false); setThreadId(id); }} />}
  </section>
    <Overview {...{ data, section, setSection, profileLink }} />
  </>;
}
