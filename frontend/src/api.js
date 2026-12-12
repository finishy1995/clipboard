const TOKEN_KEY = 'memory-api-token';
const listeners = new Set();
let reachable = navigator.onLine;

function setReachable(value) {
  if (value === reachable) return;
  reachable = value;
  for (const listener of listeners) listener(value);
}

export function watchReachability(listener) {
  listener(reachable);
  listeners.add(listener);
  return () => listeners.delete(listener);
}

window.addEventListener('offline', () => setReachable(false));

function storedToken() {
  return localStorage.getItem(TOKEN_KEY) || "";
}

function rememberToken(token) {
  localStorage.setItem(TOKEN_KEY, token);
  // The cookie lets <img> and download links authenticate without headers.
  const secure = location.protocol === "https:" ? "; Secure" : "";
  document.cookie = `memory_token=${encodeURIComponent(token)}; path=/; max-age=31536000; SameSite=Strict${secure}`;
}

function askForToken() {
  const token = window.prompt("此 Memory 需要 API Token，请输入：", storedToken());
  if (!token) return false;
  rememberToken(token.trim());
  return true;
}

export async function request(path, options = {}, retried = false) {
  const headers = { "X-Memory-Client": "web", ...(options.headers || {}) };
  const token = storedToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  let response;
  try {
    response = await fetch(path, { ...options, cache: "no-store", headers });
    setReachable(true);
  } catch (error) {
    if (options.signal?.aborted) throw error;
    setReachable(false);
    throw new Error(navigator.onLine ? '暂时无法连接服务器，请稍后重试' : '当前设备没有网络');
  }
  if (response.status === 401 && !retried && askForToken()) {
    return request(path, options, true);
  }
  return response;
}

export async function api(path, options = {}) {
  const init = { ...options };
  if (init.json !== undefined) {
    init.body = JSON.stringify(init.json);
    init.headers = { "Content-Type": "application/json", ...(init.headers || {}) };
    delete init.json;
  }
  const response = await request(path, init);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || `请求失败（${response.status}）`);
    error.status = response.status;
    error.data = data;
    throw error;
  }
  return data;
}
if (storedToken()) rememberToken(storedToken());

export const documentPath = id => `/api/documents/${encodeURIComponent(id)}`;

export function fileUrl(file, download = false) {
  return `/api/files/${encodeURIComponent(file.id)}/content${download ? '?download=1' : ''}`;
}
