import { useEffect, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { MAX_TEXT_BYTES } from './composer-draft.js';
import { byteLength } from './format.js';
import { DocumentContent, Icon, Modal, ReadState, useWorkspace } from './shared.jsx';

const labels = { note: '精简笔记', idea: '新点子', spec: '产品需求', code: '开发提示词', checklist: '行动清单', excerpt: '图文摘录' };
const pending = { queued: '等待整理', running: '正在整理…', retrying: '稍后自动重试' };
const path = doc => documentPath(doc.id) + '/recommendations';

export function canReview(doc) {
  return doc.manualProcessing === 'recommend' &&
    ['queued', 'running', 'retrying', 'ready', 'failed'].includes(doc.recommendationState ?? 'queued');
}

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
        if (pending[data.state]) timer = setTimeout(load, data.state === 'retrying' ? 5000 : 2000);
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
    if (!refreshed.current && ['ready', 'unchanged', 'skipped'].includes(state)) {
      refreshed.current = true;
      onReady();
    }
  }, [state, onReady]);
  if (['stale', 'disabled', 'rejected', 'pending_sync', 'remembered'].includes(state)) return null;
  const label = error ? '查看整理状态' : state === 'ready' ? `查看 ${result.recommendations.length} 份推荐`
    : pending[state] || result?.message || '正在整理…';
  return <div className="recent-recommendation" aria-live="polite">
    <span className="muted">刚保存的记忆</span>
    {['unchanged', 'skipped'].includes(state) ? <small>{label}</small> :
      <button type="button" className="text-button" onClick={() => open(doc)}><Icon name="sparkle" />{label}</button>}
  </div>;
}

export function RecommendationDialog({ doc, close, decided, onDirty }) {
  const { notify } = useWorkspace();
  const [edits, setEdits] = useState({});
  const dirty = Object.keys(edits).length > 0;
  // Keep the draft visible across reconnects. The server checks the base version on submit.
  const { result, error, reload } = useResult(doc, !dirty);
  const [original, setOriginal] = useState(doc.files ? doc : null);
  const [selected, select] = useState(0);
  const [submitting, setSubmitting] = useState('');
  const busy = Boolean(submitting);
  const [failure, setFailure] = useState(null);
  const item = result?.recommendations?.[selected];
  const content = item ? edits[item.id] ?? item.content : '';
  const invalid = !content.trim() ? '整理稿不能为空' : byteLength(content) > MAX_TEXT_BYTES
    ? '整理稿不能超过 200 KB' : content === original?.content ? '与原文相同，请选择「保留原文」' : '';

  useEffect(() => {
    if (!dirty) return;
    onDirty(true);
    return () => onDirty(false);
  }, [dirty, onDirty]);

  function edit(text) {
    const next = { ...edits };
    if (text === item.content) delete next[item.id];
    else next[item.id] = text;
    setEdits(next);
  }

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

  async function submit(action) {
    const accept = action === 'accept';
    if (busy || (accept && (!original || !item || invalid))) return;
    setSubmitting(action);
    setFailure(null);
    try {
      const json = { baseVersionId: doc.versionId };
      if (accept) {
        json.recommendationId = item.id;
        if (content !== item.content) json.editedContent = content;
      }
      const data = await api(path(doc) + '/' + action, {
        method: 'POST', json, headers: accept ? { 'Idempotency-Key': 'accept:' + item.id } : {},
      });
      if (action === 'retry') { reload(); return; }
      decided(data.document);
      notify(accept ? `已采用推荐，保存为第 ${data.document.version} 版` : '已保留原文');
    } catch (error) {
      setFailure(error);
      if (error.status === 409 && !dirty) reload();
    } finally { setSubmitting(''); }
  }

  function dismiss() {
    if (busy || (dirty && !window.confirm('放弃对整理稿的修改吗？'))) return;
    if (failure?.status === 409 || ['rejected', 'unchanged', 'skipped', 'stale'].includes(result?.state)) decided();
    else close();
  }

  return <Modal title="整理推荐" onClose={dismiss} className="recommendations">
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
        <label className="recommendation-editor">
          <span>整理稿{content === item.content ? ' · 可直接编辑' : ' · 已修改'}</span>
          <textarea key={item.id} aria-label="整理稿正文" rows={6} readOnly={busy} value={content}
            aria-invalid={Boolean(invalid)} onChange={event => edit(event.target.value)} />
        </label>
        {invalid && <p role="alert" className="error">{invalid}</p>}
        <p className="muted">采用后将保存框内文字，原文和附件保留。选「保留原文」会结束本次推荐。</p>
        <div className="actions end">
          <button type="button" disabled={busy} onClick={() => submit('reject')}>
            {submitting === 'reject' ? '正在保存…' : '保留原文'}</button>
          <button type="button" disabled={busy || !original || Boolean(invalid)} className="primary" onClick={() => submit('accept')}>
            {submitting === 'accept' ? '正在保存…' : '确认采用'}</button>
        </div>
      </> : <>
        <p role="status">{pending[result.state] || result.message || '暂无推荐'}</p>
        {result.state === 'failed' && <div className="actions end">
          <button type="button" disabled={busy} onClick={() => submit('retry')}>重试</button>
        </div>}
      </>}
    {failure && <p role="alert" className="error">{failure.message}</p>}
  </Modal>;
}
