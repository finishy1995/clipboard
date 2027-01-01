import { useCallback, useEffect, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { formatShortTime, formatTime, randomKey } from './format.js';
import { DocumentContent, Icon, Modal, ReadState, useWorkspace } from './shared.jsx';

// Private views live only in memory and discard responses for stale queries.
export function useRead(path, revision = 0, payload = null) {
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState(null);
  const body = payload && JSON.stringify(payload);
  const key = JSON.stringify([path, revision, attempt, body]);
  useEffect(() => {
    if (!path) { setResult(null); return; }
    const controller = new AbortController();
    const set = fields => { if (!controller.signal.aborted) setResult({ ...fields, key }); };
    const options = body ? { method: 'POST', json: JSON.parse(body) } : {};
    api(path, { ...options, signal: controller.signal }).then(data => set({ data })).catch(error => set({ error }));
    return () => controller.abort();
  }, [path, key, body]);
  const { data, error } = result?.key === key ? result : {};
  const retry = () => setAttempt(n => n + 1);
  const update = useCallback(change => setResult(previous => previous?.data ?
    { ...previous, data: change(previous.data) } : previous), []);
  return { data, error, update, pending: <ReadState error={error} retry={retry} />, retry };
}

export function useWrite() {
  const attempt = useRef(null);
  const lock = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function write(path, json, done, method = 'POST') {
    if (lock.current) return;
    const signature = JSON.stringify([path, json, method]);
    if (attempt.current?.signature !== signature) attempt.current = { signature, key: randomKey() };
    lock.current = true;
    setBusy(true);
    setError('');
    try {
      const result = await api(path, { method, json, headers: { 'Idempotency-Key': attempt.current.key } });
      attempt.current = null;
      done(result);
    } catch (err) {
      setError(err.message);
      return err;
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }
  return { busy, write, error: error && <p role="alert" className="error">{error}</p> };
}

export function Editor({ title, busy, dirty, onClose, submit, label = '保存', error, disabled, children }) {
  const { setFormOpen, formGuard } = useWorkspace();
  useEffect(() => {
    setFormOpen(true);
    return () => setFormOpen(false);
  }, [setFormOpen]);
  useEffect(() => {
    formGuard.current = { url: location.href, close };
    return () => { formGuard.current = null; };
  });
  function close() {
    if (busy || (dirty && !window.confirm('放弃未保存的输入吗？'))) return false;
    onClose();
    return true;
  }
  return <Modal title={title} onClose={close} className="private-editor">
    <form onSubmit={e => { e.preventDefault(); submit(); }}>
      <fieldset disabled={busy}>
        {children}
        {error}
        <div className="actions end">
          <button type="button" onClick={close}>取消</button>
          <button className="primary" disabled={disabled || busy}>{busy ? '正在保存…' : label}</button>
        </div>
      </fieldset>
    </form>
  </Modal>;
}

export const projectNames = doc => doc.projects ?? (doc.project ? [doc.project] : []);

export function Classification({ doc, close, saved }) {
  const { notify, changed } = useWorkspace();
  const initial = projectNames(doc);
  const [selected, setSelected] = useState(initial);
  const [name, setName] = useState('');
  const { data, pending } = useRead('/api/projects');
  const { busy, write, error } = useWrite();
  const options = [...new Set([...initial, ...selected, ...(data?.projects || []).map(p => p.name)])];
  const matches = options.filter(option => option.toLowerCase().includes(name.trim().toLowerCase()));
  const existing = options.find(option => option.toLowerCase() === name.trim().toLowerCase());
  const adding = [...new Set([...selected, existing || name.trim()])];
  const searching = name.trim() && !existing && matches.length > 0;
  const next = name.trim() && !searching ? adding : selected;
  const dirty = JSON.stringify(initial) !== JSON.stringify(next);
  function submit() {
    if (!dirty || searching) return;
    write('/api/copilot/projects', { versionId: doc.versionId, projects: next }, result => {
      close();
      saved?.(result);
      changed();
      notify(result.project ? '已调整项目归属' : '已取消归类');
    });
  }
  return <Editor title="调整项目归属" onClose={close} disabled={!dirty || searching} {...{ dirty, busy, error, submit }}>
    {doc.content && <p className="private-quote">{doc.content.slice(0, 140)}</p>}
    <label>项目名称
      <input maxLength={80} value={name} onChange={e => setName(e.target.value)} placeholder="搜索或输入新项目" />
    </label>
    {!data && pending}
    {name.trim() && !existing && <button type="button" className="text-button add-membership"
      onClick={() => { setSelected(adding); setName(''); }}>添加「{name.trim()}」</button>}
    {!!matches.length && <div className="project-choices">
      {matches.map(option => <label key={option}>
        <input type="checkbox" checked={selected.includes(option)} onChange={e => {
          setSelected(e.target.checked ? [...selected, option] : selected.filter(item => item !== option));
          setName('');
        }} />
        {option}
      </label>)}
    </div>}
    <small>{searching ? '请勾选已有项目或添加新项目。' : '可多选，取消全部勾选即可移出所有项目。保存后以你的选择为准。'}</small>
    <p className="project-selection">{next.length ? '将归入 ' + next.join('、') : '将取消归类'}</p>
  </Editor>;
}

function Original({ id, version, close }) {
  const [editing, setEditing] = useState(false);
  const path = documentPath(id);
  const { data, pending } = useRead(path);
  const previous = data && version && data.document.versionId !== version;
  const history = useRead(previous ? path + '/versions' : null);
  const doc = previous ? history.data?.versions.find(v => v.versionId === version) : data?.document;
  if (editing && doc && !previous) return <Classification doc={doc}
    close={() => setEditing(false)} saved={close} />;
  return <Modal title={previous ? '引用的历史版本' : '来源记录'} onClose={close}>
    {!data ? pending : previous && !history.data ? history.pending :
      doc ? <><p className="entry-meta">第 {doc.version} 版 · {formatTime(doc.capturedAt)}</p>
        {!previous && <button type="button" className="project-badge source-membership"
          onClick={() => setEditing(true)}>
          <Icon name="edit" />调整项目归属 · {projectNames(doc).join('、') || '未归类'}
        </button>}
        <DocumentContent doc={doc} /></> : <p role="alert">找不到引用的版本</p>}
  </Modal>;
}

export function Source({ item, label = '查看原文' }) {
  const [open, setOpen] = useState(false);
  if (!item.documentId) return null;
  return <>
    <button type="button" className="text-button" onClick={() => setOpen(true)}>{label}</button>
    {open && <Original id={item.documentId} version={item.versionId} close={() => setOpen(false)} />}
  </>;
}

export function Citations({ sources }) {
  if (!sources?.length) return null;
  return <details className="citations">
    <summary>查看 {sources.length} 条来源</summary>
    {sources.map((item, i) => <div className="citation" key={item.versionId}>
      <div className="section-header">
        <small>{i + 1} · {item.capturedAt ? formatShortTime(item.capturedAt) : '记录'}</small>
        <Source item={item} />
      </div>
      {item.excerpt && <p>{item.excerpt}</p>}
    </div>)}
  </details>;
}

export function Pages({ next, stack, change }) {
  if (!stack.length && !next) return null;
  function go(values) {
    change(values);
    window.scrollTo(0, 0);
  }
  return <nav className="pager" aria-label="结果翻页">
    <button type="button" disabled={!stack.length} onClick={() => go(stack.slice(0, -1))}>上一页</button>
    <span>第 {stack.length + 1} 页</span>
    <button type="button" disabled={!next} onClick={() => go([...stack, next])}>下一页</button>
  </nav>;
}
