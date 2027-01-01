import { createContext, useContext, useEffect, useId, useRef, useState } from 'react';
import { fileUrl } from './api.js';
import { displayContent, formatBytes, isImageFile, PREVIEW_TYPES } from './format.js';

export const Workspace = createContext(null);
export const useWorkspace = () => useContext(Workspace);

export function Icon({ name }) {
  const paths = {
    assistant: 'M6 18 3 21V7a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3H6Z M8 11h.1m3.9 0h.1m3.9 0h.1',
    send: 'M12 20V4 m-7 7 7-7 7 7',
    review: 'M4 4h16v16H4z M8 15v-3 M12 15V8 M16 15v-5',
    project: 'M3 6a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z M12 11v6m-3-3h6',
    memory: 'M12 3 3 7.5l9 4.5 9-4.5z M3 12l9 4.5 9-4.5 M3 16.5 12 21l9-4.5',
    record: 'M11 4H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5 M17.5 3.5a2.1 2.1 0 0 1 3 3L12 15l-4 1 1-4z',
    target: 'M7 3v3 M17 3v3 M4 9.5h16 M6 5h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z M8 13.5h2 M14 13.5h2 M8 17h2',
    settings: 'M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10 M11 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M17 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M11 18a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
    left: 'm14 6-6 6 6 6',
    right: 'm10 6 6 6-6 6',
    clip: 'M21 11 12.3 19.7a5.7 5.7 0 0 1-8-8L13 3a3.8 3.8 0 0 1 5.4 5.4l-8.7 8.7a1.9 1.9 0 0 1-2.7-2.7L15 6.4',
    camera: 'M22 18a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2h3l2-3h6l2 3h3a2 2 0 0 1 2 2z M15.5 13a3.5 3.5 0 1 1-7 0 3.5 3.5 0 0 1 7 0Z',
    close: 'm6 6 12 12 M18 6 6 18',
    note: 'M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z M14 3v5h5 M9 13h6 M9 17h4',
    file: 'M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z M14 3v5h5',
    copy: 'M10 9h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-9a1 1 0 0 1-1-1V10a1 1 0 0 1 1-1Z M6 15H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h9a1 1 0 0 1 1 1v1',
    edit: 'M12 20h8 M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z',
    pin: 'M12 16v5 M8 3h8 M9.5 3v6.5L6 14v2h12v-2l-3.5-4.5V3',
    history: 'M3.5 12a8.5 8.5 0 1 0 2.5-6L3.5 8.5 M3.5 3.5v5h5 M12 7.5V12l3 2',
    postpone: 'M20 10a9 9 0 1 0-10 11 M12 7v5l2 1 M14 18h8m-3-3 3 3-3 3',
    search: 'M11 18.5a7.5 7.5 0 1 0 0-15 7.5 7.5 0 0 0 0 15Z M20.5 20.5l-4.2-4.2',
    refresh: 'M20.5 12a8.5 8.5 0 0 1-14.7 5.8L3.5 15.5 M3.5 20.5v-5h5 M3.5 12a8.5 8.5 0 0 1 14.7-5.8l2.3 2.3 M20.5 3.5v5h-5',
    download: 'M12 3.5v11 M7 10l5 5 5-5 M5 20.5h14',
    sparkle: 'M12 3.5l1.7 4.8 4.8 1.7-4.8 1.7L12 16.5l-1.7-4.8L5.5 10l4.8-1.7z M18.5 15l.7 1.8 1.8.7-1.8.7-.7 1.8-.7-1.8-1.8-.7 1.8-.7z',
  };
  return <svg aria-hidden="true" width="19" height="19" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name]} /></svg>;
}

export function Arrow({ direction, label, ...props }) {
  return <button type="button" className="icon-button" aria-label={label} title={label} {...props}>
    <Icon name={direction} />
  </button>;
}

