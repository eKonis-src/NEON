// Editing a ticket from its page (NEON-101): the details form, the "is the triage right?" box and the
// comment form. Every write goes through js/api.js (PATCH /tickets/{key}, POST .../comments) with the
// signed-in token, so the audit log names the person. Only the fields that changed are sent, together with
// the version the page was drawn from (`expected_version`, NEON-59): if someone else saved first the server
// answers 409 and nothing is overwritten.
import { html } from '../html.js';
import { releaseLabel, statusLabel, typeLabel, urgencyLabel } from '../format.js';

export const TRIAGE_FIELDS = ['type', 'urgency', 'component', 'target_release'];

/** Build the PATCH body from the form values: only fields that differ from the ticket. */
export function changes(t, values) {
  const out = {};
  for (const f of ['status', 'urgency', 'type', 'target_release']) {
    if (values[f] !== undefined && values[f] !== (t[f] || '')) out[f] = values[f];
  }
  for (const f of ['component', 'assignee']) {
    const v = (values[f] ?? '').trim();
    if (values[f] !== undefined && v !== (t[f] || '')) out[f] = v === '' ? null : v;
  }
  return out;
}

/** The full request body for a save: changes + concurrency guard + triage bookkeeping. */
export function patchBody(t, diff, { confirm = false } = {}) {
  const body = { ...diff, expected_version: t.version };
  const triageTouched = TRIAGE_FIELDS.some((f) => f in diff);
  if (t.ai_triage && triageTouched) body.triage_correction = true; // a person's correction: counts in `triage stats`
  if (t.needs_review && (confirm || triageTouched)) body.needs_review = false; // someone looked at it
  return body;
}

/** Plain-language text for a failed write. */
export function errorText(err) {
  if (err.status === 409 && /has changed/.test(err.message)) {
    return 'Someone else changed this ticket while you were editing. Nothing was saved. Reload to see their changes, then redo yours.';
  }
  if (err.status === 403) return `You are not allowed to change this ticket: ${err.message}`;
  if (err.status === 401) return 'Your token was refused. Reload the page and sign in again.';
  return err.message || 'The change could not be saved.';
}

const opt = (value, label, current) => html`<option value="${value}" ${value === current ? 'selected' : ''}>${label}</option>`;

export function reviewBox(t) {
  if (!t.needs_review) return '';
  return html`<section class="block review-box" aria-labelledby="review-h">
    <h2 class="block-title" id="review-h">Check the triage</h2>
    <p>An AI chose this ticket's type, priority, component and version${t.confidence != null ? ` (${Math.round(t.confidence * 100)}% sure)` : ''}. A person should confirm it.</p>
    <p class="dim">Change anything that is wrong in <em>Edit ticket</em> and save: that corrects and confirms it. If it is right, confirm it as it is.</p>
    <p><button type="button" class="btn btn-primary" id="confirm-triage">Triage is correct</button></p>
    <p class="edit-msg" role="status" id="review-msg"></p></section>`;
}

export function editForm(t, { meta, releases, components, me }) {
  const versions = releases.filter((r) => !['released', 'cancelled'].includes(r.status)).map((r) => r.version);
  const versionOpts = [...new Set(['backlog', ...versions, ...(t.target_release ? [t.target_release] : [])])];
  const statuses = meta.statuses.filter((s) => s !== 'duplicate' || t.status === 'duplicate');
  const cur = (v) => v || '';
  return html`<form class="edit-form" id="edit-form" aria-labelledby="edit-h" novalidate>
    <h2 class="side-title" id="edit-h">Edit ticket</h2>
    <label>Status<select name="status">${statuses.map((s) => opt(s, statusLabel(s), t.status))}</select></label>
    <label>Priority<select name="urgency">${meta.urgencies.map((u) => opt(u, `${u} ${urgencyLabel(u)}`, t.urgency))}</select></label>
    <label>Type<select name="type">${meta.types.map((x) => opt(x, typeLabel(x), t.type))}</select></label>
    <label>Version<select name="target_release">
      ${t.target_release ? '' : opt('', releaseLabel('unset'), '')}
      ${versionOpts.map((v) => opt(v, releaseLabel(v), cur(t.target_release)))}</select></label>
    <label>Component<input type="text" name="component" list="component-list" maxlength="100" value="${cur(t.component)}" autocomplete="off"></label>
    <datalist id="component-list">${components.map((c) => html`<option value="${c}"></option>`)}</datalist>
    <label>Assignee<input type="text" name="assignee" maxlength="200" value="${cur(t.assignee)}" placeholder="Nobody" autocomplete="off"></label>
    ${me && me !== t.assignee ? html`<button type="button" class="link-btn" id="assign-me">Assign to me (${me})</button>` : ''}
    <div class="edit-actions"><button type="submit" class="btn btn-primary">Save changes</button></div>
    <p class="edit-msg" role="status" id="edit-msg"></p>
  </form>`;
}

export function commentForm() {
  return html`<form class="comment-form" id="comment-form" aria-labelledby="comment-h">
    <h3 class="side-title" id="comment-h">Add a comment</h3>
    <label class="sr-only" for="comment-body">Comment</label>
    <textarea id="comment-body" name="body" rows="4" maxlength="20000" placeholder="Write a comment. Markdown works."></textarea>
    <div class="edit-actions"><button type="submit" class="btn btn-primary">Comment</button></div>
    <p class="edit-msg" role="status" id="comment-msg"></p></form>`;
}

/** Wire the forms inside `root`. `reload()` redraws the page after a successful save. */
export function bindEdit(root, t, { api, me, reload }) {
  const say = (id, text, bad = false) => {
    const el = root.querySelector(`#${id}`);
    if (!el) return;
    el.textContent = text;
    el.classList.toggle('error', bad);
  };
  const run = async (btn, msgId, fn) => {
    btn.disabled = true;
    say(msgId, 'Saving…');
    try {
      await fn();
      await reload(); // redraws the page, so no further message is needed here
    } catch (err) {
      say(msgId, errorText(err), true);
      btn.disabled = false;
    }
  };

  const form = root.querySelector('#edit-form');
  if (form) {
    root.querySelector('#assign-me')?.addEventListener('click', () => { form.elements.assignee.value = me; });
    form.addEventListener('submit', (ev) => {
      ev.preventDefault();
      const values = Object.fromEntries(new FormData(form));
      const diff = changes(t, values);
      if (!Object.keys(diff).length) return say('edit-msg', 'Nothing to save: you have not changed anything.');
      run(ev.submitter || form.querySelector('button[type=submit]'), 'edit-msg', () => api.updateTicket(t.key, patchBody(t, diff)));
    });
  }
  root.querySelector('#confirm-triage')?.addEventListener('click', (ev) => {
    run(ev.currentTarget, 'review-msg', () => api.updateTicket(t.key, patchBody(t, {}, { confirm: true })));
  });
  const cform = root.querySelector('#comment-form');
  cform?.addEventListener('submit', (ev) => {
    ev.preventDefault();
    const body = cform.elements.body.value.trim();
    if (!body) return say('comment-msg', 'Write something first.', true);
    run(cform.querySelector('button[type=submit]'), 'comment-msg', () => api.comment(t.key, body));
  });
}
