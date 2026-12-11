// Shared app state: the current route, the session, live updates and toasts.

export const route = $state({ path: location.pathname, search: location.search });
export const session = $state({ checked: false, loggedIn: false, passwordSet: true, version: '' });
export const live = $state({ jobs: [], devicesRev: '', eventsRev: '', workerAlive: true, dryRun: true, connected: false });
export const toasts = $state({ items: [] });
// Suggestions waiting on the Review page (shown as a count on its tab).
export const reviewInfo = $state({ suggestions: 0 });

// ── routing ─────────────────────────────────────────────────────────────────
function sync() {
  route.path = location.pathname;
  route.search = location.search;
}

export function navigate(href, { replace = false } = {}) {
  history[replace ? 'replaceState' : 'pushState']({}, '', href);
  sync();
  window.scrollTo(0, 0);
}

export function query() {
  return new URLSearchParams(route.search);
}

export function setQuery(params) {
  const q = new URLSearchParams(route.search);
  for (const [k, v] of Object.entries(params)) {
    if (v === null || v === undefined || v === '') q.delete(k);
    else q.set(k, String(v));
  }
  const s = q.toString();
  navigate(location.pathname + (s ? `?${s}` : ''), { replace: true });
}

window.addEventListener('popstate', sync);
document.addEventListener('click', (e) => {
  const a = e.target instanceof Element ? e.target.closest('a') : null;
  if (!a || a.target || a.hasAttribute('download') || e.defaultPrevented) return;
  if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  const url = new URL(a.href, location.href);
  if (url.origin !== location.origin || url.pathname.startsWith('/api/')) return;
  e.preventDefault();
  navigate(url.pathname + url.search + url.hash);
});

// ── API ─────────────────────────────────────────────────────────────────────
export class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

async function request(method, path, body) {
  const opts = { method, credentials: 'same-origin', headers: { 'X-Archivist': '1' } };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let res;
  try {
    res = await fetch(path, opts);
  } catch {
    throw new ApiError("Can't reach Archivist. Is the server on, and are you on the same network?", 0, null);
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    /* empty or non-JSON body */
  }
  if (res.status === 401 && data?.code) {
    session.loggedIn = false;
    if (data.code === 'no_password') session.passwordSet = false;
  }
  if (!res.ok) throw new ApiError(data?.error || `Request failed (${res.status})`, res.status, data);
  return data;
}

export const api = {
  get: (p) => request('GET', p),
  post: (p, b = {}) => request('POST', p, b),
  patch: (p, b) => request('PATCH', p, b),
  put: (p, b) => request('PUT', p, b),
};

export async function checkSession() {
  try {
    const s = await api.get('/api/auth/state');
    session.passwordSet = s.password_set;
    session.loggedIn = s.logged_in;
    session.version = s.version;
  } catch (e) {
    session.loggedIn = false;
  }
  session.checked = true;
}

// ── live updates (Server-Sent Events) ───────────────────────────────────────
let es = null;
export function startLive() {
  if (es) return;
  es = new EventSource('/api/stream');
  es.onmessage = (m) => {
    const d = JSON.parse(m.data);
    live.jobs = d.jobs;
    live.devicesRev = JSON.stringify(d.devices);
    live.eventsRev = JSON.stringify(d.events);
    live.workerAlive = d.worker_alive;
    live.dryRun = d.dry_run !== false;
    live.connected = true;
  };
  es.onerror = () => {
    live.connected = false; // the browser reconnects by itself
  };
}
export function stopLive() {
  es?.close();
  es = null;
}

// ── toasts ──────────────────────────────────────────────────────────────────
// A toast can carry one action, e.g. { label: 'Undo', run: () => … }.
let nextToast = 1;
export function toast(text, tone = 'neutral', ms = 5000, action = null) {
  const id = nextToast++;
  toasts.items.push({ id, text, tone, action });
  setTimeout(() => dismissToast(id), ms);
  return id;
}
export function dismissToast(id) {
  const i = toasts.items.findIndex((t) => t.id === id);
  if (i >= 0) toasts.items.splice(i, 1);
}
