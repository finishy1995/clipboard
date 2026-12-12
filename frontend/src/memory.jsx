import { useEffect, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { byteLength, formatTime, randomKey } from './format.js';
import { MAX_TEXT_BYTES } from './composer-draft.js';
import { Arrow, DocumentContent, Highlight, Modal, ReadState, useWorkspace } from './shared.jsx';

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const input = document.createElement('textarea');
    input.value = text;
    input.style.cssText = 'position:fixed;left:-10000px';
    document.body.append(input);
    input.select();
    try {
      if (!document.execCommand('copy')) throw new Error('无法复制，请手动选中文字');
    } finally {
      input.remove();
    }
  }
}

function History({ doc, close, changed }) {
  const { notify } = useWorkspace();
  const [versions, setVersions] = useState(null);
  const [error, setError] = useState(null);
  const [restoring, setRestoring] = useState(false);
  const [revision, setRevision] = useState(0);
  const attempt = useRef(null);
  const path = `${documentPath(doc.id)}/versions`;
  useEffect(() => {
    const controller = new AbortController();
    api(path, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setVersions(result.versions);
    }).catch(error => {
      if (!controller.signal.aborted) setError(error);
    });
    return () => controller.abort();
  }, [path, revision]);

  async function restore(version) {
    const current = versions.find(item => item.current);
    if (!current || !window.confirm(`用第 ${version.version} 版的文字生成一个新版本吗？现有版本都会保留。`)) return;
    const signature = `${current.versionId}:${version.versionId}`;
    if (attempt.current?.signature !== signature) attempt.current = { signature, key: randomKey() };
    setRestoring(true);
    try {
      const result = await api(`${path}/${encodeURIComponent(version.versionId)}/restore`, {
        method: 'POST', headers: { 'Idempotency-Key': attempt.current.key }, json: { baseVersionId: current.versionId },
      });
      changed();
      close();
      notify(result.document.versionId === current.versionId ? '与当前内容相同' : `已恢复第 ${version.version} 版的文字`);
    } catch (error) {
      notify(error.message, true);
      if (error.status === 409) setRevision(revision + 1);
    } finally {
      setRestoring(false);
    }
  }

  return <Modal title="历史版本" onClose={() => { if (!restoring) close(); }}>
    {error || !versions ? <ReadState error={error} retry={() => { setError(null); setRevision(revision + 1); }} /> :
      versions.map(version => <article className="card version" key={version.versionId}>
        <header className="entry-meta">
          <strong>第 {version.version} 版{version.current ? ' · 当前' : ''}</strong>
          <time dateTime={version.createdAt}>{formatTime(version.createdAt)}</time>
          {version.restoredFromVersion && <span>恢复自第 {version.restoredFromVersion} 版</span>}
        </header>
        <DocumentContent doc={version} />
        {!version.current && <button type="button" disabled={restoring} onClick={() => restore(version)}>恢复为此版本</button>}
      </article>)}
  </Modal>;
}

function Edit({ edit, setEdit, close, changed }) {
  const { notify } = useWorkspace();
  const [saving, setSaving] = useState(false);
  const attempt = useRef(null);
  const path = documentPath(edit.doc.id);
  const dirty = edit.text !== edit.doc.content;
  async function save() {
    if (saving) return;
    if (!dirty) { close(); return; }
    if (byteLength(edit.text) > MAX_TEXT_BYTES) { notify('文字不能超过 200 KB', true); return; }
    const baseVersionId = edit.doc.versionId;
    const signature = JSON.stringify([baseVersionId, edit.text]);
    if (attempt.current?.signature !== signature) attempt.current = { signature, key: randomKey() };
    setSaving(true);
    try {
      await api(`${path}/versions`, {
        method: 'POST', headers: { 'Idempotency-Key': attempt.current.key }, json: { baseVersionId, content: edit.text },
      });
      changed();
      close();
      notify('修改已保存');
    } catch (error) {
      if (error.status === 409) {
        try {
          const { document } = await api(path);
          setEdit({ ...edit, doc: document });
          changed();
          notify('已载入最新版本，保留了你输入的文字。请确认后再保存', true);
        } catch (refreshError) { notify(refreshError.message, true); }
      } else notify(error.message, true);
    } finally {
      setSaving(false);
    }
  }
  function dismiss() {
    if (!saving && (!dirty || window.confirm('放弃未保存的修改吗？'))) close();
  }
  return <Modal title="编辑记忆" onClose={dismiss}>
    <form onSubmit={event => { event.preventDefault(); save(); }}>
      <textarea aria-label="记忆文字" value={edit.text} readOnly={saving} rows={9} autoFocus
        onChange={event => setEdit({ ...edit, text: event.target.value })}
        onKeyDown={event => {
          if ((event.metaKey || event.ctrlKey) && event.key === 'Enter' && !event.nativeEvent.isComposing) {
            event.preventDefault();
            save();
          }
        }} />
      <div className="actions end">
        <button type="button" disabled={saving} onClick={dismiss}>取消</button>
        <button type="submit" className="primary" disabled={saving}>{saving ? '保存中…' : '保存修改'}</button>
      </div>
    </form>
  </Modal>;
}

