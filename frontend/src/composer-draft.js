import { api, request } from './api.js';
import { draftStore } from './draft.js';
import { byteLength, PREVIEW_TYPES, randomKey } from './format.js';
import { compressImage } from './images.js';
import { fileOf, uploadFiles } from './uploads.js';

export const MAX_TEXT_BYTES = 200 * 1024;
const MAX_FILE_BYTES = 100 * 1024 * 1024;
const INLINE_IMAGE_BYTES = 1024 * 1024;
const MAX_FILES = 20;
const DRAFT_UPLOAD_MAX_AGE_MS = 20 * 60 * 60 * 1000;
const COMPRESSIBLE_TYPES = new Set(['image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif', 'image/avif']);

function draftFile(source, fields) {
  return {
    key: randomKey(), source, compressible: COMPRESSIBLE_TYPES.has(source.type), original: false,
    compressed: undefined, variant: null, uploadId: null, fileId: null, chunkSize: null, sent: 0,
    uploadCreatedAt: null, ...fields,
    previewUrl: PREVIEW_TYPES.has(source.type) ? URL.createObjectURL(source) : '',
  };
}

function asFile(blob, name, type) {
  return blob instanceof File ? blob : new File([blob], name, { type });
}

function singleImage(text, files) {
  // FormData normalizes line endings. Keep multiline text and existing sessions
  // on the JSON path, and reserve single-request uploads for one small image.
  if (files.length !== 1 || files[0].uploadId || files[0].fileId || /[\r\n]/.test(text)) return null;
  const file = fileOf(files[0]);
  if (!file.type.startsWith('image/') || file.size > INLINE_IMAGE_BYTES) return null;
  const body = new FormData();
  body.append('content', text);
  body.append('files', file);
  return body;
}

