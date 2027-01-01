import { useEffect, useRef, useState } from 'react';
import { api, documentPath } from './api.js';
import { displayContent } from './format.js';
import { Citations } from './private.jsx';
import { Arrow, DocumentContent, Icon, ReadState, useWorkspace } from './shared.jsx';

const EMPTY_ANSWER = { option: '', text: '' };

function QuestionContext({ question, cache }) {
  const [context, setContext] = useState(() => cache.get(question.versionId));
  const [error, setError] = useState(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (context) return;
    let cancelled = false;
    const path = documentPath(question.documentId);
    async function load() {
      try {
        const { document } = await api(path);
        let version = document;
        if (document.versionId !== question.versionId) {
          const { versions } = await api(`${path}/versions`);
          version = versions.find(item => item.versionId === question.versionId);
        }
        if (!version) throw new Error('找不到提问所对应的记录版本');
        if (!cancelled) {
          cache.set(question.versionId, version);
          setContext(version);
        }
      } catch (error) {
        if (!cancelled) setError(error);
      }
    }
    load();
    return () => { cancelled = true; };
  }, [attempt, context, question, cache]);

  if (!context) return <ReadState error={error} retry={() => { setError(null); setAttempt(attempt + 1); }} />;
  const text = displayContent(context).trim().replace(/\s+/g, ' ');
  const excerpt = [...text];
  const label = context.current === false ? `原记录 · 第 ${context.version} 版` : '原记录';
  return <div className="question-context">
    <p className="question-excerpt"><strong>{label}</strong>
      <span>{excerpt.length > 100 ? `${excerpt.slice(0, 100).join('')}…` : text || '这条记录包含附件。'}</span></p>
    <details>
      <summary>展开原文{context.files.length ? `和附件（${context.files.length}）` : ''}</summary>
      <DocumentContent doc={context} />
    </details>
  </div>;
}