export function Memory({ active, revision, changed, onEditing, onEditDirty }) {
  const { notify } = useWorkspace();
  const [section, setSection] = useState('all');
  const [input, setInput] = useState('');
  const [composing, setComposing] = useState(false);
  const [query, setQuery] = useState('');
  const [pageStack, setPageStack] = useState([null]);
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [editing, setEditing] = useState(null);
  const [history, setHistory] = useState(null);
  const [pinning, setPinning] = useState(null);
  const search = useRef();
  const before = pageStack[pageStack.length - 1];
  const requestKey = JSON.stringify([section, query, before]);
  const current = data?.key === requestKey ? data : null;

  useEffect(() => {
    if (!composing && input.trim() !== query) {
      const timer = setTimeout(() => {
        setQuery(input.trim());
        setPageStack([null]);
      }, 240);
      return () => clearTimeout(timer);
    }
  }, [input, composing, query]);
  useEffect(() => { onEditing(Boolean(editing || history || pinning)); }, [editing, history, pinning, onEditing]);
  useEffect(() => {
    onEditDirty(Boolean(editing && editing.text !== editing.doc.content));
  }, [editing, onEditDirty]);
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setError(null);
    setLoading(true);
    const params = new URLSearchParams({ section, q: query });
    if (section === 'pinned') params.set('order', 'revised');
    if (before) params.set('before', before);
    api(`/api/documents?${params}`, { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) setData({ ...data, key: requestKey });
    }).catch(error => {
      if (!controller.signal.aborted) setError(error);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [active, attempt, revision, requestKey]);

  function switchSection(section) {
    setSection(section);
    setPageStack([null]);
  }

  async function togglePin(doc) {
    if (pinning) return;
    setPinning(doc.id);
    try {
      await api(`${documentPath(doc.id)}/pin`, { method: 'PATCH', json: { pinned: !doc.pinned } });
      changed();
      notify(doc.pinned ? '已取消置顶' : '记忆已置顶');
    } catch (error) {
      notify(error.message, true);
    } finally {
      setPinning(null);
    }
  }

  function changePage(next) {
    setPageStack(next);
    window.scrollTo(0, 0);
  }

  return <section aria-labelledby="memory-heading">
    <header className="page-heading">
      <h1 id="memory-heading">记忆</h1>
      <div className="segments" role="group" aria-label="记忆视图">
        <button type="button" aria-pressed={section === 'all'} onClick={() => switchSection('all')}>全部</button>
        <button type="button" aria-pressed={section === 'pinned'} onClick={() => switchSection('pinned')}>置顶</button>
      </div>
    </header>
    <form role="search" className="search" onSubmit={event => {
      event.preventDefault();
      if (!composing) { setQuery(input.trim()); setPageStack([null]); }
    }}>
      <input type="search" ref={search} aria-label="搜索记忆" placeholder="搜索正文、附件和整理结果" maxLength={200}
        value={input} onCompositionStart={() => setComposing(true)} onCompositionEnd={() => setComposing(false)}
        onChange={event => setInput(event.target.value)} />
      {input && <button type="button" onClick={() => {
        setInput(''); setQuery(''); setPageStack([null]); search.current.focus();
      }}>清除</button>}
    </form>
    <div className="memory-list" aria-busy={loading}>
      {(error || !current || !current.documents.length) &&
        <ReadState error={error} retry={() => setAttempt(attempt + 1)}
          empty={current && !loading ? query ? '没有搜索结果' : section === 'pinned' ? '还没有置顶记忆' : '还没有记忆' : undefined} />}
      {current?.documents.map(doc => <article className="card entry" data-entry-id={doc.id} key={doc.id}>
        <header className="entry-meta">
          <time dateTime={doc.capturedAt}>{formatTime(doc.capturedAt)}</time>
          {doc.editedAt && <span>编辑于 {formatTime(doc.editedAt)}</span>}
          {doc.pinned && <span className="today-badge">已置顶</span>}
        </header>
        <DocumentContent doc={doc} query={query} />
        {!!doc.searchMatches?.length && <p className="search-matches">
          整理结果 <Highlight text={doc.searchMatches.join(' · ')} query={query} />
        </p>}
        <footer className="actions entry-actions">
          {doc.content && <button type="button" onClick={async () => {
            try { await copyText(doc.content); notify('已复制文字'); }
            catch (error) { notify(error.message, true); }
          }}>复制</button>}
          <button type="button" onClick={() => setEditing({ doc, text: doc.content })}>编辑</button>
          <button type="button" onClick={() => setHistory(doc)}>历史版本</button>
          <button type="button" aria-label={doc.pinned ? '取消置顶这条记忆' : '置顶这条记忆'}
            disabled={Boolean(pinning)} onClick={() => togglePin(doc)}>{doc.pinned ? '取消置顶' : '置顶'}</button>
        </footer>
      </article>)}
    </div>
    {(pageStack.length > 1 || current?.nextCursor) && <nav className="pager" aria-label="记忆翻页">
      <Arrow direction="left" label="上一页" disabled={loading || pageStack.length <= 1}
        onClick={() => changePage(pageStack.slice(0, -1))} />
      <span>第 {pageStack.length} 页</span>
      <Arrow direction="right" label="下一页" disabled={loading || !current?.nextCursor}
        onClick={() => changePage([...pageStack, current.nextCursor])} />
    </nav>}
    {active && editing && <Edit edit={editing} setEdit={setEditing} close={() => setEditing(null)} changed={changed} />}
    {active && history && <History doc={history} close={() => setHistory(null)} changed={changed} />}
  </section>;
}
