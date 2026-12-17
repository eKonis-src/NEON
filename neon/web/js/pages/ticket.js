// One ticket: description, triage reasoning, reports, links, comments and full history.
import { html, mount, safeUrl } from '../html.js';
import { ago, dateTime, humanize, plural, statusLabel } from '../format.js';
import { markdown } from '../components/markdown.js';
import { bindEdit, commentForm, editForm, reviewBox } from '../components/ticket-edit.js';
import { releaseTag, statusTag, typeTag, urgencyTag } from '../components/badges.js';

const LINK_WORDS = {
  relates: 'Related to', blocks: 'Blocks', blocked_by: 'Blocked by', regression_of: 'Regression of',
  has_regression: 'Has regression', duplicate_of: 'Duplicate of', duplicated_by: 'Duplicated by',
};
const EVENT_WORDS = {
  ticket_created: 'created the ticket', comment: 'commented', report: 'added a report',
  link_added: 'added a link', link_removed: 'removed a link',
};

function fixedIn(text) {
  const url = text.match(/https?:\/\/\S+/)?.[0];
  const safe = url && safeUrl(url.replace(/[),.]+$/, ''));
  if (!safe) return html`${text}`;
  const pr = safe.match(/\/(?:pull|merge_requests)\/(\d+)/);
  const rest = text.replace(url, '').trim();
  return html`<a href="${safe}" target="_blank" rel="noopener noreferrer">${pr ? `Pull request #${pr[1]}` : safe}</a>${rest ? html` <span class="dim">${rest}</span>` : ''}`;
}

// Free-text fields: history keeps the full previous and new text (NEON-69); show it folded.
const LONG_FIELDS = new Set(['description', 'ai_rationale', 'resolution_note']);

function eventLine(e) {
  if (e.kind === 'ticket_updated' && LONG_FIELDS.has(e.field)) {
    const text = (v) => (v ? html`<div class="prose">${markdown(v)}</div>` : html`<p class="empty">Empty.</p>`);
    return html`changed <strong>${humanize(e.field)}</strong>
      <details class="ev-long"><summary>Previous and new text</summary>
        <p class="dim">Before</p>${text(e.old_value)}<p class="dim">After</p>${text(e.new_value)}</details>`;
  }
  if (e.kind === 'field_changed' || (e.field && e.kind !== 'report')) {
    return html`changed <strong>${humanize(e.field || '')}</strong>${e.old_value ? html` from <span class="ev-val">${e.old_value}</span>` : ''} to <span class="ev-val">${e.new_value ?? 'nothing'}</span>`;
  }
  return html`${EVENT_WORDS[e.kind] || humanize(e.kind).toLowerCase()}`;
}