export function Modal({ title, onClose, children, className = '', id }) {
  const ref = useRef();
  const titleId = useId();
  useEffect(() => {
    const dialog = ref.current;
    const trigger = document.activeElement;
    dialog.showModal();
    return () => {
      dialog.close();
      if (trigger?.isConnected) trigger.focus({ preventScroll: true });
    };
  }, []);
  return <dialog ref={ref} id={id} className={className} aria-labelledby={titleId}
    onCancel={event => { event.preventDefault(); onClose(); }}>
    <header className="dialog-header">
      <h2 id={titleId}>{title}</h2>
      <button type="button" className="icon-button" aria-label="关闭" onClick={onClose}><Icon name="close" /></button>
    </header>
    {children}
  </dialog>;
}

export function ReadState({ error, retry, empty }) {
  if (error) return <div className="read-state"><p role="alert">{error.message || '读取失败'}</p>
    <button type="button" onClick={retry}>重试</button></div>;
  if (empty) return <p className="read-state" role="status">{empty}</p>;
  return <p className="read-state" role="status">正在读取…</p>;
}

export function Highlight({ text, query }) {
  if (!query) return text;
  const terms = [...new Set(query.split(/\s+/).filter(Boolean))].sort((a, b) => b.length - a.length);
  if (!terms.length) return text;
  const expression = new RegExp('(' + terms.map(term => term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')', 'giu');
  return text.split(expression).map((part, index) => index % 2 ? <mark key={index}>{part}</mark> : part);
}

const INLINE_TYPES = new Set([
  ...PREVIEW_TYPES, 'image/heic', 'application/pdf', 'text/plain',
  'video/mp4', 'video/quicktime', 'video/webm', 'audio/mpeg', 'audio/mp4', 'audio/wav',
]);

export function Attachments({ files, query }) {
  const { setImage } = useWorkspace();
  if (!files.length) return null;
  const images = files.filter(file => PREVIEW_TYPES.has(file.mimeType) && file.storageTier !== 'oss');
  const others = files.filter(file => !images.includes(file));
  return <div className="attachments">
    {!!images.length && <div className="image-grid">{images.map(file =>
      <figure key={file.id} className="image-tile">
        <button type="button" aria-label={`查看大图：${file.name}`}
          onClick={() => setImage(fileUrl(file))}>
          <img src={fileUrl(file)} alt="" loading="lazy" decoding="async" />
        </button>
        <figcaption><a href={fileUrl(file, true)}>下载</a></figcaption>
      </figure>)}</div>}
    {others.map(file => <div className="attachment-card" key={file.id}>
      <span className="file-icon"><Icon name="file" /></span>
      <div className="file-info"><span className="file-name">{isImageFile(file.mimeType, file.name) ? '图片' :
        <Highlight text={file.name} query={query} />}</span>
        <small>{formatBytes(file.size)}</small></div>
      <span className="file-links">
        {INLINE_TYPES.has(file.mimeType) && file.storageTier !== 'oss' &&
          <a href={fileUrl(file)} target="_blank" rel="noreferrer">预览</a>}
        <a href={fileUrl(file, true)}>下载</a>
      </span>
    </div>)}
  </div>;
}

export function ImageViewer({ src, close }) {
  const [zoom, setZoom] = useState(1);
  return <Modal id="image-viewer" title="图片预览" onClose={close} className="image-dialog">
    <div className="image-stage"><img src={src} alt="大图"
      style={zoom === 1 ? undefined : { width: `${zoom * 100}%`, maxHeight: 'none', maxWidth: 'none' }} /></div>
    <div className="actions end">
      <button type="button" aria-label="缩小图片" disabled={zoom <= 1} onClick={() => setZoom(zoom - 0.5)}>−</button>
      <button type="button" onClick={() => setZoom(1)}>复位</button>
      <button type="button" aria-label="放大图片" disabled={zoom >= 4} onClick={() => setZoom(zoom + 0.5)}>＋</button>
    </div>
  </Modal>;
}

export function DocumentContent({ doc, query }) {
  return <>
    {doc.content && <pre><Highlight text={displayContent(doc)} query={query} /></pre>}
    <Attachments files={doc.files} query={query} />
  </>;
}
