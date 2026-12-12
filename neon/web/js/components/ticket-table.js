// Ticket table. When `groupBy` is a groupable key (release, urgency, status, type), tickets are
// split under a heading per value — this is what makes a two-level ordering readable.
//
//   mount(el, ticketTable({ tickets, project, groupBy: 'release', dateField: 'updated_at' }));
//   bindTicketTable(el);   // once per container: a click anywhere on a row opens its ticket

import { html } from '../html.js';
import { href } from '../router.js';
import { ago, dateTime, plural, releaseLabel, statusLabel, typeLabel, urgencyLabel } from '../format.js';
import { releaseTag, statusTag, typeTag, urgencyTag } from './badges.js';

const GROUPS = {
  release: { field: (t) => t.target_release || 'unset', title: (v) => (v === 'unset' || v === 'backlog' ? releaseLabel(v) : `Version ${v}`) },
  urgency: { field: (t) => t.urgency, title: (v) => `${v} ${urgencyLabel(v)}` },
  status: { field: (t) => t.status, title: statusLabel },
  type: { field: (t) => t.type, title: typeLabel },
};

export const groupable = (key) => key in GROUPS;

function row(t, project, dateField) {
  return html`
    <tr class="trow" data-urgency="${t.urgency}">
      <td class="c-key"><span class="tkey">${t.key}</span></td>
      <td class="c-title">
        <a class="tlink" href="${href(project, 'ticket/:key', { key: t.key })}">${t.title}</a>
        ${t.component || t.report_count > 1 ? html`<span class="tsub">${t.component || ''}${t.component && t.report_count > 1 ? ', ' : ''}${t.report_count > 1 ? plural(t.report_count, 'report') : ''}</span>` : ''}
      </td>
      <td class="c-type">${typeTag(t.type)}</td>
      <td class="c-urg">${urgencyTag(t.urgency)}</td>
      <td class="c-status">${statusTag(t.status)}</td>
      <td class="c-rel">${releaseTag(t.target_release)}</td>
      <td class="c-date"><time datetime="${t[dateField]}" title="${dateTime(t[dateField])}">${ago(t[dateField])}</time></td>
    </tr>`;
}

/**
 * Make whole rows clickable. Done in JS, not with a stretched ::after on the link, because some
 * browsers (Safari) don't let a table row contain an absolutely positioned overlay: it then
 * covers the page and steals clicks. The title stays a real link for keyboard and new-tab use.
 */
export function bindTicketTable(el) {
  el.addEventListener('click', (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.target.closest('a, button, input, select, summary')) return;
    if (String(window.getSelection?.() || '')) return; // the user is selecting text, not opening
    const link = e.target.closest('tr.trow')?.querySelector('a.tlink');
    if (!link) return;
    if (e.metaKey || e.ctrlKey) window.open(link.href, '_blank', 'noopener');
    else location.hash = link.getAttribute('href');
  });
}

export function ticketTable({ tickets, project, groupBy, dateField = 'updated_at', empty = 'No tickets match these filters.' }) {
  if (!tickets.length) return html`<p class="empty">${empty}</p>`;
  const head = html`
    <thead><tr>
      <th scope="col" class="c-key">Key</th><th scope="col" class="c-title">Title</th>
      <th scope="col" class="c-type">Type</th><th scope="col" class="c-urg">Priority</th>
      <th scope="col" class="c-status">Status</th><th scope="col" class="c-rel">Version</th>
      <th scope="col" class="c-date">${dateField === 'created_at' ? 'Created' : 'Updated'}</th>
    </tr></thead>`;
  const g = GROUPS[groupBy];
  let bodies;
  if (g) {
    const groups = [];
    for (const t of tickets) {
      const v = g.field(t);
      if (!groups.length || groups[groups.length - 1].v !== v) groups.push({ v, items: [] });
      groups[groups.length - 1].items.push(t);
    }
    bodies = groups.map((gr) => html`
      <tbody class="tgroup">
        <tr class="tgroup-head"><th colspan="7" scope="colgroup">
          <span class="tgroup-title" ${groupBy === 'urgency' ? html`data-urgency="${gr.v}"` : ''} ${groupBy === 'type' ? html`data-type="${gr.v}"` : ''}>${g.title(gr.v)}</span>
          <span class="tgroup-n">${gr.items.length}</span>
        </th></tr>
        ${gr.items.map((t) => row(t, project, dateField))}
      </tbody>`);
  } else {
    bodies = html`<tbody>${tickets.map((t) => row(t, project, dateField))}</tbody>`;
  }
  return html`<div class="ttable-wrap"><table class="ttable">${head}${bodies}</table></div>`;
}
