import { useEffect, useState } from 'react';
import { api, request, watchReachability } from './api.js';
import { formatTime } from './format.js';
import { TASKS } from './settings.jsx';
import { Modal, useWorkspace } from './shared.jsx';

const LEVELS = { ok: '正常', unknown: '未知', warning: '警告', error: '严重', running: '运行中', disabled: '未启用' };

function Check({ check }) {
  return <div className="status-check">
    <dt>{check.label} <span className={`level ${check.level}`}>{LEVELS[check.level]}</span></dt>
    <dd>{check.summary}
      {check.at && <small>{check.atLabel} {formatTime(check.at)}</small>}
      {check.lastSuccess && <small>上次成功 {formatTime(check.lastSuccess)}</small>}
      {check.schedule && <small>每天 {check.schedule} · {check.timezone}</small>}
    </dd>
  </div>;
}

function Health({ checks }) {
  const tasks = TASKS.map(task => {
    const items = checks.filter(check => task.checks.includes(check.key));
    const level = ['error', 'warning', 'unknown', 'running', 'disabled', 'ok']
      .find(level => items.some(check => check.level === level));
    return { ...task, items, level };
  }).filter(task => task.items.length);
  const system = checks.filter(check => !TASKS.some(task => task.checks.includes(check.key)));
  const count = level => tasks.filter(task => task.level === level).length;
  const issues = count('error') + count('warning');
  const summary = issues ? issues + ' 项异常' : count('unknown') ? count('unknown') + ' 项未知' :
    count('running') ? count('running') + ' 项运行中' : count('ok') + ' 项正常';
  const level = count('error') ? 'error' : issues ? 'warning' : count('unknown') ? 'unknown' : 'ok';
  return <>
    <dl>{system.map(check => <Check check={check} key={check.key} />)}</dl>
    <details className="task-health">
      <summary>后台任务 <span className={`level ${level}`}>{summary}
        {count('disabled') > 0 && ' · ' + count('disabled') + ' 项未启用'}</span></summary>
      {tasks.map(task => <div key={task.key}>
        {task.items.length > 1 && <strong>{task.label}</strong>}
        <dl>{task.items.map(check => <Check check={check} key={check.key} />)}</dl>
      </div>)}
    </details>
  </>;
}

export function SystemStatus({ onOpen }) {
  const { notify } = useWorkspace();
  const [open, setOpen] = useState(false);
  const [reachable, setReachable] = useState(navigator.onLine);
  const [report, setReport] = useState(null);
  const [error, setError] = useState('');
  const [unavailable, setUnavailable] = useState(false);
  const [busy, setBusy] = useState(false);
  const alerts = report?.alerts || [];
  const offline = !reachable || unavailable;
  const text = offline ? '服务器未连接' : alerts.length > 1 ? `${alerts.length} 条告警` :
    alerts[0]?.title || '服务器在线';
  const level = offline || alerts.some(alert => alert.level === 'error') ? 'error' : alerts.length ? 'warning' : 'ok';

  async function check() {
    setBusy(true);
    try {
      const response = await request('/api/status', {}, true);
      setUnavailable(!response.ok && response.status !== 401);
      if (!response.ok) {
        setError(response.status === 401 ? '需要 API Token 才能查看系统状态' : `服务器返回 ${response.status}`);
        return;
      }
      setReport(await response.json());
      setError('');
    } catch {
      setError(navigator.onLine ? '无法连接服务器' : '当前设备没有网络');
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    const unwatch = watchReachability(setReachable);
    check();
    window.addEventListener('online', check);
    return () => { unwatch(); window.removeEventListener('online', check); };
  }, []);

  function toggle(value) {
    setOpen(value);
    onOpen(value);
    if (value && !busy) check();
  }

  async function acknowledge(ids) {
    setBusy(true);
    try {
      await api('/api/status/acks', { method: 'POST', json: { ids } });
      setReport(previous => ({ ...previous, alerts: previous.alerts.filter(alert => !ids.includes(alert.id)) }));
      notify(ids.length === 1 ? '已收到告警' : `已收到 ${ids.length} 条告警`);
    } catch (error) {
      notify(error.message, true);
    } finally {
      setBusy(false);
    }
  }

  return <>
    <button type="button" className={`status-button ${level}`} title={text} aria-label={`${text}，查看系统状态`}
      onClick={() => toggle(true)}><i />状态{alerts.length ? ` · ${alerts.length}` : ''}</button>
    {open && <Modal title="系统状态" onClose={() => toggle(false)} className="status-dialog">
      <h3>告警</h3>
      {!alerts.length && <p className="muted">没有未处理的告警</p>}
      {alerts.map(alert => <article key={alert.id} className="card status-alert">
        <header><strong>{alert.title}</strong> <span className={`level ${alert.level}`}>{LEVELS[alert.level]}</span></header>
        <p>{alert.detail}</p>
        <p className="muted">发生于 {formatTime(alert.at)} · {alert.resolvedAt ? `已恢复于 ${formatTime(alert.resolvedAt)}` : '仍未恢复'}</p>
        <button type="button" disabled={busy} onClick={() => acknowledge([alert.id])}>收到</button>
      </article>)}
      {alerts.length > 1 && <button type="button" disabled={busy} onClick={() => acknowledge(alerts.map(alert => alert.id))}>全部收到</button>}
      <h3>当前状态</h3>
      <p className={error ? 'error' : 'muted'}>{error || (report ? '服务器在线' : busy ? '正在检查…' : '还没有检查')}</p>
      {report && <Health checks={report.checks} />}
      <div className="actions end">
        {report && <small>检查于 {formatTime(report.checkedAt)} · v{report.version}</small>}
        <button type="button" disabled={busy} onClick={check}>重新检查</button>
      </div>
    </Modal>}
  </>;
}
