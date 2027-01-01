import { useState } from 'react';
import { formatTime } from './format.js';
import { useRead } from './private.jsx';

const categories = { input: '输入', output: '输出', cacheRead: '缓存读取', cacheWrite: '缓存写入' };
const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });
const money = value => value > 0 && value < 0.0001 ? '<$0.0001' :
  '$' + value.toFixed(value && Math.abs(value) < 0.1 ? 4 : 2);

function Trend({ points, hourly }) {
  const [index, setIndex] = useState(points.length - 1);
  const selected = points[index];
  const end = points.length - 1;
  const cost = Math.max(...points.map(p => p.costUsd));
  const tokens = Math.max(...points.map(p => p.tokens));
  const x = i => 100 * i / end;
  const y = (n, max) => 100 - 100 * n / (max || 1);
  const label = p => hourly ? p.label.slice(-5) : p.label.slice(5).replace('-', '/');
  const line = (key, max) => points.map((p, i) => x(i) + ',' + y(p[key], max)).join(' ');
  function choose(event) {
    const rect = event.currentTarget.getBoundingClientRect();
    setIndex(Math.min(end, Math.max(0, Math.round((event.clientX - rect.left) / rect.width * end))));
  }
  const detail = [selected.label, selected.calls + ' 次', money(selected.costUsd),
    selected.tokens.toLocaleString() + ' tokens'].join(' · ');
  return <>
    <div className="chart-keys"><span>估算费用</span><span>Tokens</span></div>
    <div className="usage-chart" role="slider" tabIndex={0} aria-label="选择时间查看用量"
      aria-valuemin={0} aria-valuemax={end} aria-valuenow={index} aria-valuetext={detail}
      onKeyDown={e => {
        const keys = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: end };
        if (e.key in keys) { e.preventDefault(); setIndex(Math.min(end, Math.max(0, keys[e.key]))); }
      }}
      onPointerDown={choose} onPointerMove={choose}>
      {[0, 0.5, 1].map(v => <div key={v} className="chart-grid" style={{ top: (1 - v) * 100 + '%' }}>
        <span>{cost || !v ? money(cost * v) : ''}</span>
        <span>{tokens || !v ? compact.format(tokens * v) : ''}</span>
      </div>)}
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <polyline points={line('tokens', tokens)} stroke="var(--muted)" strokeDasharray="4 3" />
        <polyline points={line('costUsd', cost)} stroke="var(--success-ink)" />
        <line x1={x(index)} x2={x(index)} y1="0" y2="100" stroke="var(--accent-line)" />
      </svg>
      <i style={{ left: x(index) + '%', top: y(selected.tokens, tokens) + '%' }} />
      <i className="cost-dot" style={{ left: x(index) + '%', top: y(selected.costUsd, cost) + '%' }} />
      <div className="chart-dates">{[0, Math.round(end / 2), end].map(i => <span key={i}>{label(points[i])}</span>)}</div>
    </div>
    <p className="chart-detail">{detail}</p>
  </>;
}

export function ModelUsage({ revision }) {
  const { data, pending, retry } = useRead('/api/copilot/usage', revision);
  const [hourly, setHourly] = useState(false);
  if (!data) return pending;
  const { total, balance } = data;
  return <section className="model-usage">
    <article className="card">
      <header className="section-header">
        <h2>近 30 天用量</h2><button type="button" className="text-button" onClick={retry}>刷新用量</button>
      </header>
      <div className="usage-total">
        <strong>{money(total.costUsd)}</strong>
        <span>估算费用 · {total.calls.toLocaleString()} 次调用 · {compact.format(total.tokens)} tokens</span>
      </div>
      <dl className="usage-counts">
        {Object.entries(categories).map(([key, label]) => {
          const item = data.categories[key];
          return <div key={key}>
            <dt>{label}</dt>
            <dd>{money(item.costUsd)}
              <small>{compact.format(item.tokens)} tokens</small>
              {item.tokens > 0 && !total.unpriced && <small>{money(item.costUsd * 1e6 / item.tokens)} / 百万</small>}
            </dd>
          </div>;
        })}
      </dl>
      <div className={'model-balance ' + balance.level}>
        <strong>{balance.estimatedUsd == null ? '尚未校准余额' : '估算余额 ' + money(balance.estimatedUsd)}</strong>
        {balance.quotaBlocked ? <span>模型服务报告额度不足，请核对账户限额。</span> :
          balance.calibratedAt ? <small>上次校准 {formatTime(balance.calibratedAt)} · 低至 ${balance.lowBalanceUsd} 告警</small> :
            <small>可在上方填写当前余额和告警阈值。</small>}
      </div>
      <small>仅统计启用后本应用收到的模型用量，按标准单价估算。账户实际余额和账单以服务商为准。</small>
      {!!(total.failed || total.missing || total.unpriced) &&
        <small>失败 {total.failed} 次，缺用量 {total.missing} 次，缺单价 {total.unpriced} 次。缺失部分未计入估算。</small>}
    </article>
    <article className="card">
      <header className="section-header">
        <h2>{hourly ? '近 24 小时' : '近 30 天'}趋势</h2>
        <div className="segments" role="group" aria-label="用量趋势">
          <button type="button" aria-pressed={!hourly} onClick={() => setHourly(false)}>按天</button>
          <button type="button" aria-pressed={hourly} onClick={() => setHourly(true)}>按小时</button>
        </div>
      </header>
      {!total.calls && <small>尚无调用，开始使用后这里会显示趋势。</small>}
      <Trend key={String(hourly)} points={hourly ? data.hours : data.days} hourly={hourly} />
    </article>
  </section>;
}
