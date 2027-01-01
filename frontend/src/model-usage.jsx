import { useState } from 'react';
import { formatTime } from './format.js';
import { useRead } from './private.jsx';

const categories = { input: '输入', output: '输出', cacheRead: '缓存读取', cacheWrite: '缓存写入' };
const compact = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 });
const money = value => value < 0 ? '−' + money(-value) : value > 0 && value < 0.0001 ? '<$0.0001' :
  '$' + value.toFixed(value && value < 0.1 ? 4 : 2);

function Trend({ points, hourly }) {
  const [index, setIndex] = useState(points.length - 1);
  const selected = points[index];
  const end = points.length - 1;
  const showCost = !hourly && points.some(p => p.costUsd != null);
  const metric = showCost ? 'costUsd' : 'calls';
  const left = points.map(p => p[metric]);
  const low = Math.min(0, ...left);
  const high = Math.max(0, ...left);
  const leftLabel = n => showCost ? money(n) : compact.format(n);
  const tokens = Math.max(...points.map(p => p.tokens));
  const x = i => 100 * i / end;
  const y = (n, max, min = 0) => 100 - 100 * (n - min) / (max - min || 1);
  const label = p => hourly ? p.label.slice(-5) : p.label.slice(5).replace('-', '/');
  const line = (key, max, min = 0) => points.map((p, i) => {
    if (p[key] == null) return '';
    const command = i && points[i - 1][key] != null ? 'L' : 'M';
    return command + x(i) + ',' + y(p[key], max, min);
  }).join(' ');
  function choose(event) {
    const rect = event.currentTarget.getBoundingClientRect();
    setIndex(Math.min(end, Math.max(0, Math.round((event.clientX - rect.left) / rect.width * end))));
  }
  const detail = [selected.label, selected.calls + ' 次', ...(showCost ? [selected.costUsd == null ? '暂无账单' : money(selected.costUsd)] : []),
    selected.tokens.toLocaleString() + ' tokens'].join(' · ');
  return <>
    <div className="chart-keys"><span>{showCost ? '官方费用' : '调用次数'}</span><span>Tokens</span></div>
    <div className="usage-chart" role="slider" tabIndex={0} aria-label="选择时间查看用量"
      aria-valuemin={0} aria-valuemax={end} aria-valuenow={index} aria-valuetext={detail}
      onKeyDown={e => {
        const keys = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: end };
        if (e.key in keys) { e.preventDefault(); setIndex(Math.min(end, Math.max(0, keys[e.key]))); }
      }}
      onPointerDown={choose} onPointerMove={choose}>
      {[0, 0.5, 1].map(v => <div key={v} className="chart-grid" style={{ top: (1 - v) * 100 + '%' }}>
        <span>{high !== low || !v ? leftLabel(low + (high - low) * v) : ''}</span>
        <span>{tokens || !v ? compact.format(tokens * v) : ''}</span>
      </div>)}
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        <path d={line('tokens', tokens)} stroke="var(--muted)" strokeDasharray="4 3" />
        <path d={line(metric, high, low)} stroke="var(--success-ink)" />
        <line x1={x(index)} x2={x(index)} y1="0" y2="100" stroke="var(--accent-line)" />
      </svg>
      <i style={{ left: x(index) + '%', top: y(selected.tokens, tokens) + '%' }} />
      {points.map((p, i) => p[metric] != null && (i === index ||
        (points[i - 1]?.[metric] == null && points[i + 1]?.[metric] == null)) &&
        <i key={i} className="cost-dot" style={{ left: x(i) + '%', top: y(p[metric], high, low) + '%' }} />)}
      <div className="chart-dates">{[0, Math.round(end / 2), end].map(i => <span key={i}>{label(points[i])}</span>)}</div>
    </div>
    <p className="chart-detail">{detail}</p>
  </>;
}

const providerNames = { all: '汇总', openai: 'OpenAI', poe: 'Poe' };

function ProviderRows({ sources, reports, errors }) {
  return <ul className="usage-providers">
    {sources.map(id => {
      const data = reports[id];
      return <li key={id}>
        <strong>{providerNames[id]}</strong>
        {errors[id] ? <span className="usage-warning">暂不可用</span> : <>
          <span>{data.total.calls.toLocaleString()} 次 · {compact.format(data.total.tokens)} tokens</span>
          <b>{data.total.costUsd == null ? '未出账' : money(data.total.costUsd)}</b>
        </>}
      </li>;
    })}
  </ul>;
}

