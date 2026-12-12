// Safe HTML templating. Every ${value} is escaped unless wrapped in raw() or produced by html``.
// Ticket text is untrusted (it comes from user feedback), so ALWAYS build markup with html``.
//
//   import { html, mount } from '../html.js';
//   mount(el, html`<h1>${ticket.title}</h1>${items.map(i => html`<li>${i}</li>`)}`);

const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

export const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ESC[c]);

class Raw {
  constructor(s) { this.s = s; }
  toString() { return this.s; }
}

/** Mark a string as already-safe markup. Never pass user data to it. */
export const raw = (s) => new Raw(String(s));

function part(v) {
  if (v instanceof Raw) return v.s;
  if (Array.isArray(v)) return v.map(part).join('');
  if (v === false || v === null || v === undefined) return '';
  return esc(v);
}

export function html(strings, ...values) {
  let out = '';
  strings.forEach((s, i) => {
    out += s;
    if (i < values.length) out += part(values[i]);
  });
  return new Raw(out);
}

/** Replace el's content with a template. */
export function mount(el, tpl) {
  el.innerHTML = String(tpl);
  return el;
}

/** Only http(s) URLs may become links (fixed_in, repo_url are free text). */
export function safeUrl(u) {
  try {
    const url = new URL(String(u));
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
  } catch {
    return null;
  }
}
