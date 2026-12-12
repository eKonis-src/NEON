// Project info: brief, current state, version, repository, ticket counts per status.
import { html, mount, safeUrl } from '../html.js';
import { date, statusLabel } from '../format.js';
import { markdown } from '../components/markdown.js';

export default {
  id: 'project',
  path: 'project',
  title: 'Project',
  nav: { label: 'Project', order: 60 },

  async render(ctx) {
    const { api, project, meta } = ctx;
    const summary = await api.summary(project);
    const p = summary.project;
    const repo = p.repo_url && safeUrl(p.repo_url);
    const total = Object.values(summary.tickets_by_status).reduce((a, b) => a + b, 0);
    mount(ctx.el, html`
      <section class="page project">
        <header class="page-head"><h1 class="page-title">${p.name}</h1>
          <p class="page-meta"><span class="ver-chip">v${p.version}</span> Tracked since ${date(p.created_at)}. Ticket keys start with ${p.key_prefix}-.</p></header>
        <div class="project-grid">
          <div>
            <section class="block"><h2 class="block-title">Current state</h2>
              <div class="prose">${p.state ? markdown(p.state) : html`<p class="empty">No state yet. Set it with <code>neon project update --state</code>.</p>`}</div>
              <p class="dim">Updated ${date(p.updated_at)}</p></section>
            <section class="block"><h2 class="block-title">Brief</h2>
              <div class="prose">${p.brief ? markdown(p.brief) : html`<p class="empty">No brief yet.</p>`}</div></section>
          </div>
          <aside class="ticket-side">
            <dl class="kvs">
              <div class="kv"><dt>Slug</dt><dd>${p.slug}</dd></div>
              ${p.repo_url ? html`<div class="kv"><dt>Repository</dt><dd>${repo ? html`<a href="${repo}" target="_blank" rel="noopener noreferrer">${p.repo_url}</a>` : p.repo_url}</dd></div>` : ''}
            </dl>
            <h2 class="side-title">Tickets by status</h2>
            <ul class="status-counts">${meta.statuses.map((s) => html`<li>
              <a href="${ctx.href('tickets', {}, { status: s, sort: 'release,urgency' })}"><span class="tag-status" data-status="${s}">${statusLabel(s)}</span></a>
              <span class="sc-n">${summary.tickets_by_status[s] || 0}</span></li>`)}
              <li class="sc-total"><span>Total</span><span class="sc-n">${total}</span></li></ul>
          </aside>
        </div>
      </section>`);
  },
};
