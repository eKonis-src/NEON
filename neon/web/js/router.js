// Hash router. URLs look like  #/<project>/<page path>?<query>
//   #/neon/dashboard?urgency=P0,P1      #/neon/tickets?status=open&sort=release,urgency
//   #/neon/ticket/NEON-17
// A page declares `path` with :params ('ticket/:key'); the router fills ctx.params from it.
// Query values are strings; use list(ctx.query.x) for comma-separated multi-values.

import { toQuery } from './api.js';

export const list = (v) => (v ? String(v).split(',').filter(Boolean) : []);

export function parseHash(hash = location.hash) {
  const h = hash.replace(/^#\/?/, '');
  const [pathPart, queryPart = ''] = h.split('?');
  const segs = pathPart.split('/').filter(Boolean).map(decodeURIComponent);
  const query = Object.fromEntries(new URLSearchParams(queryPart));
  return { project: segs[0] || '', segs: segs.slice(1), query };
}

function compile(path) {
  const parts = path.split('/').filter(Boolean);
  return (segs) => {
    if (segs.length !== parts.length) return null;
    const params = {};
    for (let i = 0; i < parts.length; i++) {
      if (parts[i].startsWith(':')) params[parts[i].slice(1)] = segs[i];
      else if (parts[i] !== segs[i]) return null;
    }
    return params;
  };
}

/** Build a hash for a page: href(project, 'ticket/:key', {key: 'NEON-1'}, {tab: 'x'}) */
export function href(project, path, params = {}, query = {}) {
  const p = path
    .split('/')
    .filter(Boolean)
    .map((s) => (s.startsWith(':') ? encodeURIComponent(params[s.slice(1)] ?? '') : s))
    .join('/');
  return `#/${encodeURIComponent(project)}/${p}${toQuery(query)}`;
}

export function createRouter({ pages, onRoute }) {
  const table = pages.map((page) => ({ page, match: compile(page.path) }));

  function resolve() {
    const { project, segs, query } = parseHash();
    const s = segs.length ? segs : ['dashboard'];
    for (const { page, match } of table) {
      const params = match(s);
      if (params) return { page, params, query, project };
    }
    return { page: null, params: {}, query, project };
  }

  const run = () => onRoute(resolve());
  window.addEventListener('hashchange', run);
  return {
    start: run,
    /** Replace the query of the current URL without re-rendering (filters, sort). */
    setQuery(query) {
      const { project, segs } = parseHash();
      const path = segs.map(encodeURIComponent).join('/');
      history.replaceState(null, '', `#/${encodeURIComponent(project)}/${path}${toQuery(query)}`);
    },
  };
}
