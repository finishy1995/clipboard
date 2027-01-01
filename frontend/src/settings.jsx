import { useEffect, useState } from 'react';
import { api } from './api.js';
import { Icon, ReadState, useWorkspace } from './shared.jsx';
import { ModelUsage } from './model-usage.jsx';

export const TASKS = [
  { key: 'backup', label: '备份', checks: ['backup', 'backup-check'] },
  { key: 'analysis', label: 'AI 助理', checks: ['analysis', 'balance'] },
  { key: 'calendar', label: '日历同步', checks: ['calendar'] },
];
const weekdays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const frequencies = { daily: '每天', weekly: '每周', monthly: '每月' };

function TaskForm({ task, value, saved, onDirty }) {
  const { notify } = useWorkspace();
  const [form, setForm] = useState(value);
  const [patterns, setPatterns] = useState(value.excludePatterns?.join('\n') || '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const calendar = task === 'calendar';
  const assistant = task === 'analysis';
  const [balance, setBalance] = useState('');
  const [clearBalance, setClearBalance] = useState(false);
  const backup = task === 'backup';
  const change = patch => setForm({ ...form, ...patch });
  const patch = {};
  for (const key of ['schedule', 'weeklySchedule', 'weeklyWeekday', 'checkFrequency', 'checkWeekday', 'paused', 'lowBalanceUsd']) {
    if (form[key] !== value[key]) patch[key] = form[key];
  }
  if (assistant && (balance || clearBalance)) patch.balanceUsd = clearBalance ? null : Number(balance);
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
      setBalance('');
      setClearBalance(false);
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
      {assistant && <details className="balance-settings">
        <summary>校准余额与告警</summary>
        <small>填入账户当前余额，之后只扣除本应用的估算费用。充值、其他应用消费或赠送额度变动后请重新校准。</small>
        <label className="task-row">当前余额（美元）
          <input type="number" min="0" max="1000000" step="0.01" inputMode="decimal" value={balance}
            disabled={clearBalance} placeholder="留空不变" onChange={e => setBalance(e.target.value)} />
        </label>
        <label className="task-row">告警阈值（美元）
          <input type="number" min="0" max="1000000" step="0.01" inputMode="decimal" required value={form.lowBalanceUsd}
            onChange={e => change({ lowBalanceUsd: e.target.value === '' ? '' : Number(e.target.value) })} />
        </label>
        <label className="task-row">停用余额估算
          <input type="checkbox" checked={clearBalance} onChange={e => setClearBalance(e.target.checked)} />
        </label>
      </details>}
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
      <div className="actions end"><button className="primary" disabled={!dirty || busy}>{busy ? '保存中…' : '保存设置'}</button></div>
    </fieldset>
  </form>;
}

export function Settings({ task, navigate, pageUrl, onDirty }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [usageRevision, setUsageRevision] = useState(0);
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
        saved={next => {
          setData({ ...data, [task.key]: next });
          setUsageRevision(n => n + 1);
        }} /> :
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
    {task?.key === 'analysis' && <ModelUsage revision={usageRevision} />}
    {!task && <div className="card task-list personal-settings">
      <h2>记忆与理解</h2>
      <a {...link('review')}><span><strong>回顾</strong><small>查看周报、月报和项目时间线</small></span><Icon name="right" /></a>
      <a {...link('profile')}><span><strong>个人画像与偏好</strong><small>核对学习依据，给旧记录补充检索别名</small></span><Icon name="right" /></a>
      <a {...link('events')}><span><strong>校正历史时间</strong><small>预览车票分钟、日记日期与次日计划</small></span><Icon name="right" /></a>
    </div>}
  </section>;
}
