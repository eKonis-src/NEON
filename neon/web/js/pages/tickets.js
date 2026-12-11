// All tickets, with filters (priority, version, status, type), search and a two-level ordering.
// Everything is in the URL query, so the Dashboard (or anyone) can link here with filters applied.
import { html, mount } from '../html.js';
import { plural } from '../format.js';
import { filterBar, filterDefs, filtersToQuery, readFilters, FILTER_DIMS } from '../components/filters.js';
import { sortPicker, parseSort } from '../components/sort.js';
import { ticketTable } from '../components/ticket-table.js';

const DEFAULT_SORT = 'release,urgency';
const SORT_KEYS = ['release', 'urgency', 'status', 'created', 'updated', 'type', 'reports'];

export default {
  id: 'tickets',
  path: 'tickets',
  title: 'Tickets',
  nav: { label: 'Tickets', order: 20 },

  async render(ctx) {
    const { api, project, meta } = ctx;
    let filters = readFilters(ctx.query, FILTER_DIMS);
    let sort = ctx.query.sort || DEFAULT_SORT;
    let q = ctx.query.q || '';
    const all = await api.stats(project, {});
    const defs = filterDefs(meta, all.versions);

    mount(ctx.el, html`
      <section class="page tickets">
        <header class="page-head page-head-row">
          <h1 class="page-title">Tickets</h1>
          <p class="page-meta" id="t-count" aria-live="polite"></p>
        </header>
        <div class="toolbar">
          <form class="search" id="t-search" role="search">
            <label class="sr-only" for="t-q">Search tickets</label>
            <input id="t-q" type="search" placeholder="Search titles, descriptions, keys" value="${q}">
          </form>
          <div class="sort" id="t-sort"></div>
        </div>
        <details class="filters-wrap" open>
          <summary>Filters</summary>
          <div class="filters" id="t-filters"></div>
        </details>
        <div id="t-table"></div>
      </section>`);

    const tableEl = ctx.el.querySelector('#t-table');
    const countEl = ctx.el.querySelector('#t-count');
    const sync = () => ctx.setQuery({ ...filtersToQuery(filters), ...(q ? { q } : {}), sort });
    let seq = 0;

    const bar = filterBar(ctx.el.querySelector('#t-filters'), {
      defs, dims: FILTER_DIMS, values: filters,
      onChange: (v) => { filters = v; sync(); refresh(); },
    });
    sortPicker(ctx.el.querySelector('#t-sort'), {
      keys: SORT_KEYS.filter((k) => meta.sort_keys.includes(k)), value: sort,
      onChange: (s) => { sort = s || DEFAULT_SORT; sync(); refresh(); },
    });
    const input = ctx.el.querySelector('#t-q');
    let timer;
    input.oninput = () => { clearTimeout(timer); timer = setTimeout(() => { q = input.value.trim(); sync(); refresh(); }, 250); };
    ctx.el.querySelector('#t-search').onsubmit = (e) => { e.preventDefault(); clearTimeout(timer); q = input.value.trim(); sync(); refresh(); };

    async function refresh() {
      const mine = ++seq;
      const fq = { ...filtersToQuery(filters), ...(q ? { q } : {}) };
      const [tickets, stats] = await Promise.all([
        api.tickets(project, { ...fq, sort, limit: 1000 }),
        api.stats(project, fq),
      ]);
      if (mine !== seq) return;
      const first = parseSort(sort)[0];
      const dateField = parseSort(sort).some((l) => l.key === 'created') ? 'created_at' : 'updated_at';
      countEl.textContent = `${plural(tickets.length, 'ticket')}${tickets.length < stats.total ? ` of ${stats.total}` : ''}`;
      mount(tableEl, ticketTable({
        tickets, project, dateField, groupBy: first?.key,
        empty: q ? `No ticket matches "${q}" with these filters.` : 'No ticket matches these filters. Clear a filter to see more.',
      }));
      bar.setCounts({ urgency: stats.by_urgency, status: stats.by_status, type: stats.by_type, release: stats.by_release });
    }

    await refresh();
    return () => clearTimeout(timer);
  },
};
