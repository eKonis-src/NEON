// Pull requests and commits that closed tickets (from each ticket's `fixed_in`), newest first.
import { html, mount, safeUrl } from '../html.js';
import { ago, dateTime, plural } from '../format.js';
import { releaseTag, statusTag, typeTag } from '../components/badges.js';

const title = (c) => {
  if (c.kind === 'pull_request') return `Pull request #${c.number}`;
  if (c.kind === 'commit') return `Commit ${c.id.slice(0, 7)}`;
  return c.raw;
};

export default {
  id: 'changes',
  path: 'changes',
  title: 'Pull requests',
  nav: { label: 'Pull requests', order: 40 },

  async render(ctx) {
    const { api, project } = ctx;
    const [changes, stats] = await Promise.all([api.changes(project), api.stats(project, { status: 'done' })]);
    const linked = changes.reduce((n, c) => n + c.tickets.filter((t) => t.status === 'done').length, 0);
    const prs = changes.filter((c) => c.kind === 'pull_request').length;
    mount(ctx.el, html`
      <section class="page changes">
        <header class="page-head"><h1 class="page-title">Pull requests</h1>
          <p class="page-meta">${plural(prs, 'pull request')}, ${plural(changes.length - prs, 'other change')}.
            ${stats.total - linked > 0 ? html`<a href="${ctx.href('tickets', {}, { status: 'done', sort: '-updated' })}">${plural(stats.total - linked, 'done ticket')}</a> ${stats.total - linked === 1 ? 'has' : 'have'} no fix recorded.` : 'Every done ticket records its fix.'}</p>
        </header>
        ${changes.length ? html`<ol class="change-list">${changes.map((c) => {
          const url = c.url && safeUrl(c.url);
          return html`<li class="change">
            <div class="change-head">
              <h2 class="change-title">${url ? html`<a href="${url}" target="_blank" rel="noopener noreferrer">${title(c)}</a>` : title(c)}</h2>
              <span class="change-rels">${c.releases.map((r) => releaseTag(r))}</span>
              <time class="dim" datetime="${c.last_at}" title="${dateTime(c.last_at)}">${ago(c.last_at)}</time>
            </div>
            ${c.commits.length ? html`<p class="dim change-commits">Commits ${c.commits.join(', ')}</p>` : ''}
            <ul class="change-tickets">${c.tickets.map((t) => html`<li>
              <a href="${ctx.href('ticket/:key', { key: t.key })}"><span class="tkey">${t.key}</span> ${t.title}</a>
              <span class="change-tags">${typeTag(t.type)} ${statusTag(t.status)}</span></li>`)}</ul>
          </li>`;
        })}</ol>` : html`<p class="empty">No ticket records a fix yet. When closing a ticket, set <code>fixed_in</code> to the pull request URL or commit.</p>`}
      </section>`);
  },
};
