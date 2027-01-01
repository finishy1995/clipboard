import { memo, startTransition, useEffect, useRef, useState } from 'react';
import { api } from './api.js';
import { DocumentCard } from './document-card.jsx';
import { Arrow, Icon, ReadState } from './shared.jsx';

const PAGE_CACHE_LIMIT = 6;

export function Memory({ active, all, revision, actions, navigate }) {
  return <section hidden={!active} aria-labelledby="memory-heading">
    <header className="page-heading">
      <h1 id="memory-heading">回忆</h1>
      <div className="segments" role="group" aria-label="回忆视图">
        <button type="button" aria-pressed={!all} onClick={event => navigate(event, 'recall')}>置顶</button>
        <button type="button" aria-pressed={all} onClick={event => navigate(event, 'memory')}>全部</button>
      </div>
    </header>
    <MemoryList active={active && !all} section="pinned" {...{ revision, actions }} />
    <MemoryList active={active && all} section="all" {...{ revision, actions }} />
  </section>;
}

const MemoryList = memo(function MemoryList({ active, revision, actions, section }) {
  const pinned = section === 'pinned';
  const [input, setInput] = useState('');
  const [composing, setComposing] = useState(false);
  const [query, setQuery] = useState('');
  const [pagination, setPagination] = useState(null);
  const [lists, setLists] = useState(null);
  const [results, setResults] = useState(null);
  const cache = query ? results : lists;
  const setCache = query ? setResults : setLists;
  const [failure, setFailure] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const search = useRef();
  const scope = JSON.stringify([revision, query]);
  const pageStack = pagination?.scope === scope ? pagination.stack : [null];
  const before = pageStack[pageStack.length - 1];
  const key = before;
  const current = cache?.scope === scope ? cache.pages.get(key) : null;
  const error = failure?.scope === scope && failure.key === key ? failure.error : null;
  const loading = !current && !error;

  useEffect(() => {
    if (!query) setResults(null);
  }, [query]);

  useEffect(() => {
    const next = input.trim();
    if (!composing && next !== query) {
      if (!next) { setQuery(''); return; }
      const timer = setTimeout(() => setQuery(next), 160);
      return () => clearTimeout(timer);
    }
  }, [input, composing, query]);

  useEffect(() => {
    if (!active || current) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ section, q: query });
    if (section === 'pinned') params.set('order', 'revised');
    if (section === 'all') params.set('view', 'card');
    if (before) params.set('before', before);
    api(`/api/documents?${params}`, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) {
        startTransition(() => setCache(previous => {
          const pages = new Map(previous?.scope === scope ? previous.pages : []);
          pages.set(key, result);
          if (pages.size > PAGE_CACHE_LIMIT) pages.delete(pages.keys().next().value);
          return { scope, pages };
        }));
      }
    }).catch(error => {
      if (!controller.signal.aborted) setFailure({ scope, key, error });
    });
    return () => controller.abort();
  }, [active, attempt, before, current, key, query, section, scope, setCache]);

  if (!active) return null;

  function changePage(next) {
    setPagination({ scope, stack: next });
    document.getElementById('memory-heading')?.scrollIntoView({ block: 'start' });
  }

  return <>
    <form role="search" className="search" onSubmit={event => {
      event.preventDefault();
      if (!composing) {
        setQuery(input.trim());
        setPagination(null);
      }
    }}>
      <div className="search-field">
        <Icon name="search" />
        <input type="search" ref={search} aria-label="搜索记忆" placeholder={pinned ? '搜索置顶记忆' : '搜索正文、附件和整理结果'} maxLength={200}
          value={input} onCompositionStart={() => setComposing(true)} onCompositionEnd={() => setComposing(false)}
          onChange={event => setInput(event.target.value)} />
      </div>
      {input && <button type="button" onClick={() => {
        setInput(''); setQuery(''); setPagination(null); search.current.focus();
      }}>清除</button>}
    </form>
    <div className="memory-list" aria-busy={loading}>
      {(!current || !current.documents.length) &&
        <ReadState error={current ? null : error} retry={() => { setFailure(null); setAttempt(attempt + 1); }}
          empty={current ? query ? '没有搜索结果' : section === 'pinned' ? '还没有置顶记忆' : '还没有记忆' : undefined} />}
      {current?.documents.map(doc => <DocumentCard doc={doc} query={query} actions={actions} key={doc.id} />)}
    </div>
    {(pageStack.length > 1 || current?.nextCursor) && <nav className="pager" aria-label="记忆翻页">
      <Arrow direction="left" label="上一页" disabled={loading || pageStack.length <= 1}
        onClick={() => changePage(pageStack.slice(0, -1))} />
      <span>第 {pageStack.length} 页</span>
      <Arrow direction="right" label="下一页" disabled={loading || !current?.nextCursor}
        onClick={() => changePage([...pageStack, current.nextCursor])} />
    </nav>}
  </>;
});
