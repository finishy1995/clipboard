import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { byteLength, formatShortTime, formatTime, randomKey } from './format.js';
import { MAX_TEXT_BYTES } from './composer-draft.js';
import { Postpone } from './postpone.jsx';
import { Editor, useRead, useWrite } from './private.jsx';
import { ProjectEditor } from './projects.jsx';
import { RecommendationDialog } from './recommendations.jsx';
import { DocumentContent, Highlight, Icon, Modal, ReadState, useWorkspace } from './shared.jsx';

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
      changed(result.document);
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
      const { document } = await api(`${path}/versions`, {
        method: 'POST', headers: { 'Idempotency-Key': attempt.current.key }, json: { baseVersionId, content: edit.text },
      });
      changed(document);
      close();
      notify('修改已保存');
    } catch (error) {
      if (error.status === 409) {
        try {
          const { document } = await api(path);
          setEdit({ ...edit, doc: document });
          changed(document);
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

function Classification({ doc, close, saved }) {
  const [project, setProject] = useState(doc.project);
  const dirty = project.trim() !== doc.project;
  const { data } = useRead('/api/copilot');
  const { busy, write, error } = useWrite();
  return <Editor title="调整项目归属" onClose={close} disabled={!dirty} {...{ dirty, busy, error }}
    submit={() => write('/api/copilot/projects', { versionId: doc.versionId, project: project.trim() }, saved)}>
    {doc.content && <p className="private-quote">{doc.content.slice(0, 140)}</p>}
    <label>项目名称
      <input list="assistant-projects" maxLength={80} value={project} onChange={e => setProject(e.target.value)}
        placeholder="输入或选择项目" />
    </label>
    <datalist id="assistant-projects">
      {data?.projects.map(item => <option key={item.name} value={item.name} />)}
    </datalist>
    <small>助理会采用你的选择。留空可取消这条记忆的归类。</small>
  </Editor>;
}

export const DocumentCard = memo(function DocumentCard({ doc, query, actions, targetZone }) {
  const { notify } = useWorkspace();
  const target = Boolean(targetZone);
  const { edit, history, pinning, togglePin } = actions;
  return <article className={`card entry${target ? ' goal-entry' : ''}${doc.pinned ? ' pinned' : ''}`} data-entry-id={doc.id}>
    <header className="entry-meta">
      {target && doc.targetTime.precision === 'minute' && <time className="hour">{doc.targetTime.value.slice(11)}</time>}
      {target && doc.targetTime.precision === 'hour' && <time className="hour">{doc.targetTime.value.slice(-2)}:00</time>}
      <time dateTime={doc.capturedAt} title={formatTime(doc.capturedAt)}>{formatShortTime(doc.capturedAt)}</time>
      {doc.editedAt && <span title={formatTime(doc.editedAt)}>编辑于 {formatShortTime(doc.editedAt)}</span>}
      {doc.pinned && <span className="pin-badge"><Icon name="pin" />已置顶</span>}
      {!target && typeof doc.project === 'string' && <button type="button" className="project-badge"
        title="调整项目归属" onClick={() => actions.classify(doc)}>
        {doc.project || '未归类'}<Icon name="edit" /></button>}
    </header>
    {target && doc.eventText && <p className="event-hint">{doc.eventText}</p>}
    {target && doc.eventKind === 'plan' ? <details><summary>查看原日记</summary><DocumentContent doc={doc} /></details> :
      <DocumentContent doc={doc} query={query} />}
    {!!doc.searchMatches?.length && <p className="search-matches">
      <strong>整理结果</strong> <Highlight text={doc.searchMatches.join(' · ')} query={query} />
    </p>}
    <footer className="actions entry-actions">
      {target && !['diary', 'plan', 'original'].includes(doc.eventKind) &&
        <button type="button" disabled={Boolean(pinning)} onClick={() => actions.postpone({ doc, timezone: targetZone })}>
        <Icon name="postpone" />延期</button>}
      {doc.content && <button type="button" onClick={async () => {
        try { await copyText(doc.content); notify('已复制文字'); }
        catch (error) { notify(error.message, true); }
      }}><Icon name="copy" />复制</button>}
      <button type="button" onClick={() => edit(doc)}><Icon name="edit" />编辑</button>
      {doc.manualProcessing && <button type="button" onClick={() => actions.recommendations(doc)}>
        <Icon name="sparkle" />{doc.manualProcessing === 'remember' ? '记忆同步' : '整理推荐'}</button>}
      {!target && <button type="button" onClick={() => actions.mark({ documentId: doc.id, versionId: doc.versionId,
        excerpt: doc.content.slice(0, 140) })}><Icon name="project" />加入项目</button>}
      {doc.version > 1 && <button type="button" onClick={() => history(doc)}><Icon name="history" />历史版本</button>}
      <button type="button" className={doc.pinned ? 'active' : ''} aria-label={doc.pinned ? '取消置顶这条记忆' : '置顶这条记忆'}
        disabled={Boolean(pinning)} onClick={() => togglePin(doc)}><Icon name="pin" />{doc.pinned ? '取消置顶' : '置顶'}</button>
    </footer>
  </article>;
});

export function useDocumentActions({ changed: invalidateMemory, notify, onEditing, onEditDirty, goalWeeks }) {
  const [editing, setEditing] = useState(null);
  const [postponing, setPostponing] = useState(null);
  const [history, setHistory] = useState(null);
  const [recommendations, setRecommendations] = useState(null);
  const [pinning, setPinning] = useState(null);
  const [mark, setMark] = useState(null);
  const [classifying, setClassifying] = useState(null);
  const { updateDocument, refresh } = goalWeeks;
  const changed = useCallback(doc => {
    // Editing either side of a rebooking can change a different card's event state.
    if (Object.values(goalWeeks.weeks).some(w => w.data?.documents.some(row =>
      row.eventRelatedId === doc.id && row.versionId !== doc.versionId))) refresh();
    else updateDocument(doc);
    invalidateMemory();
  }, [goalWeeks.weeks, refresh, updateDocument, invalidateMemory]);
  useEffect(() => {
    onEditing(Boolean(editing || history || pinning || postponing || recommendations));
  }, [editing, history, pinning, postponing, recommendations, onEditing]);
  useEffect(() => {
    onEditDirty(Boolean(editing && editing.text !== editing.doc.content));
  }, [editing, onEditDirty]);

  const togglePin = useCallback(async doc => {
    if (pinning) return;
    setPinning(doc.id);
    try {
      const { document } = await api(`${documentPath(doc.id)}/pin`, { method: 'PATCH', json: { pinned: !doc.pinned } });
      updateDocument(document);
      invalidateMemory();
      notify(doc.pinned ? '已取消置顶' : '记忆已置顶');
    } catch (error) {
      notify(error.message, true);
    } finally {
      setPinning(null);
    }
  }, [pinning, updateDocument, invalidateMemory, notify]);

  const actions = useMemo(() => ({
    edit: doc => setEditing({ doc, text: doc.content }),
    postpone: setPostponing,
    mark: setMark,
    classify: setClassifying,
    history: setHistory,
    recommendations: setRecommendations,
    pinning,
    togglePin,
  }), [pinning, togglePin]);
  return {
    actions,
    reviewing: Boolean(recommendations),
    dialogs: <>
      {classifying && <Classification doc={classifying} close={() => setClassifying(null)}
        saved={({ project }) => {
          setClassifying(null);
          invalidateMemory();
          notify(project ? '已调整项目归属' : '已取消归类');
        }} />}
      {recommendations && <RecommendationDialog key={recommendations.versionId} doc={recommendations}
        close={() => setRecommendations(null)} changed={changed} />}
      {mark && <ProjectEditor record={mark} close={() => setMark(null)}
        saved={(id, keepOpen) => { if (!keepOpen) setMark(null); }} />}
      {postponing && <Postpone {...postponing} close={() => setPostponing(null)}
        updateDocument={updateDocument} refresh={refresh} />}
      {editing && <Edit edit={editing} setEdit={setEditing} close={() => setEditing(null)} changed={changed} />}
      {history && <History doc={history} close={() => setHistory(null)} changed={changed} />}
    </>,
  };
}
