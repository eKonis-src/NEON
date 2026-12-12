// Token entry. Not a routed page: app.js shows it whenever the API answers 401.
import { api, ApiError, auth } from '../api.js';
import { html, mount } from '../html.js';

export function renderConnect(el, { message, onDone }) {
  mount(el, html`
    <section class="page page-narrow connect">
      <h1 class="page-title">Connect to NEON</h1>
      <p class="lede">Paste your API token. It stays in this browser and is sent only to this server.</p>
      <form class="connect-form" id="connect-form">
        <label for="tok">API token</label>
        <input id="tok" name="token" type="password" autocomplete="off" spellcheck="false" placeholder="neon_…" required>
        ${message ? html`<p class="error" role="alert">${message}</p>` : ''}
        <button class="btn btn-primary" type="submit">Connect</button>
      </form>
      <p class="hint">Your token is in <code>~/.config/neon/config.json</code>. Running <code>neon ui</code> opens this page already connected.
        For a separate token per person, an admin runs <code>neon token create &lt;name&gt;</code>.</p>
    </section>`);
  const form = el.querySelector('#connect-form');
  form.querySelector('input').focus();
  form.onsubmit = async (e) => {
    e.preventDefault();
    const value = form.token.value.trim();
    if (!value) return;
    auth.set(value);
    try {
      await api.meta();
      onDone();
    } catch (err) {
      auth.clear();
      renderConnect(el, { message: err instanceof ApiError && err.status === 401 ? 'That token was refused. Check it and try again.' : err.message, onDone });
    }
  };
}