export default {
  id: 'ticket',
  path: 'ticket/:key',
  title: 'Ticket',
  navParent: 'tickets',

  async render(ctx) {
    const { api } = ctx;
    const [t, events, releases, stats, who] = await Promise.all([
      api.ticket(ctx.params.key), api.ticketEvents(ctx.params.key), api.releases(ctx.project),
      api.stats(ctx.project), api.me().catch(() => null)]);
    // Only a per-actor token names a person: with the admin token `name` is the client's X-Neon-Actor
    // (`web`), so 'Assign to me' is offered only when the caller has a token name.
    const me = who?.token_name || '';
    const components = Object.keys(stats.by_component || {}).filter((c) => c && c !== 'unset');
    document.title = `${t.key} ${t.title} · NEON`;
    const field = (label, value) => (value || value === 0 ? html`<div class="kv"><dt>${label}</dt><dd>${value}</dd></div>` : '');

    mount(ctx.el, html`
      <article class="page ticket">
        <nav class="crumbs" aria-label="Breadcrumb"><a href="${ctx.href('tickets')}">Tickets</a> <span aria-hidden="true">/</span> <span aria-current="page">${t.key}</span></nav>
        <header class="page-head">
          <p class="ticket-key tkey">${t.key}</p>
          <h1 class="page-title ticket-title">${t.title}</h1>
          <p class="ticket-tags">${urgencyTag(t.urgency, { long: true })} ${typeTag(t.type)} ${statusTag(t.status)} ${releaseTag(t.target_release)}</p>
        </header>

        <div class="ticket-grid">
          <div class="ticket-body">
            ${reviewBox(t)}
            ${t.resolution_note ? html`<section class="block block-resolution"><h2 class="block-title">Resolution</h2><div class="prose">${markdown(t.resolution_note)}</div></section>` : ''}
            <section class="block"><h2 class="block-title">Description</h2>
              <div class="prose">${t.description ? markdown(t.description) : html`<p class="empty">No description.</p>`}</div></section>
            ${t.ai_rationale ? html`<section class="block"><h2 class="block-title">Why it was triaged this way</h2>
              <div class="prose">${markdown(t.ai_rationale)}</div>
              ${t.confidence != null ? html`<p class="dim">Triage confidence ${Math.round(t.confidence * 100)}%</p>` : ''}</section>` : ''}
            ${t.raw_feedback ? html`<details class="block"><summary class="block-title">Original feedback</summary>
              <div class="prose quote">${markdown(t.raw_feedback)}</div></details>` : ''}
            ${t.reports?.length ? html`<section class="block"><h2 class="block-title">Other reports <span class="count">${t.reports.length}</span></h2>
              ${t.reports.map((r) => html`<details class="report"><summary>${r.reporter || r.actor}${r.source ? html` <span class="dim">via ${r.source}</span>` : ''}${r.merged_from ? html` <span class="dim">from ${r.merged_from}</span>` : ''} <time class="dim" datetime="${r.ts}" title="${dateTime(r.ts)}">${ago(r.ts)}</time></summary>
                <div class="prose quote">${markdown(r.feedback)}</div></details>`)}</section>` : ''}
            <section class="block"><h2 class="block-title">Comments <span class="count">${t.comments?.length || 0}</span></h2>
              ${t.comments?.length ? html`<ol class="comments">${t.comments.map((c) => html`<li class="comment"><p class="comment-head"><strong>${c.actor}</strong> <time class="dim" datetime="${c.ts}" title="${dateTime(c.ts)}">${ago(c.ts)}</time></p><div class="prose">${markdown(c.body)}</div></li>`)}</ol>` : html`<p class="empty">No comments yet.</p>`}
              ${commentForm()}</section>
            <section class="block"><h2 class="block-title">History</h2>
              <ol class="history">${events.map((e) => html`<li class="ev"><time datetime="${e.ts}" title="${dateTime(e.ts)}">${ago(e.ts)}</time> <span class="ev-actor">${e.actor}</span> ${eventLine(e)}</li>`)}</ol></section>
          </div>

          <aside class="ticket-side" aria-label="Details">
            ${editForm(t, { meta: ctx.meta, releases, components, me })}
            <dl class="kvs">
              ${field('Component', t.component)}
              ${field('Assignee', t.assignee || html`<span class="dim">Nobody</span>`)}
              ${field('Reported by', t.reporter)}
              ${field('Source', t.source)}
              ${field('Reports', t.report_count > 1 ? plural(t.report_count, 'report') : null)}
              ${field('Fixed in', t.fixed_in ? fixedIn(t.fixed_in) : null)}
              ${field('Duplicate of', t.duplicate_of ? html`<a href="${ctx.href('ticket/:key', { key: t.duplicate_of })}">${t.duplicate_of}</a>` : null)}
              ${field('Created', html`<time datetime="${t.created_at}">${dateTime(t.created_at)}</time>`)}
              ${field('Updated', html`<time datetime="${t.updated_at}">${dateTime(t.updated_at)}</time>`)}
              ${field('Closed', t.closed_at ? html`<time datetime="${t.closed_at}">${dateTime(t.closed_at)}</time>` : null)}
            </dl>
            ${t.tags?.length ? html`<ul class="tags">${t.tags.map((g) => html`<li class="tag">${g}</li>`)}</ul>` : ''}
            ${t.links?.length ? html`<h2 class="side-title">Linked tickets</h2><ul class="links">${t.links.map((l) => {
              const kind = l.direction === 'incoming' ? ({ blocks: 'blocked_by', regression_of: 'has_regression', duplicate_of: 'duplicated_by' }[l.kind] || l.kind) : l.kind;
              return html`<li class="link-row"><span class="dim">${LINK_WORDS[kind] || humanize(kind)}</span>
                <a href="${ctx.href('ticket/:key', { key: l.key })}"><span class="tkey">${l.key}</span> ${l.title}</a>
                <span class="dim">${statusLabel(l.status)}</span></li>`;
            })}</ul>` : ''}
          </aside>
        </div>
      </article>`);
    bindEdit(ctx.el, t, { api, me, reload: () => this.render(ctx) });
  },
};
