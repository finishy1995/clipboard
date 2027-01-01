import { useEffect, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { DocumentContent, Icon, Modal, ReadState, useWorkspace } from './shared.jsx';

const labels = { note: '精简笔记', idea: '新点子', spec: '产品需求', code: '开发提示词', checklist: '行动清单', excerpt: '图文摘录' };
const pending = { queued: '等待整理', running: '正在整理…', retrying: '稍后自动重试', pending_sync: '已整理，等待同步长期记忆' };
const path = doc => documentPath(doc.id) + '/recommendations';

function useResult(doc, active) {
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer;
    async function load() {
      if (document.hidden || signal.aborted) return;
      try {
        const data = await api(path(doc), { signal });
        if (signal.aborted) return;
        if (data.versionId !== doc.versionId) {
          setResult({ state: 'stale', message: '记忆已更新，请刷新后查看当前版本。' });
          return;
        }
        setResult(data);
        setError(null);
        if (pending[data.state]) timer = setTimeout(load, data.state === 'pending_sync' ? 10000 :
          data.state === 'retrying' ? 5000 : 2000);
      } catch (error) {
        if (!signal.aborted) setError(error);
      }
    }
    const resume = () => { if (!document.hidden) setRevision(value => value + 1); };
    document.addEventListener('visibilitychange', resume);
    window.addEventListener('online', resume);
    load();
    return () => {
      clearTimeout(timer);
      controller.abort();
      document.removeEventListener('visibilitychange', resume);
      window.removeEventListener('online', resume);
    };
  }, [doc, active, revision]);
  return { result, error, reload: () => { setError(null); setRevision(value => value + 1); } };
}

export function RecentRecommendation({ doc, active, open, onReady }) {
  const { result, error } = useResult(doc, active);
  const state = result?.state;
  const refreshed = useRef(false);
  useEffect(() => {
    if (!refreshed.current && ['ready', 'unchanged'].includes(state)) {
      refreshed.current = true;
      onReady();
    }
  }, [state, onReady]);
  if (['stale', 'disabled', 'remembered'].includes(state)) return null;
  const label = error ? '查看整理状态' : state === 'ready' ? `查看 ${result.recommendations.length} 份推荐`
    : pending[state] || result?.message || '正在整理…';
  return <div className="recent-recommendation" aria-live="polite">
    <span className="muted">刚保存的记忆</span>
    <button type="button" className="text-button" onClick={() => open(doc)}><Icon name="sparkle" />{label}</button>
  </div>;
}

export function RecommendationDialog({ doc, close, changed }) {
  const { notify } = useWorkspace();
  const { result, error, reload } = useResult(doc, true);
  const [original, setOriginal] = useState(doc.files ? doc : null);
  const [selected, select] = useState(0);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState(null);
  const item = result?.recommendations?.[selected];
  const syncing = doc.manualProcessing === 'remember';

  useEffect(() => {
    if (doc.files) return;
    const controller = new AbortController();
    api(documentPath(doc.id), { signal: controller.signal }).then(({ document }) => {
      if (controller.signal.aborted) return;
      if (document.versionId === doc.versionId) setOriginal(document);
      else setFailure(new Error('原记录已更新，请刷新后重新查看。'));
    }).catch(error => { if (!controller.signal.aborted) setFailure(error); });
    return () => controller.abort();
  }, [doc]);

  async function submit(accept) {
    if (busy || (accept && (!original || !item))) return;
    setBusy(true);
    setFailure(null);
    try {
      const json = { baseVersionId: doc.versionId };
      if (accept) json.recommendationId = item.id;
      const data = await api(path(doc) + (accept ? '/accept' : '/retry'), {
        method: 'POST', json, headers: accept ? { 'Idempotency-Key': 'accept:' + item.id } : {},
      });
      if (accept) {
        changed(data.document);
        close();
        notify(`已采用推荐，保存为第 ${data.document.version} 版`);
      } else reload();
    } catch (error) {
      setFailure(error);
      if (error.status === 409) reload();
    } finally { setBusy(false); }
  }

  return <Modal title={syncing ? '记忆同步' : '整理推荐'} onClose={() => { if (!busy) close(); }} className="recommendations">
    {original && <details className="question-context">
      <summary>查看原记录 · 第 {original.version} 版</summary>
      <DocumentContent doc={original} />
    </details>}
    {!!result?.skippedImages && <p className="warning">有 {result.skippedImages} 张图片未能识别，采用前请核对原记录。</p>}
    {error || !result ? <ReadState error={error} retry={reload} /> :
      item ? <>
        <div role="group" aria-label="选择整理稿" className="segments">
          {result.recommendations.map((option, index) => <button type="button" key={option.id} disabled={busy}
            aria-pressed={selected === index} onClick={() => select(index)}>{labels[option.template]}</button>)}
        </div>
        <pre className="recommendation-preview">{item.content}</pre>
        <p className="muted">确认后，以上文字将成为新版本。原文可在历史版本中查看，所有附件保留。</p>
        <div className="actions end">
          <button type="button" disabled={busy} onClick={close}>保留原文</button>
          <button type="button" disabled={busy || !original} className="primary" onClick={() => submit(true)}>
            {busy ? '正在保存…' : '确认采用'}</button>
        </div>
      </> : <>
        <p role="status">{syncing && ['running', 'queued'].includes(result.state) ? '正在同步已确认的版本…'
          : pending[result.state] || result.message || (result.state === 'remembered' ? '记忆已同步。' : '暂无推荐')}</p>
        {result.state === 'failed' && <div className="actions end">
          <button type="button" disabled={busy} onClick={() => submit(false)}>重试</button>
        </div>}
      </>}
    {failure && <p role="alert" className="error">{failure.message}</p>}
  </Modal>;
}
