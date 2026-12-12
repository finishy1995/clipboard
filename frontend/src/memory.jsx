import { useEffect, useRef, useState } from 'react';
import { api } from './api.js';
import { DocumentCard } from './document-card.jsx';
import { Arrow, Icon, ReadState } from './shared.jsx';

export function Memory({ active, revision, actions }) {
  const [section, setSection] = useState('pinned');
  const [input, setInput] = useState('');
  const [composing, setComposing] = useState(false);
  const [query, setQuery] = useState('');
  const [pagination, setPagination] = useState(null);
  const [cache, setCache] = useState(null);
  const [failure, setFailure] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const search = useRef();
  const scope = JSON.stringify([revision, query]);
  const stacks = pagination?.scope === scope ? pagination.stacks : {};
  const pageStack = stacks[section] || [null];
  const before = pageStack[pageStack.length - 1];
  const requestSection = before ? section : 'all';
  const key = JSON.stringify([requestSection, before]);
  const pages = cache?.scope === scope ? cache.pages : {};
  const data = pages[key];
  const current = !before && section === 'pinned' ? data?.pinnedPage : data;
  const error = failure?.scope === scope && failure.key === key ? failure.error : null;
  const loading = !current && !error;

  useEffect(() => {
    if (!composing && input.trim() !== query) {
      const timer = setTimeout(() => setQuery(input.trim()), 240);
      return () => clearTimeout(timer);
    }
  }, [input, composing, query]);

  useEffect(() => {
    if (!active || data) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ section: requestSection, q: query });
    if (!before) params.set('pinned_page', 'true');
    if (requestSection === 'pinned') params.set('order', 'revised');
    if (before) params.set('before', before);
    api(`/api/documents?${params}`, { signal: controller.signal }).then(result => {
      if (!controller.signal.aborted) {
        setCache(previous => ({
          scope, pages: { ...(previous?.scope === scope ? previous.pages : {}), [key]: result },
        }));
      }
    }).catch(error => {
      if (!controller.signal.aborted) setFailure({ scope, key, error });
    });
    return () => controller.abort();
  }, [active, attempt, before, data, key, query, requestSection, scope]);

  function changePage(next) {
    setPagination({ scope, stacks: { ...stacks, [section]: next } });
    window.scrollTo(0, 0);
  }

  return <section aria-labelledby="memory-heading">
    <header className="page-heading">
      <h1 id="memory-heading">回忆</h1>
      <div className="segments" role="group" aria-label="回忆视图">
        <button type="button" aria-pressed={section === 'pinned'} onClick={() => setSection('pinned')}>置顶</button>
        <button type="button" aria-pressed={section === 'all'} onClick={() => setSection('all')}>全部</button>
      </div>
    </header>
    <form role="search" className="search" onSubmit={event => {
      event.preventDefault();
      if (!composing) {
        setQuery(input.trim());
        setPagination(null);
      }
    }}>
      <div className="search-field">
        <Icon name="search" />
        <input type="search" ref={search} aria-label="搜索记忆" placeholder="搜索正文、附件和整理结果" maxLength={200}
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
  </section>;
}
