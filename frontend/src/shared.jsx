import { createContext, useContext, useEffect, useId, useRef, useState } from 'react';
import { fileUrl } from './api.js';
import { formatBytes, PREVIEW_TYPES } from './format.js';

export const Workspace = createContext(null);
export const useWorkspace = () => useContext(Workspace);

export function Icon({ name }) {
  const paths = {
    memory: 'M5 4h14v16H5z M8 8h8 M8 12h8 M8 16h5',
    record: 'M12 5H5v14h14v-7 M10 14l1-4 7-7 3 3-7 7z',
    target: 'M4 6h16v14H4z M4 10h16 M8 3v5 M16 3v5 M8 14h2 M14 14h2',
    left: 'm14 6-6 6 6 6',
    right: 'm10 6 6 6-6 6',
    clip: 'M8 13l6-6a3 3 0 0 1 4 4l-8 8a5 5 0 0 1-7-7l8-8 M7 15a1.5 1.5 0 0 0 2 2l7-7',
    camera: 'M3 7h5l2-3h4l2 3h5v13H3z M15 13a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z',
    close: 'm6 6 12 12 M18 6 6 18',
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
          onClick={() => setImage({ src: fileUrl(file), name: file.name })}>
          <img src={fileUrl(file)} alt={file.name} loading="lazy" decoding="async" />
        </button>
        <figcaption><span className="file-name"><Highlight text={file.name} query={query} /></span>
          <a href={fileUrl(file, true)}>下载</a></figcaption>
      </figure>)}</div>}
    {others.map(file => <div className="attachment-card" key={file.id}>
      <Icon name="clip" />
      <div className="file-info"><span className="file-name"><Highlight text={file.name} query={query} /></span>
        <small>{formatBytes(file.size)}</small></div>
      {INLINE_TYPES.has(file.mimeType) && file.storageTier !== 'oss' &&
        <a href={fileUrl(file)} target="_blank" rel="noreferrer">预览</a>}
      <a href={fileUrl(file, true)}>下载</a>
    </div>)}
  </div>;
}

export function ImageViewer({ image, close }) {
  const [zoom, setZoom] = useState(1);
  return <Modal id="image-viewer" title={image.name} onClose={close} className="image-dialog">
    <div className="image-stage"><img src={image.src} alt={image.name}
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
    {doc.content && <pre><Highlight text={doc.content} query={query} /></pre>}
    <Attachments files={doc.files} query={query} />
  </>;
}
