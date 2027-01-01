import { useState } from 'react';
import { Citations, Editor, useRead, useWrite } from './private.jsx';
import { Icon, Modal, useWorkspace } from './shared.jsx';

const statuses = { active: '进行中', paused: '已暂停', archived: '已归档' };
const fields = {
  description: '一句话简介', aliases: '别名', status: '项目状态', details: '详情与边界', summary: '近期进展',
};

function ProjectEditor({ project, path, saved, cancel, reload, previous }) {
  const { busy, write, error } = useWrite();
  const [draft, setDraft] = useState({ ...project, aliases: project.aliases.join('\n') });
  const [unlock, setUnlock] = useState([]);
  const aliases = [...new Set(draft.aliases.split('\n').map(t => t.trim()).filter(Boolean))];
  const invalidAliases = aliases.length > 12 || aliases.some(t => [...t].length > 80);
  const invalid = invalidAliases || !draft.description.trim();
  const changes = {};
  for (const key of Object.keys(fields)) {
    const value = key === 'aliases' ? aliases : draft[key].trim();
    if (JSON.stringify(value) !== JSON.stringify(project[key])) changes[key] = value;
  }
  const dirty = !!(Object.keys(changes).length || unlock.length);

  function submit() {
    if (!dirty || invalid) return;
    const patch = { revision: project.revision, ...changes };
    if (unlock.length) patch.unlock = unlock;
    write(path, patch, saved, 'PATCH');
  }

  function field(key) {
    const label = fields[key];
    const releasing = unlock.includes(key);
    const props = { id: 'profile-' + key, value: draft[key], disabled: releasing,
      onChange: e => setDraft({ ...draft, [key]: e.target.value }) };
    return <div className="profile-field" key={key}>
      <div className="section-header">
        <label htmlFor={props.id}>{label}</label>
        {key in changes ? <small>保存后固定</small> : project.lockedFields.includes(key) &&
          <button type="button" className="text-button" aria-pressed={releasing}
            aria-label={label + (releasing ? '撤销交还' : '交还 AI')}
            onClick={() => setUnlock(releasing ? unlock.filter(k => k !== key) : [...unlock, key])}>
            {releasing ? '交还 AI · 撤销' : '已固定 · 交还 AI'}
          </button>}
      </div>
      {key === 'status' ? <select {...props}>
        {Object.entries(statuses).map(([value, text]) => <option key={value} value={value}>{text}</option>)}
      </select> : key === 'description' ? <input {...props} maxLength={160} required /> :
        <textarea {...props} rows={key === 'aliases' ? 2 : 4}
          maxLength={{ details: 4000, summary: 2000 }[key]} />}
      {key === 'description' && !draft.description.trim() && <small className="error" role="alert">请填写一句话简介</small>}
      {key === 'aliases' && <small className={invalidAliases ? 'error' : ''} role={invalidAliases ? 'alert' : undefined}>
        每行一个，最多 12 个，每个不超过 80 字。
      </small>}
    </div>;
  }

  return <Editor title={'修改档案 · ' + project.name} onClose={cancel} busy={busy}
    submit={submit} dirty={dirty} disabled={!dirty || invalid} label="保存档案"
    error={error && <div>{error}<button type="button" className="text-button"
      onClick={() => reload({ changes, unlock })}>重新加载档案</button></div>}>
    <small>只固定你改过的内容。交还 AI 后，助理可以继续更新该项。</small>
    {previous && <details className="profile-previous">
      <summary>已加载新版，查看刚才未保存的修改</summary>
      {Object.entries(previous.changes).map(([key, value]) =>
        <p key={key}>{fields[key]}　{display(key, value) || '清空'}</p>)}
      {previous.unlock.map(key => <p key={key}>{fields[key]}　交还 AI</p>)}
    </details>}
    {Object.keys(fields).map(field)}
  </Editor>;
}

function display(key, value) {
  if (key === 'aliases') return value.join('、');
  return key === 'status' ? statuses[value] : value;
}

function Profile({ item, close, saved }) {
  const path = '/api/copilot/projects/' + encodeURIComponent(item.id);
  const { data, pending, retry } = useRead(path);
  const [editing, setEditing] = useState(false);
  const [previous, setPrevious] = useState(null);
  const project = data?.project;
  if (editing && project) return <ProjectEditor {...{ project, path, saved, previous }}
    cancel={() => { setEditing(false); setPrevious(null); }}
    reload={draft => { setPrevious(draft); retry(); }} />;
  return <Modal title={'项目档案 · ' + item.name} onClose={close} className="project-profile">
    {!project ? pending : <>
      <div className="section-header">
        <span>{statuses[project.status]}{project.lockedFields.includes('status') && <small> · 已固定</small>}</span>
        <button type="button" onClick={() => setEditing(true)}><Icon name="edit" />修改档案</button>
      </div>
      {['description', 'aliases', 'details', 'summary'].map(key =>
        <section key={key}>
          <h3>{fields[key]}{project.lockedFields.includes(key) && <small> · 已固定</small>}</h3>
          <p>{display(key, project[key]) || <small>暂无</small>}</p>
        </section>)}
      <Citations sources={project.sources} />
    </>}
  </Modal>;
}

export function ProjectProfiles({ projects, changed }) {
  const [item, setItem] = useState(null);
  const { notify } = useWorkspace();
  if (!projects.length) return <p className="read-state">助理归类的项目会出现在这里</p>;
  function saved({ project }) {
    changed(project);
    setItem(null);
    notify('项目档案已保存');
  }
  return <>
    {projects.map(project => <article key={project.id} className="assistant-row assistant-project">
      <div className="section-header">
        <h3>{project.name}</h3>
        <button type="button" className="text-button" aria-label={'查看' + project.name + '的档案'}
          onClick={() => setItem(project)}>查看档案<Icon name="right" /></button>
      </div>
      <small>{statuses[project.status]}{project.description && ' · ' + project.description}</small>
      {project.summary && <p className="project-progress">{project.summary}</p>}
      <Citations sources={project.sources} />
    </article>)}
    {item && <Profile item={item} close={() => setItem(null)} saved={saved} />}
  </>;
}