export function Questions({ active, onDirty, revision }) {
  const { notify } = useWorkspace();
  const [questions, setQuestions] = useState([]);
  const [index, setIndex] = useState(0);
  const [answers, setAnswers] = useState({});
  const [cursor, setCursor] = useState(null);
  const [loaded, setLoaded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [sending, setSending] = useState(false);
  const inFlight = useRef(false);
  const dismissed = useRef(new Set());
  const contextCache = useRef(new Map());
  const heading = useRef();
  const wantsFocus = useRef(false);
  const question = questions[index];
  const answer = answers[question?.id] || EMPTY_ANSWER;

  useEffect(() => {
    onDirty(sending || Object.values(answers).some(item => item.text || item.option));
  }, [answers, sending, onDirty]);

  async function load(before) {
    if (inFlight.current) return;
    inFlight.current = true;
    setLoading(true);
    setError(null);
    try {
      const page = await api('/api/questions' + (before ? `?before=${encodeURIComponent(before)}` : ''));
      setQuestions(list => [...list, ...page.questions.filter(q => !dismissed.current.has(q.id))]);
      setCursor(page.nextCursor);
      setLoaded(true);
    } catch (error) {
      setError(error);
    } finally {
      inFlight.current = false;
      setLoading(false);
    }
  }

  useEffect(() => {
    if (active && !questions.length && !cursor) load();
  }, [active, revision]);
  useEffect(() => {
    if (!active || questions.length || cursor) return;
    const online = () => load();
    const visible = () => { if (!document.hidden) load(); };
    window.addEventListener('online', online);
    document.addEventListener('visibilitychange', visible);
    return () => {
      window.removeEventListener('online', online);
      document.removeEventListener('visibilitychange', visible);
    };
  }, [active, questions.length, cursor]);
  useEffect(() => {
    if (loaded && index >= questions.length && cursor && !error && active) load(cursor);
    else if (loaded && !loading && index >= questions.length && !cursor) {
      setIndex(Math.max(0, questions.length - 1));
    }
  }, [active, cursor, error, index, loaded, questions.length, loading]);
  useEffect(() => {
    if (active && !loading && wantsFocus.current && (question || !cursor)) {
      wantsFocus.current = false;
      heading.current?.focus({ preventScroll: true });
      heading.current?.scrollIntoView({ block: 'nearest' });
    }
  }, [active, cursor, loading, question]);

  function choose(values) {
    setAnswers(previous => ({ ...previous, [question.id]: { ...answer, ...values } }));
  }

  function finish(message) {
    dismissed.current.add(question.id);
    wantsFocus.current = true;
    setQuestions(list => list.filter(item => item.id !== question.id));
    setAnswers(previous => {
      const updated = { ...previous };
      delete updated[question.id];
      return updated;
    });
    notify(message);
    if (questions.length === 1 && !cursor) load();
  }

  async function respond(action) {
    if (sending || loading) return;
    if (action === 'later') {
      finish('下次打开网页还可以回答');
      return;
    }
    const text = answer.text.trim();
    if (action === 'answer' && !text && !answer.option) {
      notify('请输入回答或选择一个选项', true);
      return;
    }
    setSending(true);
    try {
      await api(`/api/questions/${encodeURIComponent(question.id)}/response`, {
        method: 'POST', json: action === 'skip' ? { action } : { action, text, option: answer.option || null },
      });
      finish(action === 'skip' ? '已跳过' : '已提交回答');
    } catch (error) {
      if (error.status === 409) finish('这个问题已处理');
      else notify(error.message, true);
    } finally {
      setSending(false);
    }
  }

  function next() {
    setIndex(index + 1);
    if (error) setError(null);
  }

  if (!questions.length && !cursor && !error) {
    return dismissed.current.size > 0 && <div className="actions end">
      <button type="button" className="text-button" disabled={loading} onClick={() => load()}>
        <Icon name="refresh" />看看有没有新问题
      </button>
    </div>;
  }
  return <section className="card questions" aria-labelledby="questions-title">
    <div className="section-header">
      <h2 id="questions-title" ref={!question ? heading : null} tabIndex={-1}><Icon name="sparkle" />助理想问</h2>
      {(questions.length > 0 || cursor) && <div className="actions">
        <Arrow direction="left" label="上一题" disabled={!index || loading || sending}
          onClick={() => setIndex(index - 1)} />
        <Arrow direction="right" label="下一题" disabled={!question || (!cursor && index >= questions.length - 1) || loading || sending}
          onClick={next} />
      </div>}
    </div>
    {!question ? <ReadState error={error} retry={() => load(cursor)}
      empty={loaded && !cursor && !loading ? '没有待回答的问题' : undefined} /> :
      <div key={question.id}>
        <h3 className="question-text" ref={heading} tabIndex={-1}>{question.question}</h3>
        {question.context && <p className="question-hint">{question.context}</p>}
        {question.sources?.length ? <Citations sources={question.sources} /> :
          question.documentId && question.versionId ? <QuestionContext question={question} cache={contextCache.current} /> :
          null}
        <form onSubmit={event => { event.preventDefault(); respond('answer'); }}>
          <fieldset disabled={sending || loading}>
            {!!question.options.length && <div className="options" role="radiogroup" aria-label="可选回答">
              {question.options.map(option => <label className="option" key={option}>
                <input type="radio" name="answer-option" value={option} checked={option === answer.option}
                  onChange={() => choose({ option })} /> <span>{option}</span>
              </label>)}
            </div>}
            <div className="answer-label">
              <label htmlFor="answer-text">{question.options.length ? '补充文字（选填）' : '回答'}</label>
              {answer.option && <button type="button" className="text-button" onClick={() => choose({ option: '' })}>取消选择</button>}
            </div>
            <textarea id="answer-text" rows={question.options.length ? 1 : 3} maxLength={10000} value={answer.text}
              onChange={event => choose({ text: event.target.value })}
              placeholder={question.options.length ? '也可以不选，直接写回答' : '写下你的回答…'} />
            <div className="actions question-actions">
              <button type="submit" className="primary">{sending ? '正在提交…' : '提交回答'}</button>
              <button type="button" onClick={() => respond('later')}>稍后再答</button>
              <button type="button" onClick={() => respond('skip')}>跳过</button>
            </div>
          </fieldset>
        </form>
      </div>}
  </section>;
}
