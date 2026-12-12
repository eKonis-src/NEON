// Releases, newest version first, with progress and patch notes on demand.
import { html, mount } from '../html.js';
import { date, humanize } from '../format.js';
import { markdown } from '../components/markdown.js';

export default {
  id: 'releases',
  path: 'releases',
  title: 'Releases',
  nav: { label: 'Releases', order: 30 },

  async render(ctx) {
    const { api, project } = ctx;
    const releases = (await api.releases(project)).reverse();
    mount(ctx.el, html`
      <section class="page releases">
        <header class="page-head"><h1 class="page-title">Releases</h1>
          <p class="page-meta">Current version <span class="ver-chip">v${ctx.projectInfo.version}</span></p></header>
        ${releases.length ? html`<ol class="rel-cards">${releases.map((r) => {
          const pct = r.tickets_total ? Math.round((r.tickets_done / r.tickets_total) * 100) : 0;
          return html`<li class="rel-card" data-rstatus="${r.status}">
            <div class="rel-card-head">
              <h2 class="rel-version">${r.version}</h2>
              <span class="rel-state" data-rstatus="${r.status}">${humanize(r.status)}</span>
            </div>
            ${r.title ? html`<p class="rel-title">${r.title}</p>` : ''}
            <p class="dim">${r.released_at ? `Shipped ${date(r.released_at)}` : r.target_date ? `Due ${r.target_date}` : 'No date set'}</p>
            <div class="rel-progress">
              <span class="meter"><span class="meter-fill" style="width:${pct}%"></span></span>
              <a href="${ctx.href('tickets', {}, { release: r.version, sort: 'status,urgency' })}">${r.tickets_done} of ${r.tickets_total} tickets done</a>
            </div>
            ${r.notes ? html`<div class="prose">${markdown(r.notes)}</div>` : ''}
            <details class="notes" data-version="${r.version}" data-draft="${r.status !== 'released'}">
              <summary>${r.status === 'released' ? 'Patch notes' : 'Draft patch notes'}</summary>
              <div class="prose notes-body"><p class="dim">Loading…</p></div>
            </details>
          </li>`;
        })}</ol>` : html`<p class="empty">No releases yet. Plan one with <code>neon release create 1.0.0</code>.</p>`}
      </section>`);

    ctx.el.querySelectorAll('details.notes').forEach((d) => {
      d.addEventListener('toggle', async () => {
        if (!d.open || d.dataset.loaded) return;
        d.dataset.loaded = '1';
        const body = d.querySelector('.notes-body');
        try {
          const md = await api.patchnotes(project, { version: d.dataset.version, draft: d.dataset.draft === 'true' ? 1 : undefined, with_resolution: 1 });
          mount(body, markdown(md.replace(/^#\s.*\n/, '')));
        } catch (err) {
          mount(body, html`<p class="error">${err.message}</p>`);
        }
      });
    });
  },
};
