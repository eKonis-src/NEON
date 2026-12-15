# NEON web UI: guide for agents (and humans) changing it

The UI is plain HTML, CSS and ES modules. **No build step, no npm, no framework.** Edit a file, reload
the browser, see the change. The NEON server serves this folder at `/` (`index.html`) and `/ui/*`.

## Run it

```bash
make run                                  # dev server on :6366 with ./data (no token needed locally)
neon ui                                   # prints the UI URL already signed in; --open opens it
```

Against an installed server the UI is at `http://127.0.0.1:6366/`. Paste a token (from
`~/.config/neon/config.json`) or use `neon ui`. The token stays in the browser's localStorage.

To keep a customised UI outside the code tree (so upgrades don't overwrite it), copy this folder and
point the server at it: `NEON_WEB_DIR=/srv/neon-web` in `/etc/neon/neon.env`, then
`sudo systemctl restart neon`. `NEON_WEB_DIR=off` turns the UI off.

## Map

```
index.html              shell: side menu (#nav, #project-pick, #side-foot) + <main id="main">
css/tokens.css          ALL colours, fonts, sizes. Colour per value: [data-type=bug] { --c: … }
css/base.css            reset, shell layout, page scaffolding (.page, .page-head, .page-title, .lede)
css/components.css      one section per component/page
js/app.js               boot + routing glue. You rarely need to touch it.
js/api.js               the ONLY place that calls fetch: one function per endpoint
js/router.js            #/<project>/<page>?query  ·  href() builds links  ·  list() splits a,b,c
js/html.js              html`` template that escapes everything · raw() · mount() · safeUrl()
js/format.js            human wording for enums (labels), dates
js/pages/index.js       page registry: the side menu is built from it
js/pages/*.js           one file per page
js/components/*.js      reusable pieces: filters, sort, donut, ticket-table, badges, markdown
```

## Add a page (2 steps)

1. Create `js/pages/my-page.js`:

```js
import { html, mount } from '../html.js';

export default {
  id: 'my-page',                       // unique
  path: 'my-page',                     // URL after the project: #/neon/my-page ; params: 'thing/:id'
  title: 'My page',                    // browser tab title
  nav: { label: 'My page', order: 45 },// omit `nav` for pages not in the side menu
  // navParent: 'tickets',             // highlight another menu entry (detail pages)

  async render(ctx) {
    const tickets = await ctx.api.tickets(ctx.project, { status: 'blocked', sort: 'urgency' });
    mount(ctx.el, html`
      <section class="page">
        <header class="page-head"><h1 class="page-title">${this.title}</h1></header>
        <ul>${tickets.map((t) => html`<li><a href="${ctx.href('ticket/:key', { key: t.key })}">${t.title}</a></li>`)}</ul>
      </section>`);
    // return () => { … }   optional cleanup (timers, listeners on window) run before the next page
  },
};
```

2. Import it in `js/pages/index.js` and add it to the array.

### What `ctx` holds

| field | |
|---|---|
| `el` | the `<main>` element to render into |
| `project`, `projectInfo` | current project slug and its record (`name`, `version`, `state`, …) |
| `projects` | all projects |
| `meta` | `/api/v1/meta`: `types`, `urgencies`, `statuses`, `active_statuses`, `closed_statuses`, `release_statuses`, `sort_keys`, `identity`, … Never hard-code these lists. |
| `params`, `query` | path params (`:key`) and URL query (strings) |
| `api` | `js/api.js` functions |
| `href(path, params?, query?)` | link to another page of this project |
| `setQuery(obj)` | rewrite the URL query without re-rendering (filters, sort) |

Errors thrown by `render` are shown by app.js; a 401 shows the token screen. You don't need try/catch.

## Rules that keep it safe and consistent

- **Always build markup with `html```.** Ticket text comes from user feedback and is untrusted.
  Interpolations are escaped; nested `html``` and arrays of them are kept. Use `raw()` only for
  markup you wrote yourself, never for data. For ticket prose use `markdown(text)` (components/markdown.js).
- **Links from data go through `safeUrl()`** (only http/https survive).
- **No inline `<script>` and no scripts from other origins**: the page is served with
  `Content-Security-Policy: script-src 'self'`. Inline `style="…"` is allowed (e.g. bar widths).
- **No network fetches except `js/api.js`.** Need data the API doesn't give? Add an endpoint (below).
- **Colours come from data attributes**, not JS: write `data-type="${t.type}"`, `data-urgency`,
  `data-status`, `data-rstatus` and use `var(--c)` in CSS. New colours go in `css/tokens.css`.
- **Filters and sort live in the URL query**, with the same names as the API filters
  (`status`, `urgency`, `type`, `release`, comma-separated; `sort=release,-urgency`). That's how the
  dashboard hands its filters to the Tickets page, and how anyone can link to a filtered view.
- Wording: sentence case, plain verbs, no all-caps labels. Labels for enum values are in `format.js`.

## Reusable components

```js
import { filterBar, filterDefs, readFilters, filtersToQuery } from '../components/filters.js';
import { sortPicker } from '../components/sort.js';
import { ticketTable, bindTicketTable } from '../components/ticket-table.js';
import { donut, bindDonut } from '../components/donut.js';
import { typeTag, urgencyTag, statusTag, releaseTag } from '../components/badges.js';
import { markdown } from '../components/markdown.js';
```

Whole-row links: use `bindTicketTable(el)` (or the same click-handler pattern), never a stretched `::after` overlay on a link inside a table row: Safari lets it escape the row and cover the page.

See `pages/tickets.js` (filters + sort + table) and `pages/dashboard.js` (donut + filters + hand-off).

## Add an API endpoint for the UI

1. Logic in `neon/store.py` (a `Store` method; reuse `_ticket_where` for ticket filters).
2. Route in `neon/server.py`: `@route("GET", f"/api/v1/projects/{SEG}/my-thing")`.
3. One line in `js/api.js`.
4. A test in `tests/` (see `tests/test_neon17_web.py`) and a row in the HTTP API table of `docs/DOCUMENTATION.md`.

Endpoints made for the UI so far: `GET /api/v1/meta`, `GET /projects/{slug}/stats` (counts per
type/urgency/status/release/component for any ticket filter, plus all known versions),
`GET /projects/{slug}/changes` (pull requests and commits from tickets' `fixed_in`), multi-key
`sort` and comma-separated `release` on the ticket list.

## Check your change

```bash
make test                                  # server + API tests
for f in $(find neon/web/js -name '*.js'); do node --check "$f"; done   # if node is installed
```

Then open the page, click through it, and check the browser console for errors. Check it at a
narrow width too (the side menu collapses under 860px).
