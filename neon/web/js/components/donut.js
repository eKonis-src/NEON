// Donut ("tube") chart. Colours come from CSS through data-<dim>="<value>" (e.g. data-type="bug"),
// so any dimension with colour tokens (type, urgency, status) can be charted.
//
//   donut({ dim: 'type', items: [{value: 'bug', label: 'Bug', count: 12}], total: 30, caption: 'active tickets',
//           href: (value) => '#/…' })
// Segments and legend rows are links when `href` is given. `ignite` plays the one-time strike-up animation.

import { html, raw } from '../html.js';

const R = 92;
const C = 2 * Math.PI * R;
const GAP = 3.5; // px of arc left dark between segments, like the gap between two tubes

export function donut({ dim, items, total, caption, href, label = 'Chart', ignite = false }) {
  const shown = items.filter((i) => i.count > 0);
  const sum = shown.reduce((s, i) => s + i.count, 0);
  let offset = 0;
  const segs = shown.map((item) => {
    const len = (item.count / sum) * C;
    const dash = Math.max(len - (shown.length > 1 ? GAP : 0), 0.5);
    const seg = { ...item, dash, offset };
    offset += len;
    return seg;
  });
  const ring = (cls) => segs.map((s) => html`<circle class="${cls}" data-${raw(dim)}="${s.value}" data-seg="${s.value}"
      cx="120" cy="120" r="${R}" stroke-dasharray="${s.dash.toFixed(2)} ${(C - s.dash).toFixed(2)}"
      stroke-dashoffset="${(-s.offset).toFixed(2)}"><title>${s.label}: ${s.count}</title></circle>`);
  const pct = (n) => (sum ? Math.round((n / sum) * 100) : 0);

  return html`
    <figure class="donut" aria-label="${label}" ${ignite ? raw('data-ignite') : ''}>
      <div class="donut-chart">
        <svg viewBox="0 0 240 240" role="img" aria-label="${label}: ${shown.map((s) => `${s.label} ${s.count}`).join(', ') || 'no tickets'}">
          <defs><filter id="glow-${raw(dim)}" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="7"/></filter></defs>
          <circle class="donut-track" cx="120" cy="120" r="${R}"/>
          <g class="donut-glow" filter="url(#glow-${raw(dim)})" transform="rotate(-90 120 120)">${ring('donut-halo')}</g>
          <g class="donut-segs" transform="rotate(-90 120 120)">${ring('donut-seg')}</g>
        </svg>
        <figcaption class="donut-center">
          <span class="donut-total">${total ?? sum}</span>
          <span class="donut-caption">${caption}</span>
        </figcaption>
      </div>
      <ul class="donut-legend">
        ${items.map((i) => {
          const body = html`<span class="lg-dot" data-${raw(dim)}="${i.value}"></span><span class="lg-label">${i.label}</span><span class="lg-n">${i.count}</span><span class="lg-pct">${i.count ? `${pct(i.count)}%` : ''}</span>`;
          return html`<li class="lg-row ${i.count ? '' : 'is-empty'}" data-seg="${i.value}">${href && i.count
            ? html`<a class="lg-link" href="${href(i.value)}">${body}</a>`
            : html`<span class="lg-link">${body}</span>`}</li>`;
        })}
      </ul>
    </figure>`;
}

/** Wire hover/focus linking between legend rows and segments, and clicks on segments. */
export function bindDonut(root, { href } = {}) {
  const fig = root.querySelector('.donut');
  if (!fig) return;
  const light = (v) => {
    fig.classList.toggle('is-focused', !!v);
    fig.querySelectorAll('[data-seg]').forEach((n) => n.classList.toggle('is-on', n.dataset.seg === v));
  };
  fig.addEventListener('pointerover', (e) => light(e.target.closest('[data-seg]')?.dataset.seg));
  fig.addEventListener('pointerleave', () => light(null));
  fig.addEventListener('focusin', (e) => light(e.target.closest('[data-seg]')?.dataset.seg));
  fig.addEventListener('focusout', () => light(null));
  if (href) {
    fig.querySelector('.donut-segs')?.addEventListener('click', (e) => {
      const v = e.target.closest('[data-seg]')?.dataset.seg;
      if (v) location.hash = href(v);
    });
  }
}