export function ModelUsage() {
  const [refresh, setRefresh] = useState(0);
  const { data: report, pending } = useRead('/api/copilot/usage' + (refresh ? '?refresh=true' : ''), refresh);
  const [selection, setSelection] = useState('all');
  const [hourly, setHourly] = useState(false);
  if (!report) return pending;
  if (!report.configured) return <section className="model-usage">
    <article className="card">
      <h2>近 30 天用量</h2>
      <p>尚未连接官方统计</p>
      <small>请在服务器 memory.env 中配置 OPENAI_ADMIN_KEY 或 Poe 官方接口，重新加载后生效。</small>
    </article>
  </section>;
  const { providers, errors } = report;
  const sources = ['openai', 'poe'].filter(id => providers[id] || errors[id]);
  const view = sources.length === 1 ? sources[0] : selection;
  const all = view === 'all';
  const data = all ? report : providers[view];
  const { total } = data || {};
  const byHour = hourly && !!data?.hours.length;
  const billed = total?.costUsd != null;
  const incomplete = !!data?.missingCost || (all && Object.keys(errors).length > 0);
  const dollarsByCategory = view === 'openai' && billed;
  return <section className="model-usage">
    <article className="card">
      <header className="section-header">
        <h2>近 30 天用量</h2><button type="button" className="text-button" onClick={() => setRefresh(n => n + 1)}>刷新用量</button>
      </header>
      {sources.length > 1 && <div className="segments usage-switch" role="group" aria-label="用量来源">
        {['all', ...sources].map(id => <button key={id} type="button" aria-pressed={view === id}
          onClick={() => setSelection(id)}>{providerNames[id]}</button>)}
      </div>}
      {Object.entries(errors).map(([id, error]) => (all || view === id) &&
        <p className="usage-warning" role="status" key={id}>{error}{all && '，本次汇总未包含该服务。'}</p>)}
      {data && <>
        <div className="usage-total">
          <strong>{billed ? money(total.costUsd) : total.calls.toLocaleString() + ' 次调用'}</strong>
          <span>{!all && providerNames[view] + ' · '}{billed && (incomplete ? '已出账' : '官方费用') + ' · ' + total.calls.toLocaleString() + ' 次调用 · '}{compact.format(total.tokens)} tokens</span>
        </div>
        {all && <ProviderRows sources={sources} reports={providers} errors={errors} />}
        <dl className="usage-counts">
          {Object.entries(categories).map(([key, label]) => {
            const item = data.categories[key];
            return <div key={key}>
              <dt>{label}</dt>
              <dd>{!dollarsByCategory ? compact.format(item.tokens) : item.costUsd == null ? '—' : money(item.costUsd)}
                <small>{dollarsByCategory && compact.format(item.tokens) + ' '}tokens</small>
                {dollarsByCategory && item.tokens > 0 && item.costUsd != null && <small>{money(item.costUsd * 1e6 / item.tokens)} / 百万</small>}
              </dd>
            </div>;
          })}
        </dl>
        <div className="usage-source">
          {data.otherCostUsd !== 0 && <small>其他费用及调整 {money(data.otherCostUsd)}，已计入总额。</small>}
          <small>{all ? [providers.openai && 'OpenAI ' + providers.openai.scope, providers.poe && providers.poe.scope].filter(Boolean).join(' · ') : data.scope} · 按 UTC 统计 · 更新于 {formatTime(report.fetchedAt)}</small>
          {view === 'poe' && <small>消耗 {data.points.toLocaleString()} 积分。已排除普通聊天和画布使用记录。</small>}
          {!billed && total.calls > 0 && <small>暂无官方账单，费用明细尚未返回。</small>}
          {billed && data.missingCost > 0 && <small className="usage-warning">
            {all && sources.filter(id => providers[id]?.missingCost).map(id => providerNames[id]).join('、')}
            {all ? ' 仍有费用未出账，' : '部分费用尚未返回，'}总额和趋势仅含已返回的金额。</small>}
          {data.missingTokens > 0 && <small className="usage-warning">{data.missingTokens} 次调用的 token 明细不完整，已保留调用次数和已知费用。</small>}
          {dollarsByCategory && <small>未拆分的分类费用显示为「—」。</small>}
        </div>
      </>}
    </article>
    {data && <article className="card">
      <header className="section-header">
        <h2>{byHour ? '近 24 小时' : '近 30 天'}趋势</h2>
        <div className="segments" role="group" aria-label="用量趋势">
          <button type="button" aria-pressed={!byHour} onClick={() => setHourly(false)}>按天</button>
          <button type="button" disabled={!data.hours.length} aria-pressed={byHour} onClick={() => setHourly(true)}>按小时</button>
        </div>
      </header>
      {!data.hours.length && <small>小时用量暂不可用，请稍后刷新。</small>}
      {byHour && <small>小时图显示调用次数和 token。</small>}
      {!total.calls && !total.costUsd && <small>所选范围内暂无官方统计数据。</small>}
      <Trend key={view + byHour} points={byHour ? data.hours : data.days} hourly={byHour} />
    </article>}
  </section>;
}
