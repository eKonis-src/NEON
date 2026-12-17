// The only module that talks to the server. One function per NEON endpoint (see docs/DOCUMENTATION.md "HTTP API").
// Pages call `api.x(...)`; to use a new endpoint, add one line here.
//
// Query values may be arrays: they are sent comma-separated (?status=open,blocked), as NEON expects.

const TOKEN_KEY = 'neon.token';

export const auth = {
  get token() { return localStorage.getItem(TOKEN_KEY) || ''; },
  set(token) { localStorage.setItem(TOKEN_KEY, token.trim()); },
  clear() { localStorage.removeItem(TOKEN_KEY); },
};

export class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function toQuery(params = {}) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue;
    if (Array.isArray(v)) {
      if (v.length) q.set(k, v.join(','));
    } else q.set(k, String(v));
  }
  const s = q.toString().replace(/%2C/gi, ','); // keep lists readable: ?status=open,blocked
  return s ? `?${s}` : '';
}

async function request(method, path, { query, body, accept = 'json' } = {}) {
  const headers = { 'X-Neon-Actor': 'web' };
  if (auth.token) headers.Authorization = `Bearer ${auth.token}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const res = await fetch(`/api/v1${path}${toQuery(query)}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try { msg = (await res.json()).error || msg; } catch { /* not JSON */ }
    throw new ApiError(res.status, msg);
  }
  return accept === 'text' ? res.text() : res.json();
}

const get = (path, query) => request('GET', path, { query });
const e = encodeURIComponent;
const p = (slug) => `/projects/${e(slug)}`;

export const api = {
  // server
  meta: () => get('/meta'),
  me: () => get('/me'),

  // projects
  projects: () => get('/projects'),
  project: (slug) => get(p(slug)),
  updateProject: (slug, body) => request('PATCH', p(slug), { body }),
  summary: (slug, query) => get(`${p(slug)}/summary`, query),
  events: (slug, query) => get(`${p(slug)}/events`, query),
  changes: (slug, query) => get(`${p(slug)}/changes`, query),
  patchnotes: (slug, query) => request('GET', `${p(slug)}/patchnotes`, { query, accept: 'text' }),

  // tickets: filters = {status, urgency, type, release, component, assignee, tag, q, sort, limit}
  tickets: (slug, filters) => get(`${p(slug)}/tickets`, filters),
  stats: (slug, filters) => get(`${p(slug)}/stats`, filters),
  similar: (slug, query) => get(`${p(slug)}/tickets/similar`, query),
  ticket: (key) => get(`/tickets/${e(key)}`),
  ticketEvents: (key) => get(`/tickets/${e(key)}/events`),
  updateTicket: (key, body) => request('PATCH', `/tickets/${e(key)}`, { body }),
  comment: (key, body) => request('POST', `/tickets/${e(key)}/comments`, { body: { body } }),

  // releases
  releases: (slug, query) => get(`${p(slug)}/releases`, query),
};
