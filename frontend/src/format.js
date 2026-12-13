const encoder = new TextEncoder();

export function displayContent(doc) {
  if (doc.source?.kind !== 'google_calendar') return doc.content;
  // The worker has already converted these times to the server's calendar zone.
  return doc.content.replace(/\n((?:开始|结束)：\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(?:Z|[+-]\d\d:\d\d)(?=\n|$)/g,
    '\n$1 $2');
}

export function byteLength(text) {
  return encoder.encode(text).length;
}

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

const timestamp = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
});

export function formatTime(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return timestamp.format(date);
}

const clock = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const startOfDay = date => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();

export function formatShortTime(value, now = new Date()) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const time = clock.format(date);
  const days = Math.round((startOfDay(now) - startOfDay(date)) / 86400000);
  if (days === 0) return `今天 ${time}`;
  if (days === 1) return `昨天 ${time}`;
  const day = `${date.getMonth() + 1}月${date.getDate()}日 ${time}`;
  return date.getFullYear() === now.getFullYear() ? day : `${date.getFullYear()}年${day}`;
}

export function randomKey() {
  return "web-" + (crypto.randomUUID?.() || `${Date.now()}-${Math.random()}`).replace(/[^A-Za-z0-9-]/g, "");
}

export const PREVIEW_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif', 'image/avif']);

export function isImageFile(mimeType, name) {
  if (mimeType.startsWith('image/')) return true;
  return (!mimeType || mimeType === 'application/octet-stream') &&
    /\.(jpe?g|png|gif|webp|avif|heic|heif|bmp|tiff?|svg|ico)$/i.test(name);
}
