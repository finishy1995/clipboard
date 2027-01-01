import { useState } from 'react';
import { formatShortTime, formatTime } from './format.js';
import { targetLabel } from './goal-time.js';
import { Citations, Editor, Pages, Source, useRead, useWrite } from './private.jsx';
import { Icon, useWorkspace } from './shared.jsx';

const kinds = { preference: '偏好', term: '术语', observation: '观察' };
const topics = { identity: '身份', goal: '目标', work: '工作', life: '生活', preference: '偏好',
  focus: '近期关注', term: '术语', other: '其他' };
const defaultTopic = { preference: 'preference', term: 'term', observation: 'other' };
const origins = { owner: '手动填写', chat: '对话更正', answer: '你的回答', note: '笔记',
  day: '每日整理', week: '每周整理', legacy: '早期记录' };
const basisLabels = { explicit: '本人陈述', recent: '近期观察', inferred: '跨周归纳' };
const pathFor = item => '/api/profile/' + encodeURIComponent(item.id);
const suffix = stack => stack.length ? '?before=' + encodeURIComponent(stack.at(-1)) : '';

function ProfileEditor({ item, close, saved }) {
  const kind = item?.kind || 'preference';
  const initial = {
    kind, topic: item?.topic || defaultTopic[kind], value: item?.value || '', context: item?.context || '',
    term: item?.term || '', alias: item?.alias || '', scope: item?.scope || 'notes',
  };
  const [form, setForm] = useState(initial);
  const { busy, write, error } = useWrite();
  const dirty = Object.keys(initial).some(k => form[k] !== initial[k]);
  const term = form.kind === 'term';
  const field = key => ({ value: form[key], onChange: e => setForm({ ...form, [key]: e.target.value }) });
  function submit() {
    const payload = { ...form };
    if (item) payload.revision = item.revision;
    write(item ? pathFor(item) : '/api/profile', payload, saved, item ? 'PATCH' : 'POST');
  }
  return <Editor title={item ? '纠正个人画像' : '新增画像内容'} onClose={close} submit={submit}
    error={error} busy={busy} dirty={dirty}>
    <div className="learning-fields">
      <label>类型<select value={form.kind} onChange={event => {
        const kind = event.target.value;
        setForm({ ...form, kind, topic: form.topic === defaultTopic[form.kind] ? defaultTopic[kind] : form.topic });
      }}>{Object.entries(kinds).map(([key, name]) =>
        <option key={key} value={key}>{name}</option>)}</select></label>
      <label>主题<select {...field('topic')}>{Object.entries(topics).map(([key, name]) =>
        <option key={key} value={key}>{name}</option>)}</select></label>
    </div>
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
    <small>保存后，自动整理不会覆盖你指定的内容。</small>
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

function Evidence({ item }) {
  const origin = item.origin || (item.question || item.sourceAnswer ? 'answer' : 'legacy');
  const legacySource = !item.sources && item.documentId;
  const history = item.history || [];
  const hasEvidence = item.statement || item.question || item.sourceAnswer || item.sources?.length || legacySource;
  return <details className="learning-evidence">
    <summary>{origins[origin]} · 查看依据{history.length > 0 && '与历史'}</summary>
    {item.basis && <p className="muted">
      {basisLabels[item.basis]} · {item.evidenceCount} 条依据<br />
      首次观察于 {formatTime(item.firstObservedAt)}<br />
      最近观察于 {formatTime(item.lastObservedAt)}
      {item.validUntil && <><br />参考至 {formatTime(item.validUntil)}</>}
    </p>}
    {item.statement && <p><small>你的原话</small>{item.statement}</p>}
    {item.question && <p><small>助理提问</small>{item.question}</p>}
    {item.sourceAnswer && <p><small>你的回答</small>{item.sourceAnswer}</p>}
    <Citations sources={item.sources} />
    {legacySource && <Source item={item} />}
    {!hasEvidence && <p className="muted">这条记录没有保留原始依据。</p>}
    {!!history.length && <>
      <h3>修改前的内容</h3>
      {history.map((row, i) => <div className="learning-version" key={i}>
        <small>{origins[row.origin] || origins.legacy}{row.updatedAt && ' · ' + formatTime(row.updatedAt)}</small>
        {row.context && row.context !== item.context && <small>{row.context}</small>}
        <p>{row.value}</p>
      </div>)}
    </>}
  </details>;
}

function Item({ item, edit, preview, changed }) {
  const { write, busy, error } = useWrite();
  const { notify } = useWorkspace();
  const enabled = item.status !== 'disabled';
  const expired = item.validUntil && Date.parse(item.validUntil) <= Date.now();
  const term = item.kind === 'term';
  function status(next) {
    if (next === 'disabled' && item.appliedCount &&
        !window.confirm('停用后将撤销此项发布的检索关联，保留原记录和已有整理。继续吗？')) return;
    write(pathFor(item), { revision: item.revision, status: next }, result => {
      notify(result.item.status === 'disabled' ? '已停用' : '已恢复使用');
      changed();
    }, 'PATCH');
  }
  return <article className="card learning-item">
    <header className="entry-meta">
      <b>{topics[item.topic] || kinds[item.kind]}</b>
      <span className={'level ' + (enabled && !expired ? 'ok' : '')}>{!enabled ? '已停用' : expired ? '待复核' : '生效中'}</span>
      {item.protected && <span className="pin-badge"><Icon name="pin" />已固定</span>}
      {item.updatedAt && <time dateTime={item.updatedAt} title={formatTime(item.updatedAt)}>{formatShortTime(item.updatedAt)}</time>}
    </header>
    <h2>{item.context}</h2>
    <p>{item.value}</p>
    {term && item.term && <p className="event-hint">{item.term} → {item.alias} · {item.scope === 'calendar' ? '日历标题' : '非日历正文'}
      {item.appliedCount > 0 && ' · 已关联 ' + item.appliedCount + ' 个版本'}</p>}
    <Evidence item={item} />
    {error}
    <div className="actions">
      {term && enabled && <button type="button" disabled={busy}
        onClick={() => item.revision && item.term && item.alias ? preview(item) : edit(item)}>
        {item.revision && item.term && item.alias ? '预览旧记录' : '设置别名'}</button>}
      <button type="button" className="text-button" disabled={busy} onClick={() => edit(item)}>纠正</button>
      <button type="button" className="text-button" disabled={busy}
        onClick={() => status(enabled ? 'disabled' : 'confirmed')}>{enabled ? '停用' : '恢复使用'}</button>
    </div>
  </article>;
}

function Profile({ revision, changed, chatLink }) {
  const [stack, setStack] = useState([]);
  const [editor, setEditor] = useState(null);
  const [preview, setPreview] = useState(null);
  const { notify } = useWorkspace();
  const { data, pending } = useRead(preview ? null : '/api/profile' + suffix(stack), revision);
  if (preview) return <Preview item={preview} revision={revision} cancel={() => setPreview(null)}
    complete={() => { setPreview(null); changed(); }} />;
  return <>
    <div className="profile-intro">
      <p className="muted">助理自动更新画像，保留你指定的内容。你也可以<a {...chatLink}>直接告诉助理</a>“以后请先说结论”。</p>
      <button className="primary" type="button" onClick={() => setEditor({})}>新增</button>
    </div>
    {!data ? pending : <>
      {!data.items.length && <p className="read-state">从笔记、回答和对话中了解的内容会出现在这里。</p>}
      {data.items.map(item => <Item key={item.id} {...{ item, changed }} edit={setEditor} preview={setPreview} />)}
      <Pages stack={stack} next={data.nextCursor} change={setStack} />
    </>}
    {editor && <ProfileEditor item={editor.id ? editor : null} close={() => setEditor(null)}
      saved={() => { if (!editor.id) setStack([]); setEditor(null); changed(); notify('个人画像已保存'); }} />}
  </>;
}

export function Learning({ page, revision, changed, refreshGoals, back, chatLink }) {
  const events = page === 'events';
  return <section className="insights settings">
    <header className="page-heading"><h1>{events ? '校正历史时间' : '个人画像与偏好'}</h1>
      <a {...back}><Icon name="left" />返回设置</a>
    </header>
    {events ? <Preview revision={revision} complete={() => { changed(); refreshGoals(); }} /> :
      <Profile revision={revision} changed={changed} chatLink={chatLink} />}
  </section>;
}
