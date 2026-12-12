// Small inline markers. Colour comes from CSS via the data-* attribute.
import { html } from '../html.js';
import { releaseLabel, statusLabel, typeLabel, urgencyLabel } from '../format.js';

export const typeTag = (t) => html`<span class="tag-type" data-type="${t}">${typeLabel(t)}</span>`;

export const urgencyTag = (u, { long = false } = {}) =>
  html`<span class="tag-urg" data-urgency="${u}" title="${urgencyLabel(u)}">${u}${long ? html` <span class="tag-urg-word">${urgencyLabel(u)}</span>` : ''}</span>`;

export const statusTag = (s) => html`<span class="tag-status" data-status="${s}">${statusLabel(s)}</span>`;

export const releaseTag = (r) =>
  r ? html`<span class="tag-rel" data-release="${r === 'backlog' ? 'backlog' : 'version'}">${releaseLabel(r)}</span>`
    : html`<span class="tag-rel" data-release="unset">${releaseLabel('unset')}</span>`;
