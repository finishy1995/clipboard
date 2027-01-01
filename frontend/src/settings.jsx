import { useEffect, useState } from 'react';
import { api } from './api.js';
import { Icon, ReadState, useWorkspace } from './shared.jsx';
import { ModelUsage } from './model-usage.jsx';

export const TASKS = [
  { key: 'backup', label: '备份', checks: ['backup', 'backup-check'] },
  { key: 'analysis', label: 'AI 助理', checks: ['analysis', 'quota'] },
  { key: 'calendar', label: '日历同步', checks: ['calendar'] },
];
const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const frequencies = { daily: '每天', weekly: '每周', monthly: '每月' };

const providerPolicy = rows => rows.map(({ id, enabled, priority }) => ({ id, enabled, priority }));

function AskLimits({ form, change }) {
  function limit(key, label, min, max) {
    return <label className="task-row">
      <span>{label}<small>{min.toLocaleString('zh-CN')} – {max.toLocaleString('zh-CN')}</small></span>
      <input type="number" inputMode="numeric" aria-label={label} required min={min} max={max}
        value={form[key]} onChange={e => change({ [key]: e.target.value === '' ? '' : Number(e.target.value) })} />
    </label>;
  }
  return <section className="ask-limits" aria-label="单次提问预算">
    <strong>单次提问预算</strong>
    <small>简单问题直接回答。复杂问题可分轮查资料，最后留一次调用作答。</small>
    {limit('askMaxCalls', '模型调用上限', 1, 10)}
    {limit('askTokenBudget', 'Token 预算', 16000, 256000)}
    <small>切换服务也计次。输入和输出合计，发送前保守估算。只影响助理问答。</small>
  </section>;
}

function ProviderSettings({ form, change }) {
  const providers = form.providers;
  const enabled = providers.filter(p => p.enabled);
  const primary = Math.min(...enabled.map(p => p.priority));
  const peers = enabled.filter(p => p.priority === primary);
  const update = (id, fields) => change({ providers: providers.map(p => p.id === id ? { ...p, ...fields } : p) });
  return <section className="provider-settings" aria-label="模型服务">
    <label className="task-row"><strong>多活</strong>
      <input type="checkbox" role="switch" aria-label="启用多活" checked={form.multiActive}
        onChange={event => change({ multiActive: event.target.checked })} />
    </label>
    <small>优先使用数字小的服务。{form.multiActive ? '同优先级轮流调用。' : '同优先级按列表顺序调用。'}遇到故障时自动切换。</small>
    {form.workspace && <p className="muted">已配置 AAE 工作区，以下设置仅适用于服务器直接调用的图片识别。</p>}
    {providers.length ? <>
      <div className="provider-columns"><span>模型服务</span><span>优先级</span></div>
      {providers.map(item => {
        const name = item.id === 'openai' ? 'OpenAI' : item.id;
        const first = peers[0]?.id === item.id;
        const shared = form.multiActive && peers.length > 1 && item.priority === primary;
        return <div key={item.id} className="provider-row">
          <label>
            <input type="checkbox" aria-label={'启用 ' + name} checked={item.enabled}
              onChange={event => update(item.id, { enabled: event.target.checked })} />
            <span><strong>{name}</strong>
              <span className={'provider-role' + (item.enabled && (shared || first) ? ' primary-role' : '')}>
                {!item.enabled ? '未启用' : shared ? '多活' : first ? '主用' : '备用'}
              </span>
              <small>{item.model} · {item.vision ? '图文' : '仅文字'}</small>
            </span>
          </label>
          <input aria-label={name + ' 优先级'} type="number" inputMode="numeric" min="1" max="99" step="1"
            required value={item.priority}
            onChange={event => update(item.id, { priority: event.target.value === '' ? '' : Number(event.target.value) })} />
        </div>;
      })}
      {!enabled.length ? <small className="error">请至少启用一个模型服务。</small> :
        !enabled.some(p => p.vision) ? <small className="error">没有启用图文模型，含图片的整理任务将无法完成。</small> :
          <small>启用的服务可能收到笔记、图片、画像和对话。仅勾选你信任的服务。</small>}
    </> : <small>请先在服务器 memory.env 配置模型服务。</small>}
  </section>;
}

