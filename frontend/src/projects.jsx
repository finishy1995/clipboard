import { useState } from 'react';
import { formatTime } from './format.js';
import { targetLabel } from './goal-time.js';
import { Editor, Pages, Source, useRead, useWrite } from './private.jsx';
import { Icon, useWorkspace } from './shared.jsx';

const KINDS = { decision: '决定', progress: '进展', verification: '验证', paused: '暂缓' };
const ORIGINS = { manual: '手动', import: '导入', api: '接口', google_calendar: '日程' };
const projectPath = id => '/api/projects/' + encodeURIComponent(id);

function ProjectFields({ name, setName, terms, setTerms }) {
  return <>
    <label>项目名称<input required maxLength={80} value={name} onChange={e => setName(e.target.value)} placeholder="例如，差旅工具" /></label>
    <label>关联关键词<textarea rows="2" required value={terms} onChange={e => setTerms(e.target.value)}
      placeholder="例如，差旅 API，Travel API" /></label>
    <small>逗号或换行分隔，最多 12 个。命中任意一个词就会列为相关记录。</small>
  </>;
}

export function ProjectEditor({ record, project, close, saved }) {
  const list = useRead(record && !project ? '/api/projects' : null);
  const [chosen, setChosen] = useState('');
  const [name, setName] = useState('');
  const [terms, setTerms] = useState('');
  const [kind, setKind] = useState('decision');
  const [reason, setReason] = useState('');
  const [nextStep, setNextStep] = useState('');
  const [created, setCreated] = useState(null);
  const { notify } = useWorkspace();
  const { write, busy, error } = useWrite();
  const known = project || created;
  const options = list.data?.projects;
  const id = known?.id || chosen;
  const keywords = [...new Set(terms.split(/[,，\n]/).map(t => t.trim()).filter(Boolean))];
  const valid = id || (name.trim() && keywords.length > 0 && keywords.length <= 12 && keywords.every(k => k.length <= 80));
  const ready = !record || known || options;

  function submit() {
    if (!valid || !ready) return;
    if (!id) {
      write('/api/projects', { name: name.trim(), keywords }, result => {
        if (record) {
          setCreated(result.project);
          saved(result.project.id, true);
        } else {
          notify('项目已创建');
          saved(result.project.id);
        }
      });
      return;
    }
    write(projectPath(id) + '/entries', {
      documentId: record.documentId, versionId: record.versionId, kind, reason, nextStep,
    }, () => { notify('已添加到项目时间线'); saved(id); });
  }
  return <Editor title={record ? '加入项目' : '新建项目'} onClose={close} submit={submit} busy={busy} error={error}
    disabled={!valid || !ready} dirty={Boolean(reason || nextStep || (!created && (name || terms)))}
    label={id ? '保存标记' : record ? '创建并继续' : '创建项目'}>
    {record && <p className="private-quote">{record.excerpt || '附件记录'}</p>}
    {known ? <strong>{known.name}{created && ' · 项目已创建'}</strong> : record && !options ? list.pending :
      !!options?.length && <label>选择项目<select value={chosen} onChange={e => setChosen(e.target.value)}>
        <option value="">新建项目…</option>{options.map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
      </select></label>}
    {ready && !id && <ProjectFields {...{ name, setName, terms, setTerms }} />}
    {record && id && <>
      <label>记录类型<select value={kind} onChange={e => setKind(e.target.value)}>
        {Object.entries(KINDS).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
      </select></label>
      <label>原因或结果<textarea rows="3" value={reason} maxLength={1000}
        placeholder="为什么这样选？实际结果如何？" onChange={e => setReason(e.target.value)} /></label>
      <label>下一步<textarea rows="2" value={nextStep} maxLength={1000}
        placeholder="还需要验证什么？" onChange={e => setNextStep(e.target.value)} /></label>
      <small>标记将追加到项目时间线，并保留所引用的版本。</small>
    </>}
  </Editor>;
}

export function RecordLine({ item, mark, grouped = false }) {
  const calendar = item.source === 'google_calendar';
  const event = item.eventTime || item.targetTime;
  const time = calendar && event ? targetLabel(event) : item.capturedLocalAt?.slice(0, 16).replace('T', ' ');
  return <article className="review-line">
    <small>{ORIGINS[item.source] || '记录'} · {time}{!calendar && item.targetTime && '　目标 ' + targetLabel(item.targetTime)}</small>
    {item.eventText && <p className="event-hint">{item.eventText}</p>}
    {!grouped && <p>{item.excerpt || '附件记录'}</p>}
    <div className="actions"><Source item={item} />
      {mark && <button type="button" className="text-button" onClick={() => mark(item)}><Icon name="project" />加入项目</button>}
    </div>
  </article>;
}

export function Milestones({ entries, openProject }) {
  return <div className="milestones">{entries.map(e => <article key={e.id} className="review-line">
    <div className="actions">
      <span className={'milestone ' + e.kind}>{KINDS[e.kind]}</span>
      {openProject && <button type="button" className="text-button" onClick={() => openProject(e.projectId)}>{e.projectName}</button>}
      <small>{formatTime(e.createdAt)}</small>
    </div>
    <p>{e.sourceChanged ? '来源记录已有新版本' : e.record?.excerpt || '附件记录'}</p>
    {e.reason && <p><b>依据与结果</b>　{e.reason}</p>}
    {e.nextStep && <p className="next-step"><b>下一步</b>　{e.nextStep}</p>}
    <Source item={e} label={e.sourceChanged ? '查看引用版本' : '查看原文'} />
  </article>)}</div>;
}

export function LimitNotice({ data }) {
  return data.truncated ? <p className="warning">本次展示已达上限，部分内容未列出。</p> : null;
}

function Project({ id, revision, mark, back }) {
  const [stack, setStack] = useState([]);
  const cursor = stack.at(-1);
  const { data, pending } = useRead(projectPath(id) + (cursor ? '?before=' + encodeURIComponent(cursor) : ''), revision);
  return <>
    <button type="button" className="text-button" onClick={back}><Icon name="left" />全部项目</button>
    {!data ? pending : <>
      <div className="card">
        <h2>{data.project.name}</h2>
        <p className="review-tags">{data.project.keywords.map(word => <span key={word}>{word}</span>)}</p>
        <LimitNotice data={data} />
        <h3>项目时间线</h3>
        {data.entries.length ? <Milestones entries={data.entries} /> : <p className="muted">从相关记录或「回忆」中选择一条，留下决定与依据。</p>}
      </div>
      <div className="card">
        <h2>相关记录</h2><small>按关键词匹配，已标记的版本只在时间线中显示。</small>
        {!data.records.length && <p className="read-state">还没有匹配的记录</p>}
        {data.records.map(r => <RecordLine key={r.versionId} item={r} mark={item => mark(item, data.project)} />)}
        <Pages stack={stack} next={data.nextCursor} change={setStack} />
      </div>
    </>}
  </>;
}

export function Projects({ selected, select, revision, mark, create }) {
  const { data, pending } = useRead(selected ? null : '/api/projects', revision);
  if (selected) return <Project key={selected} id={selected} revision={revision} mark={mark} back={() => select(null)} />;
  return <div className="card">
    <header className="section-header"><h2>跟踪的项目</h2>
      <button type="button" className="primary" onClick={create}>新建项目</button></header>
    {!data ? pending : <>
      <LimitNotice data={data} />
      {!data.projects.length && <p className="read-state">选一件想持续跟进的事。用关键词汇集相关记录，再标出决定、进展、验证和暂缓的原因。</p>}
      {data.projects.map(p => <button key={p.id} type="button" className="project-link" onClick={() => select(p.id)}>
        <span><b>{p.name}</b><small>{p.keywords.join(' · ')}</small></span><Icon name="right" />
      </button>)}
    </>}
  </div>;
}
