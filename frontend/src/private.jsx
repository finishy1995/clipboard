import { useEffect, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { formatShortTime, formatTime, randomKey } from './format.js';
import { DocumentContent, Modal, ReadState, useWorkspace } from './shared.jsx';

// Private views live only in memory and discard responses for stale queries.
export function useRead(path, revision = 0, payload = null) {
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState(null);
  const body = payload && JSON.stringify(payload);
  const key = JSON.stringify([path, revision, attempt, body]);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    const set = fields => { if (!controller.signal.aborted) setResult({ ...fields, key }); };
    const options = body ? { method: 'POST', json: JSON.parse(body) } : {};
    api(path, { ...options, signal: controller.signal }).then(data => set({ data })).catch(error => set({ error }));
    return () => controller.abort();
  }, [path, key, body]);
  const { data, error } = result?.key === key ? result : {};
  const retry = () => setAttempt(n => n + 1);
  return { data, error, pending: <ReadState error={error} retry={retry} />, retry };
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

function Original({ id, version, close }) {
  const path = documentPath(id);
  const { data, pending } = useRead(path);
  const previous = data && version && data.document.versionId !== version;
  const history = useRead(previous ? path + '/versions' : null);
  const doc = previous ? history.data?.versions.find(v => v.versionId === version) : data?.document;
  return <Modal title={previous ? '引用的历史版本' : '来源记录'} onClose={close}>
    {!data ? pending : previous && !history.data ? history.pending :
      doc ? <><p className="entry-meta">第 {doc.version} 版 · {formatTime(doc.capturedAt)}</p>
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
