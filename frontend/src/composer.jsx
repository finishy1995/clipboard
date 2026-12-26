import { memo, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { diaryTemplate, todayLabel } from './dates.js';
import { byteLength, formatBytes, isImageFile } from './format.js';
import { MAX_TEXT_BYTES } from './composer-draft.js';
import { createQuickPhoto } from './images.js';
import { fileOf } from './uploads.js';
import { Icon, Modal, useWorkspace } from './shared.jsx';

function Camera({ close, draft }) {
  const { notify } = useWorkspace();
  const video = useRef();
  const [ready, setReady] = useState(false);
  const [capturing, setCapturing] = useState(false);
  useEffect(() => {
    let cancelled = false;
    let stream;
    const stop = () => stream?.getTracks().forEach(track => track.stop());
    async function start() {
      try {
        if (!navigator.mediaDevices?.getUserMedia) throw new Error('当前浏览器不支持网页相机，请通过“添加文件”选择照片');
        stream = await navigator.mediaDevices.getUserMedia({
          audio: false, video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 960 } },
        });
        if (cancelled) { stop(); return; }
        video.current.srcObject = stream;
        await video.current.play();
        if (!cancelled) setReady(true);
      } catch (error) {
        if (cancelled) return;
        notify(error.name === 'NotAllowedError' ? '请允许浏览器使用摄像头后重试' : error.message, true);
        close();
      }
    }
    start();
    window.addEventListener('pagehide', stop);
    return () => {
      cancelled = true;
      stop();
      window.removeEventListener('pagehide', stop);
    };
  }, []);
  async function capture() {
    setCapturing(true);
    try {
      const source = video.current;
      const photo = await createQuickPhoto(source, source.videoWidth, source.videoHeight);
      close();
      if (draft.addFiles([photo.file], true) && await draft.save()) notify('快速照片已上传');
    } catch (error) {
      notify(error.message, true);
      close();
    }
  }
  return <Modal title="快速拍照" onClose={close}>
    <video id="camera-preview" ref={video} autoPlay muted playsInline />
    <p>{ready ? '照片会缩小后与当前草稿一起保存。' : '正在打开摄像头…'}</p>
    <div className="actions end">
      <button type="button" onClick={close}>取消</button>
      <button type="button" className="primary" disabled={!ready || capturing} onClick={capture}>拍照并上传</button>
    </div>
  </Modal>;
}

export const Composer = memo(function Composer({ draft, active, onCamera }) {
  const state = useSyncExternalStore(draft.subscribe, draft.getSnapshot);
  const { setImage } = useWorkspace();
  const [camera, setCamera] = useState(false);
  const [dragging, setDragging] = useState(false);
  const input = useRef();
  const editor = useRef();
  const busy = state.saving || !state.ready;
  const size = useMemo(() => byteLength(state.text), [state.text]);

  function toggleCamera(open) {
    setCamera(open);
    onCamera(open);
  }
  useEffect(() => { if (!active && camera) toggleCamera(false); }, [active, camera]);

  function diary() {
    if (state.text.trim() && !window.confirm('用日记模板替换当前文字吗？')) return;
    const { text, cursor } = diaryTemplate();
    draft.setText(text);
    editor.current.focus();
    requestAnimationFrame(() => editor.current.setSelectionRange(cursor, cursor));
  }

  return <section className={`card composer${dragging ? ' dragging' : ''}`} aria-labelledby="composer-title"
    onDragOver={event => {
      if (!event.dataTransfer.types.includes('Files')) return;
      event.preventDefault();
      if (!busy) setDragging(true);
    }}
    onDragLeave={event => { if (!event.currentTarget.contains(event.relatedTarget)) setDragging(false); }}
    onDrop={event => {
      if (!event.dataTransfer.files.length) return;
      event.preventDefault();
      setDragging(false);
      if (!busy) draft.addFiles(event.dataTransfer.files);
    }}>
    <header className="composer-head">
      <h1 id="composer-title">记录此刻</h1>
      <span className="muted">{todayLabel()}</span>
    </header>
    <textarea id="content" ref={editor} aria-label="记录想法" placeholder="写下此刻的想法……"
      value={state.text} readOnly={busy} onChange={event => draft.setText(event.target.value)}
      onPaste={event => {
        if (!event.clipboardData.files.length) return;
        event.preventDefault();
        if (!busy) draft.addFiles(event.clipboardData.files);
      }}
      onKeyDown={event => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter' && !event.nativeEvent.isComposing && event.keyCode !== 229) {
          event.preventDefault();
          draft.save();
        }
      }} />
    {!!state.files.length && <ul className="draft-files" aria-label="待保存的文件">
      {state.files.map(item => {
        const file = fileOf(item);
        return <li className="draft-file attachment-card" key={item.key}>
          {item.previewUrl ? <button type="button" className="draft-image" aria-label={`查看大图：${item.source.name}`}
            onClick={() => setImage(item.previewUrl)}>
            <img src={item.previewUrl} alt="" /></button> : <span className="file-icon"><Icon name="file" /></span>}
          <div className="file-info">
            {!item.previewUrl && <span className="file-name">
              {isImageFile(item.source.type, item.source.name) ? '图片' : item.source.name}</span>}
            <small className="file-size">{file === item.source ? formatBytes(file.size) :
              `${formatBytes(item.source.size)} → ${formatBytes(file.size)}`}</small>
            {(state.saving || item.sent > 0 || item.fileId) && <progress aria-label={`${item.source.name}上传进度`}
              value={item.fileId ? file.size || 1 : item.sent || 0} max={file.size || 1} />}
          </div>
          {item.compressible && <label className="original"><input type="checkbox"
            checked={item.variant ? item.variant === 'source' : item.original}
            disabled={busy || Boolean(item.variant)} onChange={event => draft.useOriginal(item, event.target.checked)} /> 原图</label>}
          <button type="button" className="icon-button" aria-label={`移除 ${item.source.name}`}
            disabled={busy} onClick={() => draft.remove(item)}><Icon name="close" /></button>
        </li>;
      })}
    </ul>}
    <div className="composer-footer">
      <div className="actions composer-tools">
        <button type="button" disabled={busy} onClick={() => input.current.click()}><Icon name="clip" />添加文件</button>
        <button type="button" disabled={busy} aria-label="快速拍照上传" onClick={() => toggleCamera(true)}><Icon name="camera" />拍照</button>
        <button type="button" id="diary-button" disabled={busy} onClick={diary}><Icon name="note" />日记模板</button>
      </div>
      <div className="actions save-tools">
        <small className={`text-size${size > MAX_TEXT_BYTES ? ' error' : ''}`}>{formatBytes(size)} / 200 KB</small>
        <button type="button" id="save-button" className="primary" disabled={busy} onClick={draft.save}>{state.label}</button>
      </div>
    </div>
    <input ref={input} id="file-input" type="file" multiple hidden onChange={event => {
      draft.addFiles(event.target.files);
      event.target.value = '';
    }} />
    {camera && <Camera close={() => toggleCamera(false)} draft={draft} />}
  </section>;
});
