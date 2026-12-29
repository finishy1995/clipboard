import { useState } from 'react';
import { formatTime } from './format.js';
import { targetLabel } from './goal-time.js';
import { Editor, Pages, Source, useRead, useWrite } from './private.jsx';
import { Icon, useWorkspace } from './shared.jsx';

const kinds = { preference: '偏好', term: '术语', observation: '观察' };
const states = { pending: '待确认', confirmed: '已确认', disabled: '已停用' };
const pathFor = item => '/api/profile/' + encodeURIComponent(item.id);
const suffix = stack => stack.length ? '?before=' + encodeURIComponent(stack.at(-1)) : '';

function ProfileEditor({ item, close, saved }) {
  const initial = {
    kind: item?.kind || 'preference', value: item?.value || '', context: item?.context || '',
    term: item?.term || '', alias: item?.alias || '', scope: item?.scope || 'notes',
  };
  const [form, setForm] = useState(initial);
  const { busy, write, error } = useWrite();
  const dirty = Object.keys(initial).some(k => form[k] !== initial[k]);
  const term = form.kind === 'term';
  const field = key => ({ value: form[key], onChange: e => setForm({ ...form, [key]: e.target.value }) });
  function submit() {
    const payload = { ...form };
    if (item) {
      payload.revision = item.revision;
      if (form.kind === 'observation' && item.kind !== form.kind && item.status !== 'disabled') payload.status = 'pending';
    }
    write(item ? pathFor(item) : '/api/profile', payload, saved, item ? 'PATCH' : 'POST');
  }
  return <Editor title={item ? '纠正学习记录' : '新增学习记录'} onClose={close} submit={submit}
    error={error} busy={busy} dirty={dirty}>
    <label>类型<select {...field('kind')}>{Object.entries(kinds).map(([key, name]) =>
      <option key={key} value={key}>{name}</option>)}</select></label>
    <label>适用范围<input required maxLength={400} {...field('context')} placeholder="在哪种情境下使用？" /></label>
    <label>理解内容<textarea rows="3" maxLength={400} required {...field('value')}
      placeholder="写下你希望助手记住的含义或做法" /></label>
    {term && <>
      <label>短称<input {...field('term')} minLength={2} maxLength={40} required={!item || !!form.alias} placeholder="例如，ETA" /></label>
      <label>检索别名<input {...field('alias')} minLength={2} maxLength={100} required={!item || !!form.term} placeholder="例如，预计到达时间" /></label>
      <label>匹配位置<select {...field('scope')}><option value="notes">非日历正文</option>
        <option value="calendar">日历标题</option></select></label>
      <small>保存后可预览，确认选中的版本才会增加检索别名。请勿填写敏感信息。</small>
    </>}
    {form.kind === 'observation' && (!item || item.kind !== 'observation') &&
      <small>新观察需要你确认后才会提供给整理助手。</small>}
    {item?.appliedCount > 0 && <p className="warning">修改会撤销此项发布的 {item.appliedCount} 个检索关联，需要重新预览。</p>}
  </Editor>;
}

function CandidateList({ item, data, stack, setStack, complete }) {
  const [selected, setSelected] = useState([]);
  const { write, busy, error } = useWrite();
  const { notify } = useWorkspace();
  const rows = item ? data.candidates : data.changes;
  function submit() {
    const path = item ? pathFor(item) + '/apply' : '/api/events/apply';
    const payload = item ? { revision: item.revision, versionIds: selected } :
      { changes: rows.filter(r => selected.includes(r.versionId)) };
    write(path, payload, result => {
      notify('已应用 ' + result.applied + ' 条，跳过 ' + result.skipped + ' 条');
      complete();
    });
  }
  return <>
    <fieldset disabled={busy}>
      <div className="section-header">
        <b>{item ? '候选记录' : '已检查 ' + data.scanned + ' 项'} · 可选 {rows.length} 条</b>
        {!!rows.length && <button type="button" className="text-button" onClick={() =>
          setSelected(selected.length === rows.length ? [] : rows.map(r => r.versionId))}>
          {selected.length === rows.length ? '取消全选' : '全选本页'}</button>}
      </div>
      {!rows.length && <p className="read-state">本页没有待处理项{data.nextCursor && '，可继续查看下一页'}</p>}
      {rows.map(r => <div key={r.versionId} className="candidate">
        <label>
          <input type="checkbox" checked={selected.includes(r.versionId)} onChange={e =>
            setSelected(e.target.checked ? [...selected, r.versionId] : selected.filter(id => id !== r.versionId))} />
          <span>{item ? <><small>{formatTime(r.capturedAt)}</small>{r.excerpt}</> : <>
            <b>{r.label}</b>
            <small>原目标　{r.baseTargetTime ? targetLabel(r.baseTargetTime) : '无'}</small>
            <span>调整后　{targetLabel(r.targetTime)}</span>
            {r.planTime && <small>次日计划　{targetLabel(r.planTime)}</small>}
          </>}</span>
        </label>
        <Source item={r} />
      </div>)}
      {error}
      {!!rows.length && <div className="actions end">
        <button type="button" className="primary" onClick={submit} disabled={!selected.length}>
          {busy ? '正在应用…' : '确认应用'}（{selected.length}）</button>
      </div>}
      <Pages stack={stack} next={data.nextCursor} change={next => {
        if (!selected.length || window.confirm('翻页将取消本页勾选，继续吗？')) setStack(next);
      }} />
    </fieldset>
  </>;
}

