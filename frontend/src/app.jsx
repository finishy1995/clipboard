import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { createRoot } from 'react-dom/client';
import { createComposerDraft } from './composer-draft.js';
import { Composer } from './composer.jsx';
import { Copilot } from './copilot.jsx';
import { useDocumentActions } from './document-card.jsx';
import { Goals, useGoalWeeks } from './goals.jsx';
import { Memory } from './memory.jsx';
import { Review } from './review.jsx';
import { Learning } from './learning.jsx';
import { Questions } from './questions.jsx';
import { RecentRecommendation } from './recommendations.jsx';
import { useInstall, useShellUpdates } from './pwa.js';
import { Icon, ImageViewer, Modal, Workspace } from './shared.jsx';
import { Settings, TASKS } from './settings.jsx';
import { SystemStatus } from './status.jsx';
import './style.css';
import './insights.css';
import './copilot.css';

const PAGES = [['assistant', '助理'], ['record', '记录'], ['target', '目标'], ['settings', '设置']];
const personal = page => page === 'profile' || page === 'events';
const taskFor = page => TASKS.find(task => page === 'settings-' + task.key);

function currentPage() {
  const page = new URL(location.href).searchParams.get('page');
  return PAGES.some(([key]) => key === page) || taskFor(page) || personal(page) || ['memory', 'review'].includes(page) ? page : 'record';
}

function pageUrl(page) {
  const url = new URL(location.href);
  if (page === 'record') url.searchParams.delete('page');
  else url.searchParams.set('page', page);
  return url.pathname + url.search;
}