export function createComposerDraft(notify, onSave) {
  let state = { ready: false, text: '', files: [], saving: false, label: '记录' };
  let pendingSave = null;
  let retryWhenOnline = false;
  let writes = Promise.resolve();
  let queuedMeta = null;
  let compression = Promise.resolve();
  let warned = false;
  const listeners = new Set();

  function update(fields = {}) {
    state = { ...state, ...fields };
    for (const listener of listeners) listener();
  }

  function queue(write) {
    // Never move a metadata snapshot across a blob write, removal or clear.
    queuedMeta = null;
    writes = writes.then(write).catch(() => {
      if (!warned) notify('无法在此设备保存草稿，刷新前请先提交', true);
      warned = true;
    });
    return writes;
  }

  function persistMeta() {
    const meta = {
      text: state.text, pendingSave,
      files: state.files.map(item => ({
        key: item.key, name: item.source.name, type: item.source.type, variant: item.variant,
        compressedName: item.compressed?.name,
        compressible: item.compressible, original: item.original, uploadId: item.uploadId,
        fileId: item.fileId, chunkSize: item.chunkSize, sent: item.sent, uploadCreatedAt: item.uploadCreatedAt,
      })),
    };
    // While IndexedDB is busy only the newest consecutive snapshot needs to run.
    if (queuedMeta) {
      queuedMeta.value = meta;
      return writes;
    }
    const snapshot = { value: meta };
    queue(() => {
      if (queuedMeta === snapshot) queuedMeta = null;
      return draftStore.put('meta', snapshot.value);
    });
    queuedMeta = snapshot;
    return writes;
  }

  function persistFile(item) {
    const blobs = { source: item.source, compressed: item.compressed };
    return queue(() => draftStore.put(`file:${item.key}`, blobs));
  }

  function compress(item) {
    if (item.variant || item.compressed !== undefined || !item.compressible) return;
    item.compressing ||= compression = compression.then(async () => {
      if (!state.files.includes(item) || item.variant === 'source') return;
      item.compressed = await compressImage(item.source);
      if (state.files.includes(item)) {
        persistFile(item);
        update();
      }
    });
    return item.compressing;
  }

  async function restore() {
    try {
      const meta = await draftStore.get('meta');
      if (!meta) return;
      const files = [];
      const savedFiles = (meta.files || []).slice(0, MAX_FILES);
      const stored = await Promise.all(savedFiles.map(saved => draftStore.get(`file:${saved.key}`)));
      for (const [index, saved] of savedFiles.entries()) {
        const blobs = stored[index];
        if (!blobs?.source) continue;
        const fresh = saved.uploadCreatedAt && Date.now() - saved.uploadCreatedAt < DRAFT_UPLOAD_MAX_AGE_MS;
        const compressed = blobs.compressed
          ? asFile(blobs.compressed, saved.compressedName || saved.name, 'image/jpeg') : blobs.compressed;
        files.push(draftFile(asFile(blobs.source, saved.name, saved.type), {
          key: saved.key, compressed, compressible: Boolean(saved.compressible), original: Boolean(saved.original),
          variant: saved.variant === 'compressed' && !compressed ? null : saved.variant,
          fileId: saved.fileId,
          ...(fresh ? {
            uploadId: saved.uploadId, chunkSize: saved.chunkSize, sent: saved.sent || 0,
            uploadCreatedAt: saved.uploadCreatedAt,
          } : {}),
        }));
      }
      pendingSave = meta.pendingSave || null;
      update({ text: meta.text || '', files });
      for (const item of files) compress(item);
      if (meta.text?.trim() || files.length) notify('已恢复草稿，可以继续保存');
    } catch {
      notify('无法读取此设备的草稿', true);
    } finally {
      update({ ready: true });
    }
  }

  function setText(text) {
    if (state.saving || !state.ready) return;
    update({ text });
    persistMeta();
  }

  function addFiles(rawFiles, keepOriginal = false) {
    if (state.saving || !state.ready) return 0;
    const files = [...state.files];
    const added = [];
    for (const raw of rawFiles) {
      if (files.length >= MAX_FILES) {
        notify(`每条记录最多 ${MAX_FILES} 个文件`, true);
        break;
      }
      if (raw.size > MAX_FILE_BYTES) {
        notify('单个文件不能超过 100 MB', true);
        continue;
      }
      const ext = (raw.type.split('/')[1] || 'bin').replace(/[^a-z0-9]/gi, '').slice(0, 5) || 'bin';
      const source = raw.name ? raw : new File([raw], `clipboard-${Date.now()}.${ext}`, { type: raw.type });
      const item = draftFile(source, keepOriginal ? { compressible: false, variant: 'source' } : {});
      files.push(item);
      added.push(item);
      persistFile(item);
    }
    update({ files });
    persistMeta();
    for (const item of added) compress(item);
    return added.length;
  }

  function remove(item) {
    if (state.saving) return;
    if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
    if (item.uploadId && !item.fileId) {
      request(`/api/uploads/${encodeURIComponent(item.uploadId)}`, { method: 'DELETE', keepalive: true }).catch(() => {});
    }
    update({ files: state.files.filter(file => file !== item) });
    persistMeta();
    queue(() => draftStore.delete(`file:${item.key}`));
  }

  function useOriginal(item, original) {
    if (state.saving || item.variant) return;
    item.original = original;
    update();
    persistMeta();
  }

  async function save() {
    const { text, files } = state;
    if (!state.ready || state.saving) return false;
    if (!text.trim() && !files.length) {
      notify('请先记录想法或添加文件', true);
      return false;
    }
    if (byteLength(text) > MAX_TEXT_BYTES) {
      notify('文字不能超过 200 KB', true);
      return false;
    }
    retryWhenOnline = false;
    const compressing = files.some(item =>
      item.compressible && !item.original && !item.variant && item.compressed === undefined);
    update({ saving: true, label: compressing ? '正在压缩图片…' : files.length ? '正在上传…' : '正在保存…' });
    try {
      for (const item of files) {
        if (item.variant) continue;
        if (!item.original) await compress(item);
        item.variant = !item.original && item.compressed ? 'compressed' : 'source';
      }
      const body = singleImage(text, files);
      if (body) update({ label: '正在上传…' });
      if (files.length && !body) {
        const total = files.reduce((sum, item) => sum + fileOf(item).size, 0) || 1;
        let lastSnapshot = 0;
        await uploadFiles(files, (item, sent, checkpoint) => {
          item.sent = sent;
          const done = files.reduce((sum, file) => sum + (file.fileId ? fileOf(file).size : file.sent), 0);
          update({ label: `正在上传 ${Math.min(100, Math.round(done / total * 100))}%` });
          // Resume always reads the server offset. Persist session IDs and completion
          // immediately, without writing the whole draft on every progress event.
          if (!checkpoint && Date.now() - lastSnapshot < 500) return;
          lastSnapshot = Date.now();
          return persistMeta();
        });
      }
      const fileIds = files.map(item => item.fileId);
      const signature = body ? JSON.stringify([text, 'image', files[0].key, files[0].variant])
        : JSON.stringify([text, fileIds]);
      // A retried request with a lost response must reuse the same key.
      if (pendingSave?.signature !== signature) pendingSave = { signature, key: randomKey() };
      await persistMeta();
      if (files.length && !body) update({ label: '正在保存…' });
      const { document } = await api('/api/ingest?receipt=true', {
        method: 'POST', headers: { 'Idempotency-Key': pendingSave.key },
        ...(body ? { body } : { json: { content: text, fileIds } }),
      });
      if (!document?.id || !document.versionId) {
        notify('未收到保存确认，草稿已保留，请重试', true);
        return false;
      }
      pendingSave = null;
      for (const item of files) if (item.previewUrl) URL.revokeObjectURL(item.previewUrl);
      await queue(() => draftStore.clear());
      update({ text: '', files: [] });
      onSave(document);
      notify(files.length ? `已存入 Memory（${files.length} 个文件）` : '记忆已存入 Memory');
      return true;
    } catch (error) {
      if (error.data?.code === 'attachment_expired') {
        const item = files.find(candidate => candidate.fileId === error.data.fileId);
        if (item) {
          Object.assign(item, { fileId: null, uploadId: null, sent: 0, uploadCreatedAt: null });
          persistMeta();
        }
      }
      retryWhenOnline = !error.status;
      notify(error.status ? error.message : '网络不稳定，上传已暂停。联网后会自动继续，也可以再点“记录”', true);
      return false;
    } finally {
      update({ saving: false, label: '记录' });
    }
  }

  return {
    getSnapshot: () => state,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    restore, setText, addFiles, remove, useOriginal, save,
    retry: () => { if (retryWhenOnline && !state.saving) save(); },
  };
}
