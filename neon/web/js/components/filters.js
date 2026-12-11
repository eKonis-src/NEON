// Filter bar shared by every page that filters tickets, so a filter set means the same thing
// everywhere and can be carried from one page to another through the URL query.
//
//   const defs = filterDefs(meta, stats.versions);
//   const values = readFilters(ctx.query, ['urgency', 'release', 'status']);
//   filterBar(el, { defs, dims: ['urgency', 'release', 'status'], values, counts, onChange });
//   api.tickets(slug, filtersToQuery(values));       // same shape as the API filters

import { html, mount } from '../html.js';
import { list } from '../router.js';
import { releaseLabel, statusLabel, typeLabel, urgencyLabel } from '../format.js';

export const FILTER_DIMS = ['urgency', 'release', 'status', 'type'];

/** Options for each filter dimension, from /meta (enums) and /stats (versions). */
export function filterDefs(meta, versions = []) {
  const rel = [...versions.filter((v) => v !== 'backlog'), 'backlog', 'unset'];
  return {
    urgency: { label: 'Priority', options: meta.urgencies.map((u) => ({ value: u, label: u, title: urgencyLabel(u) })) },
    release: { label: 'Version', options: rel.map((v) => ({ value: v, label: releaseLabel(v) })) },
    status: {
      label: 'Status',
      options: meta.statuses.map((s) => ({ value: s, label: statusLabel(s) })),
      presets: [
        { label: 'Active', values: meta.active_statuses },
        { label: 'Closed', values: meta.closed_statuses },
      ],
    },
    type: { label: 'Type', options: meta.types.map((t) => ({ value: t, label: typeLabel(t) })) },
  };
}

export function readFilters(query, dims = FILTER_DIMS, defaults = {}) {
  const out = {};
  for (const d of dims) out[d] = d in query ? list(query[d]) : [...(defaults[d] || [])];
  return out;
}

/** Filters -> query object for the API and the URL ({status: 'open,blocked'}). Empty dims are dropped. */
export function filtersToQuery(filters) {
  const q = {};
  for (const [k, v] of Object.entries(filters)) if (v && v.length) q[k] = v.join(',');
  return q;
}

/**
 * Render toggle groups into `el`. `counts` (optional) is {dim: {value: n}}: pass /stats `facets`, where
 * each dimension is counted without its own filter (so picking P1 still shows how many P2 there are).
 * onChange(newValues) is called with a fresh object on every toggle.
 */
export function filterBar(el, { defs, dims, values, counts = {}, onChange }) {
  const draw = (focus) => {
    mount(el, html`${dims.map((dim) => {
      const def = defs[dim];
      const sel = values[dim] || [];
      return html`
        <fieldset class="fgroup" data-dim="${dim}">
          <legend>${def.label}</legend>
          <div class="fopts">
            <button type="button" class="fchip fchip-all" data-dim="${dim}" data-all aria-pressed="${sel.length === 0}">All</button>
            ${(def.presets || []).map((p) => {
              const on = p.values.length === sel.length && p.values.every((v) => sel.includes(v));
              return html`<button type="button" class="fchip fchip-preset" data-dim="${dim}" data-preset="${p.values.join(',')}" aria-pressed="${on}">${p.label}</button>`;
            })}
            ${def.options.map((o) => {
              const n = counts[dim] ? (counts[dim][o.value] ?? 0) : undefined;
              return html`<button type="button" class="fchip" data-dim="${dim}" data-value="${o.value}"
                  ${dim === 'urgency' ? html`data-urgency="${o.value}"` : ''} ${dim === 'type' ? html`data-type="${o.value}"` : ''}
                  aria-pressed="${sel.includes(o.value)}" title="${o.title || ''}">${o.label}${n !== undefined ? html`<span class="fcount">${n}</span>` : ''}</button>`;
            })}
          </div>
        </fieldset>`;
    })}`);
    if (focus) el.querySelector(focus)?.focus();
  };

  el.onclick = (ev) => {
    const b = ev.target.closest('button[data-dim]');
    if (!b) return;
    const dim = b.dataset.dim;
    let sel = [...(values[dim] || [])];
    let focus;
    if ('all' in b.dataset) {
      sel = [];
      focus = `button[data-dim="${dim}"][data-all]`;
    } else if (b.dataset.preset) {
      sel = b.dataset.preset.split(',');
      focus = `button[data-dim="${dim}"][data-preset="${b.dataset.preset}"]`;
    } else {
      const v = b.dataset.value;
      sel = sel.includes(v) ? sel.filter((x) => x !== v) : [...sel, v];
      focus = `button[data-dim="${dim}"][data-value="${CSS.escape(v)}"]`;
    }
    values = { ...values, [dim]: sel };
    draw(focus);
    onChange(values);
  };

  draw();
  return {
    /** Update counts (e.g. after refetching /stats) without losing focus. */
    setCounts(c) {
      counts = c;
      const active = document.activeElement;
      const sel = active && el.contains(active) && active.dataset.dim
        ? `button[data-dim="${active.dataset.dim}"]${active.dataset.value ? `[data-value="${CSS.escape(active.dataset.value)}"]` : active.dataset.preset ? `[data-preset="${active.dataset.preset}"]` : '[data-all]'}`
        : null;
      draw(sel);
    },
  };
}
