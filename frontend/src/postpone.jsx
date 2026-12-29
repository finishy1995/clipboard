import { useState } from 'react';
import { api, documentPath } from './api.js';
import { isoWeek, localMinute, periodOptions, targetLabel } from './goal-time.js';
import { Modal, useWorkspace } from './shared.jsx';

const PERIODS = [['month', '月'], ['week', '周'], ['day', '天'], ['hour', '小时'], ['minute', '分钟']];
const HOURS = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, '0'));

export function Postpone({ doc, timezone, close, updateDocument, refresh }) {
  const { notify } = useWorkspace();
  const base = doc.targetTime;
  const [now] = useState(() => localMinute(timezone));
  const [precision, setPrecision] = useState(base.precision);
  const [inputs, setInputs] = useState({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const { suggestion, min } = periodOptions(precision, base, now);
  const month = precision === 'month';
  const hourly = precision === 'hour';
  const precise = precision === 'minute';
  const day = inputs[precision]?.day ?? suggestion?.slice(0, 10) ?? '';
  const hour = inputs[precision]?.hour ?? suggestion?.slice(11) ?? '';
  const valid = month ? /^\d{4}-(0[1-9]|1[0-2])$/.test(day) : /^\d{4}-\d\d-\d\d$/.test(day);
  const value = hourly || precise ? day + 'T' + hour : precision === 'week' && valid ? isoWeek(day) : day;
  const target = { precision, value };
  const allowed = valid && min && (!precise || /^\d\d:\d\d$/.test(hour)) && (hourly || precise ? value : day) >= min;

  function change(day, hour) {
    if ((hourly || precise) && day === min?.slice(0, 10) && hour && hour < min.slice(11)) hour = min.slice(11);
    setInputs({ ...inputs, [precision]: { day, hour } });
    setError('');
  }

  async function save(event) {
    event.preventDefault();
    if (!allowed || saving) return;
    setSaving(true);
    setError('');
    try {
      const result = await api(`${documentPath(doc.id)}/target-time`, {
        method: 'PATCH', json: { versionId: doc.versionId, baseTargetTime: base, targetTime: target },
      });
      if (result.versionId !== doc.versionId || result.targetTime?.precision !== precision || result.targetTime.value !== value) {
        throw new Error('未能确认延期结果，请刷新周历后重试');
      }
      if (doc.eventKind) refresh();
      else updateDocument({ ...doc, targetTime: result.targetTime });
      close();
      notify('已延期到' + targetLabel(result.targetTime));
    } catch (error) {
      if (error.status === 409) {
        refresh();
        close();
        notify('目标已在别处更改，请核对最新周历后再延期', true);
      } else {
        setError(error.message);
        setSaving(false);
      }
    }
  }

  return <Modal title="目标延期" className="postpone" onClose={() => { if (!saving) close(); }}>
    <p className="muted">原目标时间　{targetLabel(base)}</p>
    <form onSubmit={save}>
      <fieldset disabled={saving}>
        <div className="segments" role="group" aria-label="延期单位">
          {PERIODS.map(([key, label]) => <button type="button" key={key} aria-pressed={key === precision}
            onClick={() => { setPrecision(key); setError(''); }}>{label}</button>)}
        </div>
        <div className="postpone-inputs">
          <label>{month ? '选择月份' : precision === 'week' ? '选择该周任意一天' : '选择日期'}
            <input key={precision} type={month ? 'month' : 'date'} required value={day} min={min?.slice(0, 10)}
              max={month ? '9999-12' : '9999-12-31'} placeholder={month ? 'YYYY-MM' : 'YYYY-MM-DD'}
              onChange={event => change(event.target.value, hour)} />
          </label>
          {precise && <label>时间
            <input type="time" value={hour} required min={day === min?.slice(0, 10) ? min.slice(11) : undefined}
              onChange={event => change(day, event.target.value)} />
          </label>}
          {hourly && <label>整点
            <select value={hour} onChange={event => change(day, event.target.value)}>
              {HOURS.map(h => <option key={h} value={h} disabled={day + 'T' + h < min}>{h}:00</option>)}
            </select>
          </label>}
        </div>
        <p className="postpone-preview" aria-live="polite">
          {allowed ? <>延期到 <strong>{targetLabel(target)}</strong></> : '请选择更晚的时间'}
        </p>
        <small>按 {timezone} 计算{doc.source?.kind === 'google_calendar' && '，不会修改 Google 日历'}</small>
        {error && <p role="alert" className="error">{error}</p>}
        <div className="actions end">
          <button type="button" onClick={close}>取消</button>
          <button type="submit" className="primary" disabled={!allowed}>{saving ? '保存中…' : '确认延期'}</button>
        </div>
      </fieldset>
    </form>
  </Modal>;
}
