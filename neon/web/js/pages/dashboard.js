// Home: ticket mix by type for the current filters, a short list of the matching tickets, and a
// button that opens the Tickets page with the same filters. Filters live in the URL query.
import { html, mount } from '../html.js';
import { humanize, plural, statusLabel, typeLabel } from '../format.js';
import { filterBar, filterDefs, filtersToQuery, readFilters } from '../components/filters.js';
import { donut, bindDonut } from '../components/donut.js';
import { releaseTag, statusTag, urgencyTag } from '../components/badges.js';

const DIMS = ['urgency', 'release', 'status'];
const QUICK = 8;
const ATTENTION_LABELS = {
  urgent_not_started: 'Urgent, not started',
  urgent_unassigned: 'Urgent, nobody assigned',
  needs_review: 'Triage needs review',
  stale_blocked: 'Blocked for a while',
  stale_in_progress: 'In progress, no recent update',
  released_target: 'Targets a shipped version',
  cancelled_target: 'Targets a cancelled version',
  no_release: 'No version planned',
};
// Shorter wording for one ticket's row: its priority tag already says it is urgent.
const ROW_LABELS = { urgent_not_started: 'Not started', urgent_unassigned: 'Nobody assigned' };

export default {
  id: 'dashboard',
  path: 'dashboard',
  title: 'Dashboard',
  nav: { label: 'Dashboard', order: 10 },

  async render(ctx) {
    const { api, project, meta } = ctx;
    let filters = readFilters(ctx.query, DIMS, { status: meta.active_statuses });
    const [summary, all] = await Promise.all([api.summary(project), api.stats(project, {})]);
    const defs = filterDefs(meta, all.versions);
    const p = summary.project;

    mount(ctx.el, html`
      <section class="page dash">
        <header class="page-head">
          <h1 class="page-title">${p.name}</h1>
          <p class="page-meta"><span class="ver-chip">v${p.version}</span>
            ${summary.active_total} active of ${all.total} tickets</p>
          ${p.state ? html`<p class="lede state">${p.state}</p>` : ''}
        </header>

        <div class="filters" id="dash-filters" aria-label="Filter tickets"></div>

        <div class="dash-main">
          <section class="panel panel-chart" aria-labelledby="mix-h">
            <h2 class="panel-title" id="mix-h">Tickets by type</h2>
            <div id="dash-chart"></div>
          </section>
          <section class="panel panel-quick" aria-labelledby="quick-h">
            <div class="panel-row">
              <h2 class="panel-title" id="quick-h">Most urgent matches</h2>
            </div>
            <div id="dash-quick"></div>
            <div id="dash-open"></div>
          </section>
        </div>

        <div class="dash-sub">
          <section class="panel" aria-labelledby="att-h">
            <h2 class="panel-title" id="att-h">Needs a look</h2>
            ${attention(summary, ctx)}
          </section>
          <section class="panel" aria-labelledby="rel-h">
            <h2 class="panel-title" id="rel-h">Open releases</h2>
            ${releases(summary.open_releases, ctx)}
          </section>
        </div>
      </section>`);

    const chartEl = ctx.el.querySelector('#dash-chart');
    const quickEl = ctx.el.querySelector('#dash-quick');
    const openEl = ctx.el.querySelector('#dash-open');
    let seq = 0;
    let first = true;

    const bar = filterBar(ctx.el.querySelector('#dash-filters'), {
      defs, dims: DIMS, values: filters,
      onChange: (v) => { filters = v; ctx.setQuery(filtersToQuery(filters)); refresh(); },
    });

    async function refresh() {
      const mine = ++seq;
      const q = filtersToQuery(filters);
      const [stats, quick] = await Promise.all([
        api.stats(project, q),
        api.tickets(project, { ...q, sort: 'urgency,release', limit: QUICK }),
      ]);
      if (mine !== seq) return; // a newer filter change won the race
      const toTickets = (extra = {}) => ctx.href('tickets', {}, { ...q, ...extra, sort: 'release,urgency' });
      const items = meta.types.map((t) => ({ value: t, label: typeLabel(t), count: stats.by_type[t] || 0 }))
        .sort((a, b) => b.count - a.count);
      mount(chartEl, donut({
        dim: 'type', items, total: stats.total, label: 'Tickets by type',
        caption: stats.total === 1 ? 'ticket' : 'tickets',
        href: (type) => toTickets({ type }), ignite: first,
      }));
      first = false;
      bindDonut(chartEl, { href: (type) => toTickets({ type }) });
      mount(quickEl, quick.length ? html`<ol class="quick">${quick.map((t) => html`
          <li class="quick-row">
            ${urgencyTag(t.urgency)}
            <a class="quick-title" href="${ctx.href('ticket/:key', { key: t.key })}"><span class="tkey">${t.key}</span> ${t.title}</a>
            <span class="quick-meta">${statusTag(t.status)} ${releaseTag(t.target_release)}</span>
          </li>`)}</ol>`
        : html`<p class="empty">No ticket matches these filters.</p>`);
      mount(openEl, html`<a class="btn btn-primary btn-open" href="${toTickets()}">${stats.total ? `Open ${plural(stats.total, 'ticket')} in Tickets` : 'Go to Tickets'}</a>`);
      bar.setCounts(stats.facets);
    }

    await refresh();
  },
};

function attention(summary, ctx) {
  // One row per ticket: a ticket flagged for several reasons lists them together.
  const byKey = new Map();
  for (const a of summary.attention) {
    const why = ROW_LABELS[a.kind] || ATTENTION_LABELS[a.kind] || humanize(a.kind);
    if (byKey.has(a.key)) byKey.get(a.key).why.push(why);
    else byKey.set(a.key, { ...a, why: [why] });
  }
  const items = [...byKey.values()].slice(0, 7);
  if (!items.length) return html`<p class="empty">Nothing needs attention. Urgent work is assigned and moving.</p>`;
  const counts = Object.entries(summary.attention_counts).filter(([, n]) => n);
  return html`
    <ul class="att-counts">${counts.map(([k, n]) => html`<li><span class="att-n">${n}</span> ${ATTENTION_LABELS[k] || humanize(k)}</li>`)}</ul>
    <ul class="att-list">${items.map((a) => html`
      <li class="att-row">
        ${urgencyTag(a.urgency)}
        <a href="${ctx.href('ticket/:key', { key: a.key })}"><span class="tkey">${a.key}</span> ${a.title}</a>
        <span class="att-why">${a.why.map((w, i) => (i ? w.toLowerCase() : w)).join(', ')}${a.status ? `; ${statusLabel(a.status).toLowerCase()}` : ''}</span>
      </li>`)}</ul>`;
}

function releases(list, ctx) {
  if (!list.length) return html`<p class="empty">No release is planned. Plan one with <code>neon release create</code>.</p>`;
  return html`<ul class="rel-list">${list.map((r) => {
    const pct = r.tickets_total ? Math.round((r.tickets_done / r.tickets_total) * 100) : 0;
    return html`<li class="rel-row">
      <a class="rel-name" href="${ctx.href('tickets', {}, { release: r.version, sort: 'urgency,status' })}">${r.version}</a>
      <span class="rel-status">${humanize(r.status)}${r.target_date ? `, due ${r.target_date}` : ''}</span>
      <span class="meter" role="meter" aria-valuemin="0" aria-valuemax="${r.tickets_total}" aria-valuenow="${r.tickets_done}" aria-label="${r.version} progress"><span class="meter-fill" style="width:${pct}%"></span></span>
      <span class="rel-n">${r.tickets_done}/${r.tickets_total} done</span>
    </li>`;
  })}</ul>`;
}