function App() {
  const [page, setPage] = useState(currentPage);
  const [settingsDirty, setSettingsDirty] = useState(false);
  const [settingsRevision, setSettingsRevision] = useState(0);
  const task = taskFor(page);
  const tab = task || personal(page) || page === 'review' ? 'settings' : page === 'memory' ? 'assistant' : page;
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState(null);
  const [image, setImage] = useState(null);
  const [questionDirty, setQuestionDirty] = useState(false);
  const [assistantDirty, setAssistantDirty] = useState(false);
  const [editing, setEditing] = useState(false);
  const [editDirty, setEditDirty] = useState(false);
  const [camera, setCamera] = useState(false);
  const [statusOpen, setStatusOpen] = useState(false);
  const [installHelp, setInstallHelp] = useState(false);
  const [checking, setChecking] = useState(false);
  const timer = useRef();
  const changed = useCallback(() => setRevision(value => value + 1), []);
  const notify = useCallback((message, error = false) => {
    clearTimeout(timer.current);
    setNotice({ message, error });
    timer.current = setTimeout(() => setNotice(null), error ? 6500 : 3600);
  }, []);
  const goalWeeks = useGoalWeeks(page === 'record');
  const { actions, dialogs, reviewing } = useDocumentActions({
    notify, onEditing: setEditing, onEditDirty: setEditDirty, changed, goalWeeks,
  });
  const [formOpen, setFormOpen] = useState(false);
  const formGuard = useRef(null);
  const workspace = useMemo(() => ({ notify, setImage, setFormOpen, formGuard, changed }), [notify, changed]);
  const [recent, setRecent] = useState(null);
  const [draft] = useState(() => createComposerDraft(notify, doc => {
    setRecent(doc.manualProcessing === 'recommend' ? doc : null);
    changed();
  }));
  // Only the composer needs to render individual keystrokes and upload progress.
  const draftBusy = useSyncExternalStore(draft.subscribe, () => {
    const state = draft.getSnapshot();
    return state.saving ? 'saving' : !state.ready || state.text || state.files.length ? 'pending' : '';
  });
  const install = useInstall();
  const updates = useShellUpdates(Boolean(draftBusy ||
    questionDirty || assistantDirty || settingsDirty || editing || camera || statusOpen || installHelp || image || formOpen));

  useEffect(() => {
    draft.restore();
    const online = () => draft.retry();
    const pop = () => {
      const form = formGuard.current;
      if (form && !form.close()) {
        history.pushState(null, '', form.url);
        return;
      }
      setPage(currentPage());
      setImage(null);
    };
    window.addEventListener('online', online);
    window.addEventListener('popstate', pop);
    return () => {
      window.removeEventListener('online', online);
      window.removeEventListener('popstate', pop);
    };
  }, [draft]);

  useEffect(() => {
    if (!formOpen && !settingsDirty && !questionDirty && !assistantDirty && !editDirty && draftBusy !== 'saving') return;
    const warn = event => { event.preventDefault(); event.returnValue = true; };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [settingsDirty, editDirty, questionDirty, assistantDirty, draftBusy, formOpen]);

  function navigate(event, next) {
    if (event.button !== 0 || event.defaultPrevented || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (next === page) return;
    if (settingsDirty && !window.confirm('放弃尚未保存的设置吗？')) return;
    history.pushState(null, '', pageUrl(next));
    setPage(next);
    window.scrollTo(0, 0);
  }

  async function refresh() {
    if (settingsDirty) return notify('请先保存设置再刷新', true);
    setChecking(true);
    setSettingsRevision(value => value + 1);
    changed();
    goalWeeks.refresh();
    try {
      await updates.check();
    } catch {
      notify('暂时无法检查应用更新', true);
    } finally {
      setChecking(false);
    }
  }

  return <Workspace.Provider value={workspace}>
    <header className="site-header">
      <div className="site-bar">
        <a className="brand" href={pageUrl('record')} onClick={event => navigate(event, 'record')}>
          <img src="/icons/icon-192.png?v=14" width="30" height="30" alt="" /> <span>Memory</span>
        </a>
        <nav className="site-nav" aria-label="主导航">
          {PAGES.map(([key, label]) => <a key={key} href={pageUrl(key)}
            aria-current={tab === key ? 'page' : undefined} onClick={event => navigate(event, key)}>
            <Icon name={key} /><span>{label}</span></a>)}
        </nav>
        <div className="site-tools">
          <SystemStatus onOpen={setStatusOpen} />
          {!install.installed && <button type="button" onClick={async () => {
            try { if (!await install.promptInstall()) setInstallHelp(true); }
            catch { setInstallHelp(true); }
          }}><Icon name="download" /><span>安装</span></button>}
          <button type="button" className={`icon-button${checking ? ' spinning' : ''}`} aria-label="刷新内容与检查更新"
            title="刷新" disabled={checking} onClick={refresh}><Icon name="refresh" /></button>
        </div>
      </div>
    </header>
    <main>
      <div hidden={page !== 'record'}>
        <Composer active={page === 'record'} draft={draft} onCamera={setCamera} />
        {recent && <RecentRecommendation key={recent.versionId} doc={recent}
          active={!reviewing} open={actions.recommendations} onReady={() => { changed(); goalWeeks.refresh(); }} />}
        <Questions active={page === 'record'} onDirty={setQuestionDirty} revision={revision} />
      </div>
      <div hidden={tab !== 'assistant'}>
        <Copilot active={page === 'assistant'} revision={revision} onDirty={setAssistantDirty}
          profileLink={{ href: pageUrl('profile'), onClick: event => navigate(event, 'profile') }}>
          <Memory active={page === 'assistant'} section="pinned" {...{ revision, actions, navigate, pageUrl }} />
          <Memory active={page === 'memory'} section="all" {...{ revision, actions, navigate, pageUrl }} />
        </Copilot>
      </div>
      <div hidden={page !== 'target'}><Goals active={page === 'target'} goalWeeks={goalWeeks} actions={actions} /></div>
      {page === 'review' && <Review revision={revision} changed={changed}
        back={{ href: pageUrl('settings'), onClick: event => navigate(event, 'settings') }} />}
      {personal(page) && <Learning key={page} page={page} revision={revision} changed={changed}
        chatLink={{ href: pageUrl('assistant'), onClick: event => navigate(event, 'assistant') }}
        refreshGoals={goalWeeks.refresh} back={{ href: pageUrl('settings'), onClick: event => navigate(event, 'settings') }} />}
      {(task || page === 'settings') && <Settings key={settingsRevision} task={task} navigate={navigate}
        pageUrl={pageUrl} onDirty={setSettingsDirty} />}
    </main>
    <div aria-live="polite" role="status" className="announcer">
      {notice && <div className={`toast${notice.error ? ' toast-error' : ''}`}>{notice.message}</div>}
      {updates.available && <div className="toast">应用已更新，提交或清空当前输入后将自动刷新</div>}
    </div>
    {dialogs}
    {image && <ImageViewer src={image} close={() => setImage(null)} />}
    {installHelp && <Modal title="安装 Memory" onClose={() => setInstallHelp(false)}>
      <p>在 iPhone 或 iPad 上打开 Safari 的分享菜单，选择「添加到主屏幕」。在 Chrome 中，打开浏览器菜单并选择「安装应用」。</p>
    </Modal>}
  </Workspace.Provider>;
}

createRoot(document.getElementById('app')).render(<App />);
