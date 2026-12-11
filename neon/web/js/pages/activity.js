// Audit log: what changed, who did it, most recent first.
import { html, mount } from '../html.js';
import { ago, dateTime, humanize } from '../format.js';

const RANGES = [['24h', 'Last day'], ['7d', 'Last week'], ['30d', 'Last month']];
const HOURS = { '24h': 24, '7d': 168, '30d': 720 };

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
          <span class="ev-actor">${e.actor}</span>
          <span class="feed-what">${e.ticket ? html`<a href="${ctx.href('ticket/:key', { key: e.ticket })}"><span class="tkey">${e.ticket}</span></a> ` : ''}${humanize(e.kind).toLowerCase()}${e.field ? html` <strong>${humanize(e.field).toLowerCase()}</strong>` : ''}${e.new_value && e.kind !== 'report' ? html` to <span class="ev-val">${e.new_value}</span>` : ''}${e.ticket_title ? html` <span class="dim">${e.ticket_title}</span>` : ''}</span>
        </li>`)}</ol>` : html`<p class="empty">Nothing changed in this period.</p>`}
      </section>`);
  },
};
