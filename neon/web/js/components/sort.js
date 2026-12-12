// Two-level ordering picker. Value is the API's `sort` string: "release,urgency", "-created", …
// (keys from /meta sort_keys; '-' reverses a key's natural order).

import { html, mount } from '../html.js';
import { SORT_LABELS } from '../format.js';

const DIRECTIONS = {
  release: ['Earliest first', 'Latest first'],
  urgency: ['Most urgent first', 'Least urgent first'],
  status: ['Workflow order', 'Reverse workflow'],
  created: ['Newest first', 'Oldest first'],
  updated: ['Newest first', 'Oldest first'],
  type: ['A to Z', 'Z to A'],
  reports: ['Most reported first', 'Least reported first'],
  key: ['Lowest first', 'Highest first'],
};

export const parseSort = (s) =>
  String(s || '').split(',').filter(Boolean).map((k) => ({ key: k.replace(/^-/, ''), desc: k.startsWith('-') }));

export const formatSort = (levels) =>
  levels.filter((l) => l.key).map((l) => (l.desc ? `-${l.key}` : l.key)).join(',');

export function sortPicker(el, { keys, value, onChange, levels: n = 2 }) {
  let levels = parseSort(value).slice(0, n);
  const draw = () => {
    while (levels.length < n) levels.push({ key: '', desc: false });
    mount(el, html`${levels.map((l, i) => {
      const disabled = i > 0 && !levels[i - 1].key;
      const used = levels.slice(0, i).map((x) => x.key);
      return html`
        <div class="sort-level">
          <label class="sort-label" for="sort-key-${i}">${i === 0 ? 'Order by' : 'Then by'}</label>
          <select id="sort-key-${i}" data-level="${i}" ${disabled ? 'disabled' : ''}>
            ${i > 0 ? html`<option value="" ${!l.key ? 'selected' : ''}>Nothing</option>` : ''}
            ${keys.filter((k) => !used.includes(k)).map((k) => html`<option value="${k}" ${k === l.key ? 'selected' : ''}>${SORT_LABELS[k] || k}</option>`)}
          </select>
          ${l.key ? html`<button type="button" class="sort-dir" data-dir="${i}" aria-label="Direction: ${DIRECTIONS[l.key]?.[l.desc ? 1 : 0]}. Click to reverse.">${DIRECTIONS[l.key]?.[l.desc ? 1 : 0] || (l.desc ? 'Descending' : 'Ascending')}</button>` : ''}
        </div>`;
    })}`);
  };
  el.onchange = (ev) => {
    const i = Number(ev.target.dataset.level);
    if (Number.isNaN(i)) return;
    levels[i] = { key: ev.target.value, desc: false };
    if (!ev.target.value) levels = levels.slice(0, i);
    levels = levels.filter((l, j) => !l.key || levels.findIndex((x) => x.key === l.key) === j);
    draw();
    el.querySelector(`[data-level="${i}"]`)?.focus();
    onChange(formatSort(levels));
  };
  el.onclick = (ev) => {
    const b = ev.target.closest('[data-dir]');
    if (!b) return;
    const i = Number(b.dataset.dir);
    levels[i] = { ...levels[i], desc: !levels[i].desc };
    draw();
    el.querySelector(`[data-dir="${i}"]`)?.focus();
    onChange(formatSort(levels));
  };
  draw();
}