function Preview({ item, revision, complete, cancel }) {
  const [stack, setStack] = useState([]);
  const { data, pending } = useRead(item ? pathFor(item) + '/preview' : '/api/events/preview' + suffix(stack),
    revision, item ? { revision: item.revision, before: stack.at(-1) } : null);
  return <div className="card">
    {item ? <>
      <button type="button" className="text-button" onClick={cancel}><Icon name="left" />返回个人画像</button>
      <h2>{item.term} → {item.alias}</h2>
      <p className="muted">仅匹配{item.scope === 'calendar' ? '日历标题' : '非日历正文'}，区分大小写。
        仅检索别名将出现在选中版本的搜索结果中，适用范围和回答保持私密。</p>
    </> : <>
      <h2>车票与日记</h2>
      <p className="muted">按页检查历史时间。为明确的发车时间补上分钟，将日记与次日计划分别显示。只调整选中的整理信息，保留记录原文。</p>
    </>}
    {data ? <CandidateList key={stack.join('/') + revision} {...{ item, data, stack, setStack, complete }} /> : pending}
  </div>;
}

function Item({ item, edit, preview, changed }) {
  const { write, busy, error } = useWrite();
  const { notify } = useWorkspace();
  const enabled = item.status === 'confirmed';
  const term = item.kind === 'term';
  function status(next) {
    if (next === 'disabled' && item.appliedCount &&
        !window.confirm('停用后将撤销此项发布的检索关联，保留原记录和已有整理。继续吗？')) return;
    write(pathFor(item), { revision: item.revision, status: next }, result => {
      notify(states[result.item.status]);
      changed();
    }, 'PATCH');
  }
  return <article className="card learning-item">
    <header className="entry-meta"><b>{kinds[item.kind]}</b><span className={'level ' + (enabled ? 'ok' : '')}>
      {states[item.status]}</span>
      <span>{item.confirmedAt ? '最近确认 ' + formatTime(item.confirmedAt) : '更新于 ' + formatTime(item.updatedAt)}</span>
    </header>
    <h2>{item.context}</h2>
    <p>{item.value}</p>
    {term && item.term && <p className="event-hint">{item.term} → {item.alias} · {item.scope === 'calendar' ? '日历标题' : '非日历正文'}
      {item.appliedCount > 0 && ' · 已关联 ' + item.appliedCount + ' 个版本'}</p>}
    {item.documentId ? <details><summary>查看学习依据</summary>
      <p className="muted">{item.question}</p><p>{item.sourceAnswer}</p><Source item={item} />
    </details> : <small>手动添加</small>}
    {error}
    <div className="actions">
      {term && enabled && <button type="button" disabled={busy}
        onClick={() => item.revision && item.term && item.alias ? preview(item) : edit(item)}>
        {item.revision && item.term && item.alias ? '预览旧记录' : '设置别名'}</button>}
      <button type="button" className="text-button" disabled={busy} onClick={() => edit(item)}>纠正</button>
      {!enabled && <button type="button" className="text-button" disabled={busy} onClick={() => status('confirmed')}>
        {item.status === 'disabled' ? '确认启用' : '确认'}</button>}
      {item.status !== 'disabled' && <button type="button" className="text-button" disabled={busy}
        onClick={() => status('disabled')}>停用</button>}
    </div>
  </article>;
}

function Profile({ revision, changed }) {
  const [stack, setStack] = useState([]);
  const [editor, setEditor] = useState(null);
  const [preview, setPreview] = useState(null);
  const { notify } = useWorkspace();
  const { data, pending } = useRead(preview ? null : '/api/profile' + suffix(stack), revision);
  if (preview) return <Preview item={preview} revision={revision} cancel={() => setPreview(null)}
    complete={() => { setPreview(null); changed(); }} />;
  return <>
    <div className="profile-intro">
      <p className="muted">整理助手仅使用已确认的内容。停用后保留来源和历史，后续整理不再使用此项。</p>
      <button className="primary" type="button" onClick={() => setEditor({})}>新增</button>
    </div>
    {!data ? pending : <>
      {!data.items.length && <p className="read-state">暂无学习记录。你可以添加偏好或回答整理问题。</p>}
      {data.items.map(item => <Item key={item.id} {...{ item, changed }} edit={setEditor} preview={setPreview} />)}
      <Pages stack={stack} next={data.nextCursor} change={setStack} />
    </>}
    {editor && <ProfileEditor item={editor.id ? editor : null} close={() => setEditor(null)}
      saved={() => { if (!editor.id) setStack([]); setEditor(null); changed(); notify('学习记录已保存'); }} />}
  </>;
}

export function Learning({ page, revision, changed, refreshGoals, back }) {
  const events = page === 'events';
  return <section className="insights settings">
    <header className="page-heading"><h1>{events ? '校正历史时间' : '个人画像与偏好'}</h1>
      <a {...back}><Icon name="left" />返回设置</a>
    </header>
    {events ? <Preview revision={revision} complete={() => { changed(); refreshGoals(); }} /> :
      <Profile revision={revision} changed={changed} />}
  </section>;
}
