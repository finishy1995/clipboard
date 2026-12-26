import { api, request } from './api.js';

const UPLOAD_RETRIES = 5;
const CHUNK_TIMEOUT_MS = 30000;

export function fileOf(item) {
  const useCompressed = item.variant
    ? item.variant === 'compressed'
    : Boolean(item.compressed) && !item.original;
  return useCompressed ? item.compressed : item.source;
}

async function uploadChunk(uploadId, offset, chunk) {
  let lastError;
  for (let attempt = 0; attempt < UPLOAD_RETRIES; attempt += 1) {
    if (attempt) await new Promise(resolve => setTimeout(resolve, 1000 * 2 ** (attempt - 1)));
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), CHUNK_TIMEOUT_MS);
    try {
      const response = await request(`/api/uploads/${encodeURIComponent(uploadId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/octet-stream', 'Upload-Offset': String(offset) },
        body: chunk,
        signal: controller.signal,
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok) return data.received;
      // The server already has these bytes (a lost response); resume from its offset.
      if (response.status === 409 && typeof data.received === 'number') return data.received;
      lastError = new Error(data.error || `文件分片上传失败（${response.status}）`);
      lastError.status = response.status;
      if (response.status < 500) throw lastError;
    } catch (error) {
      lastError = error;
      if (error.status && error.status < 500) throw error;
    } finally {
      clearTimeout(timer);
    }
  }
  throw lastError;
}

async function resumeUpload(item) {
  if (!item.uploadId) return null;
  try {
    return await api(`/api/uploads/${encodeURIComponent(item.uploadId)}`);
  } catch (error) {
    if (error.status === 404 || error.data?.code === 'upload_route_changed') return null;
    throw error;
  }
}

function putOssFile(upload, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(upload.method, upload.url);
    xhr.timeout = 10 * 60 * 1000;
    for (const [name, value] of Object.entries(upload.headers)) {
      // The browser sets Content-Length from the Blob and Host from the URL.
      if (!['content-length', 'host'].includes(name.toLowerCase())) xhr.setRequestHeader(name, value);
    }
    xhr.upload.onprogress = event => onProgress(event.loaded);
    xhr.onload = () => resolve(xhr.status);
    xhr.onerror = xhr.ontimeout = () => reject(new Error('OSS 上传连接中断'));
    xhr.send(file);
  });
}

async function completeOssUpload(path) {
  try {
    return await api(`${path}/complete`, { method: 'POST' });
  } catch (error) {
    if (error.data?.code === 'oss_object_missing') return null;
    throw error;
  }
}

async function uploadOssFile(path, signed, file, onProgress) {
  if (!signed) {
    const done = await completeOssUpload(path);
    if (done) return done;
  }
  for (let attempt = 0; attempt < 2; attempt += 1) {
    if (!signed) signed = (await api(`${path}/renew`, { method: 'POST' })).upload;
    await onProgress(0);
    const status = await putOssFile(signed, file, onProgress);
    // An existing object can mean the first PUT succeeded and its response was lost.
    const done = await completeOssUpload(path);
    if (done) return done;
    if (status !== 403 || attempt) {
      throw Object.assign(new Error(`OSS 上传未完成（${status}）`), { status });
    }
    signed = null;
  }
}

async function uploadFile(item, onProgress) {
  const file = fileOf(item);
  let info = await resumeUpload(item);
  if (!info) {
    const created = await api('/api/uploads', {
      method: 'POST',
      json: { filename: file.name, size: file.size, mimeType: file.type },
    });
    item.uploadId = created.uploadId;
    item.chunkSize = created.chunkSize ?? null;
    item.uploadCreatedAt = Date.now();
    info = created;
    await onProgress(0, true);
  }
  const path = `/api/uploads/${encodeURIComponent(item.uploadId)}`;
  if (info.storageTier === 'oss') {
    const done = await uploadOssFile(path, info.upload, file, onProgress);
    item.fileId = done.file.id;
    onProgress(file.size, true);
    return;
  }
  let offset = info.received;
  while (offset < file.size) {
    const chunk = file.slice(offset, Math.min(offset + item.chunkSize, file.size));
    offset = await uploadChunk(item.uploadId, offset, chunk);
    onProgress(offset);
  }
  const done = await api(`${path}/complete`, { method: 'POST' });
  item.fileId = done.file.id;
  onProgress(file.size, true);
}

export async function uploadFiles(files, onProgress) {
  // Overlap two independent transfers, keeping each file's chunks sequential.
  // On failure let the other upload settle before unlocking the draft for edits.
  const pending = files.filter(item => !item.fileId);
  let failure;
  async function run() {
    while (!failure && pending.length) {
      const item = pending.shift();
      try {
        await uploadFile(item, (sent, checkpoint) => onProgress(item, sent, checkpoint));
      } catch (error) {
        failure ||= error;
      }
    }
  }
  await Promise.all([run(), run()]);
  if (failure) throw failure;
}
