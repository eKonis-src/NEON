// Audit log: what changed, who did it, most recent first.
import { html, mount } from '../html.js';
import { ago, dateTime, humanize, statusLabel, typeLabel } from '../format.js';

const RANGES = [['24h', 'Last day'], ['7d', 'Last week'], ['30d', 'Last month']];
const HOURS = { '24h': 24, '7d': 168, '30d': 720 };

const TICKET_VERBS = { comment: 'commented', report: 'reported again', duplicate_linked: 'got a duplicate linked' };
const clip = (v, n = 90) => (v && v.length > n ? `${v.slice(0, n - 1)}…` : v);

/** One readable line per event. Events without a ticket (project, release) get their own wording. */
function what(e, ctx) {
  const VALUE = { status: statusLabel, type: typeLabel };
  const val = (v) => html`<span class="ev-val">${clip((VALUE[e.field] || String)(v))}</span>`;
  const set = (field) => html`${field} ${e.new_value ? html`set to ${val(e.new_value)}` : 'cleared'}`;
  if (!e.ticket) {
    if (e.kind.startsWith('release_')) {
      const verb = e.kind.slice('release_'.length);
      if (e.field === 'version') return html`Release ${val(e.new_value)} ${verb}`;
      const f = e.field || ''; // "0.3.0.status": version, then the field after the last dot
      const ver = f.slice(0, f.lastIndexOf('.'));
      const field = humanize(f.slice(f.lastIndexOf('.') + 1)).toLowerCase();
      return ver ? html`Release ${val(ver)} ${set(field)}` : html`Release ${verb}`;
    }
    if (e.kind === 'project_updated' && e.field) return html`Project ${set(humanize(e.field).toLowerCase())}`;
    return html`${humanize(e.kind)}`;
  }
  const key = html`<a href="${ctx.href('ticket/:key', { key: e.ticket })}"><span class="tkey">${e.ticket}</span></a>`;
  let line;
  if (e.kind === 'ticket_created') line = 'created';
  else if (e.field) line = set(humanize(e.field).toLowerCase());
  else line = TICKET_VERBS[e.kind] || humanize(e.kind).toLowerCase();
  return html`${key} ${line}${e.ticket_title ? html` <span class="dim">${e.ticket_title}</span>` : ''}`;
}

export default {
  id: 'activity',
  path: 'activity',
  title: 'Activity',
  nav: { label: 'Activity', order: 50 },

  async render(ctx) {
    const { api, project } = ctx;
    const since = RANGES.some(([v]) => v === ctx.query.since) ? ctx.query.since : '7d';
    const events = (await api.events(project, { since: new Date(Date.now() - HOURS[since] * 36e5).toISOString(), limit: 500 })).reverse();
    mount(ctx.el, html`
      <section class="page activity">
        <header class="page-head page-head-row"><h1 class="page-title">Activity</h1>
          <nav class="seg" aria-label="Time range">${RANGES.map(([v, l]) => html`<a class="seg-opt" href="${ctx.href('activity', {}, { since: v })}" ${v === since ? html`aria-current="true"` : ''}>${l}</a>`)}</nav>
        </header>
        ${events.length ? html`<ol class="feed">${events.map((e) => html`<li class="feed-row">
          <time datetime="${e.ts}" title="${dateTime(e.ts)}">${ago(e.ts)}</time>
          <span class="ev-actor ${e.actor ? '' : 'is-none'}">${e.actor || 'Not recorded'}</span>
          <span class="feed-what">${what(e, ctx)}</span>
        </li>`)}</ol>` : html`<p class="empty">Nothing changed in this period.</p>`}
      </section>`);
  },
};
