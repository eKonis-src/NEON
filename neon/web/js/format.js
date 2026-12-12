// Human wording for NEON enums and values. Colours are NOT here: they live in css/tokens.css and are
// applied with data attributes (data-type="bug", data-urgency="P0", data-status="open").

export const TYPE_LABELS = {
  bug: 'Bug', feature: 'Feature', improvement: 'Improvement', performance: 'Performance',
  security: 'Security', docs: 'Docs', chore: 'Chore', question: 'Question',
};

export const URGENCY_LABELS = { P0: 'Critical', P1: 'High', P2: 'Medium', P3: 'Low' };

export const STATUS_LABELS = {
  open: 'Open', in_progress: 'In progress', blocked: 'Blocked', in_review: 'In review',
  done: 'Done', wontfix: "Won't fix", duplicate: 'Duplicate',
};

export const RELEASE_LABELS = { backlog: 'Backlog', unset: 'No version' };

export const SORT_LABELS = {
  release: 'Version', urgency: 'Priority', status: 'Status', created: 'Date created',
  updated: 'Last update', type: 'Type', reports: 'Reports', key: 'Ticket number',
};

const humanize = (s) => String(s).replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());

export const typeLabel = (t) => TYPE_LABELS[t] || humanize(t);
export const statusLabel = (s) => STATUS_LABELS[s] || humanize(s);
export const urgencyLabel = (u) => URGENCY_LABELS[u] || u;
export const releaseLabel = (r) => RELEASE_LABELS[r] || r;
export { humanize };

const rtf = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });
const UNITS = [
  ['year', 31536e6], ['month', 2592e6], ['week', 6048e5], ['day', 864e5], ['hour', 36e5], ['minute', 6e4],
];

export function ago(iso) {
  if (!iso) return '';
  const diff = new Date(iso).getTime() - Date.now();
  for (const [unit, ms] of UNITS) {
    if (Math.abs(diff) >= ms) return rtf.format(Math.round(diff / ms), unit);
  }
  return 'just now';
}

export function date(iso, opts = { day: 'numeric', month: 'short', year: 'numeric' }) {
  return iso ? new Date(iso).toLocaleDateString(undefined, opts) : '';
}

export function dateTime(iso) {
  return iso ? new Date(iso).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : '';
}

export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