function TaskForm({ task, value, saved, onDirty }) {
  const { notify } = useWorkspace();
  const [form, setForm] = useState(value);
  const [patterns, setPatterns] = useState(value.excludePatterns?.join('\n') || '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const calendar = task === 'calendar';
  const assistant = task === 'analysis';
  const backup = task === 'backup';
  const change = patch => setForm({ ...form, ...patch });
  const patch = {};
  for (const key of ['schedule', 'weeklySchedule', 'weeklyWeekday', 'checkFrequency', 'checkWeekday', 'paused',
    'multiActive', 'askMaxCalls', 'askTokenBudget']) {
    if (form[key] !== value[key]) patch[key] = form[key];
  }
  if (assistant && JSON.stringify(form.providers) !== JSON.stringify(value.providers)) {
    patch.providers = providerPolicy(form.providers);
  }
  const noProvider = assistant && form.providers?.length > 0 && !form.providers.some(p => p.enabled);
  if (calendar && patterns !== value.excludePatterns.join('\n')) {
    patch.excludePatterns = patterns.split('\n').map(line => line.trim()).filter(Boolean);
  }
  const dirty = Boolean(Object.keys(patch).length);
  useEffect(() => {
    onDirty(dirty);
    return () => onDirty(false);
  }, [dirty, onDirty]);

  async function save(event) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const next = await api('/api/tasks/' + task, { method: 'PATCH', json: patch });
      setForm(next);
      setPatterns(next.excludePatterns?.join('\n') || '');
      saved(next);
      notify('设置已保存');
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return <form className="card task-form" onSubmit={save}>
    <fieldset disabled={busy}>
      <label className="task-row">
        {calendar ? '启用日历同步' : '始终开启'}
        <input type="checkbox" role="switch" checked={!form.paused} disabled={!calendar}
          onChange={event => change({ paused: !event.target.checked })} />
      </label>
      {calendar && !value.configured && <small>服务器尚未配置 Google 日历凭据，配置后才能同步。</small>}
      <label className="task-row">每日执行时间
        <input type="time" required value={form.schedule} onChange={event => change({ schedule: event.target.value })} />
      </label>
      {assistant && <>
        <label className="task-row">每周整理日
          <select value={form.weeklyWeekday} onChange={event => change({ weeklyWeekday: Number(event.target.value) })}>
            {weekdays.map((day, i) => <option key={i} value={i}>{day}</option>)}
          </select>
        </label>
        <label className="task-row">每周执行时间
          <input type="time" required value={form.weeklySchedule}
            onChange={event => change({ weeklySchedule: event.target.value })} />
        </label>
        <small>每天整理昨天的记录，每周回顾上周一至周日。{!value.configured && '每周整理需配置内置助理。'}</small>
      </>}
      <small>服务器时区 · {value.timezone}</small>
      {assistant && form.providers && <ProviderSettings form={form} change={change} />}
      {assistant && !form.workspace && form.askMaxCalls != null && <AskLimits form={form} change={change} />}
      {backup && <>
        <label className="task-row">完整性检查
          <select value={form.checkFrequency} onChange={event => change({ checkFrequency: event.target.value })}>
            {Object.entries(frequencies).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </label>
        <label className="task-row">{form.checkFrequency === 'weekly' ? '检查日' : '每月抽查日'}
          <select value={form.checkWeekday} onChange={event => change({ checkWeekday: Number(event.target.value) })}>
            {weekdays.map((day, i) => <option key={i} value={i}>{day}</option>)}
          </select>
        </label>
        <small>检查在备份后执行。每月第一个{weekdays[form.checkWeekday]}会抽查备份数据。
          {form.checkFrequency === 'monthly' && '每月只在这一天检查。'}</small>
      </>}
      {calendar && <label className="pattern-field">排除的日历
        <textarea rows="4" spellCheck="false" value={patterns} placeholder={'例如：^节假日$\n生日'}
          onChange={event => setPatterns(event.target.value)} />
        <small>按日历名称匹配，每行一条正则表达式。已导入的记录会保留。</small>
      </label>}
      {error && <p role="alert" className="error">{error}</p>}
      <div className="actions end"><button className="primary" disabled={!dirty || busy || noProvider}>{busy ? '保存中…' : '保存设置'}</button></div>
    </fieldset>
  </form>;
}

export function Settings({ task, navigate, pageUrl, onDirty }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(null);
    api('/api/tasks', { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) setData(result);
    }).catch(err => { if (!controller.signal.aborted) setError(err); });
    return () => controller.abort();
  }, [attempt]);
  const link = page => ({ href: pageUrl(page), onClick: event => navigate(event, page) });
  return <section className="settings">
    <header className="page-heading">
      <h1>{task?.label || '设置'}</h1>
      {task && <a {...link('settings')}><Icon name="left" />返回设置</a>}
    </header>
    {error || !data ? <ReadState error={error} retry={() => setAttempt(attempt + 1)} /> :
      task ? <TaskForm key={task.key} task={task.key} value={data[task.key]} onDirty={onDirty}
        saved={next => setData({ ...data, [task.key]: next })} /> :
        <div className="card task-list">
          <h2>后台任务</h2>
          {TASKS.map(({ key, label }) => {
            const item = data[key];
            const state = key !== 'calendar' ? '始终开启' : item.paused ? '已关闭' : item.configured ? '已开启' : '未配置';
            return <a key={key} {...link('settings-' + key)}>
              <span><strong>{label}</strong><small>每天 {item.schedule}
                {key === 'analysis' && ' · ' + weekdays[item.weeklyWeekday] + ' ' + item.weeklySchedule}
                {key === 'backup' && ' · ' + frequencies[item.checkFrequency] + '检查'}</small></span>
              <small>{state}</small><Icon name="right" />
            </a>;
          })}
        </div>}
    {task?.key === 'analysis' && <ModelUsage />}
    {!task && <div className="card task-list personal-settings">
      <h2>记忆与理解</h2>
      <a {...link('review')}><span><strong>回顾</strong><small>查看周报、月报和项目时间线</small></span><Icon name="right" /></a>
      <a {...link('profile')}><span><strong>个人画像与偏好</strong><small>核对学习依据，给旧记录补充检索别名</small></span><Icon name="right" /></a>
      <a {...link('events')}><span><strong>校正历史时间</strong><small>预览车票分钟、日记日期与次日计划</small></span><Icon name="right" /></a>
    </div>}
  </section>;
}
