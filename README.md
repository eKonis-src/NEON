# NEON

An AI-native ticket service. You hand raw feedback to a Claude session; Claude reads the
project's brief and current state, splits the feedback into issues, checks for duplicates,
classifies each one, gives it an urgency (P0–P3), suggests a target release and files it with
its reasoning. NEON stores the tickets and keeps a full audit trail. You can then ask what's
going on, what changed, or for patch notes.

- **Zero dependencies**: Python 3.10+ standard library and SQLite (WAL mode, FTS5 for ticket search: included in the python.org, Debian/Ubuntu and GitHub Actions builds). No pip install.
- **Robust**: transactional writes, append-only audit log, schema migrations, systemd watchdog,
  health-probe timer that restarts the service, and integrity-checked backups every 6h with retention.
- **Agent-first**: JSON everywhere, a `neon` CLI built for tool use, and five Claude skills.

```
 feedback ──▶ Claude session ──(neon-feedback skill)──▶ neon CLI ──HTTP+token──▶ neon server ──▶ SQLite (WAL)
                    ▲                                                              │                 │
                    └──── neon-status / neon-release / neon-project skills ◀───────┘     neon-backup.timer (6h)
                                                                                         neon-health.timer (2m)
```

## Install on a server

```bash
git clone <this repo> NEON && cd NEON
sudo ./scripts/install.sh
```

The installer is idempotent (run it again to upgrade). It:

| what | where |
|------|-------|
| code (CLI symlinked to `/usr/local/bin/neon`) | `/opt/neon` |
| database | `/var/lib/neon/neon.db` |
| backups | `/var/backups/neon` |
| server config + API token (generated once) | `/etc/neon/neon.env` (root:neon 0640) |
| client config for the user who ran sudo, with a per-actor token named after that user (never the admin token) | `~/.config/neon/config.json` (0600) |
| Claude skills | `~/.claude/skills/neon-*` |
| systemd units | `neon.service`, `neon-backup.timer`, `neon-health.timer` |

The API listens on `127.0.0.1:6366` by default. To reach it from other machines, put it behind
a reverse proxy with TLS (or an SSH tunnel / Tailscale) instead of binding it publicly; every
`/api/v1` call needs the bearer token.

Then register your project (or ask Claude to do it with the `neon-project` skill):

```bash
neon project create myapp --name "My App" --prefix APP --version 1.0.0 --brief-file BRIEF.md
neon -p myapp project update --state "Beta. 1.1.0 in progress. Release freeze from Dec 15."
```

Set `default_project` in `~/.config/neon/config.json` so you can drop `-p`.

### Project settings

Each project has a `settings` object of documented keys (unknown keys and bad values are rejected
with 400; `GET /api/v1/meta` lists them with their defaults). The API always returns the effective
settings (stored values over the defaults).

| key | default | meaning |
|-----|---------|---------|
| `triage_policy` | every field `{"auto_apply_min_confidence": 0.6}` | how much the AI triage may decide on its own, per field (`type`, `urgency`, `target_release`): `"auto"` applies the AI's value, `"suggest"` always queues it for human review, `{"auto_apply_min_confidence": N}` (or just `N`) queues it when the ticket's `confidence` is below N |
| `completion_status` | `"in_review"` | the status a coding agent sets on its ticket once its pull request is open: `in_review` (a person reviews, merges and closes) or `done`. Used by `neon ticket brief` and the `neon-work` skill; shown in `project list` |

```bash
neon project update --setting triage_policy.urgency=0.8 --setting triage_policy.type=auto
neon project update --setting triage_policy.target_release=suggest
neon project update --settings-json '{"triage_policy": {"type": "suggest", "urgency": "suggest", "target_release": "suggest"}}'
neon project update --setting triage_policy=null      # back to the default (null resets a key or one field)
neon project update --setting completion_status=done  # agents close their tickets as done instead of in_review
```

`--setting KEY=VALUE` takes JSON values (anything that doesn't parse is a string) and dotted paths
into object settings; `--settings-json` takes a JSON object (or `-` for stdin). Changes are logged as
`project_updated` events with the old and new settings.

**Triage review queue.** A ticket filed by AI triage (it has a `confidence` or an `ai_rationale`)
whose fields the project's `triage_policy` does not let through gets `needs_review: true`; the create
response lists the `review_reasons` (e.g. `urgency: confidence 0.7 < 0.8`) and a `review_requested`
event records them. Tickets a person classifies by hand (no confidence, no rationale) are never
queued. Active tickets awaiting review show up in `neon summary` as the `needs_review` attention kind
and in `neon ticket list --needs-review`. Clear the flag once a human has checked (or corrected) the
triage: `neon ticket update APP-12 --reviewed [--urgency P1]`. `--needs-review` queues a ticket by
hand (on create it overrides the policy either way, as does `"needs_review"` in the payload). A new
team can start with everything on `suggest` and loosen fields as triage proves reliable.

### Tokens and who shows up in the audit log

There are two kinds of bearer token:

- **Admin token**: `NEON_TOKEN` in `/etc/neon/neon.env`, generated by the installer and written
  to the installing user's `~/.config/neon/config.json`. It can do everything, including managing
  the other tokens. Changes made with it are recorded as `admin`.
- **Per-actor tokens**: one per person or agent (`alice`, `bob`, `claude-ci`...), created with the
  admin token. They can use the whole `/api/v1` API except token management (403). Changes made
  with one are recorded under the token's name. Only a sha256 hash is stored on the server.

The actor in the audit log comes from the token, not from what the client claims. If the client
also sends `X-Neon-Actor` (the CLI's `--actor` / `NEON_ACTOR` / config `actor`) and it differs,
it is kept only as an "on behalf of" note: alice's token with `--actor claude` is recorded as
`alice (via claude)`. With no `NEON_TOKEN` at all (localhost development) the header, or
`anonymous`, is recorded as before.

The installer already gives the user who ran it (and the Claude skills, which use the same
client config) a per-actor token named after that user (`NEON_CLIENT_TOKEN_NAME=...` overrides the
name). The admin token stays only in `/etc/neon/neon.env`; use it for token management:

```bash
sudo bash -c 'set -a; . /etc/neon/neon.env; neon token list'
```

Upgrading from 0.2.0 or earlier: those installers copied the admin token into the client config.
Re-running `sudo ./scripts/install.sh` replaces it with a per-actor token (if a token with that
name already exists it is rotated, so its old secret stops working). Other per-actor tokens
already in the config are kept.

Give each other person and agent their own token:

```bash
neon token create alice          # prints {"name", "token", "created_at"}; the token is shown only once
```

and put it in their `~/.config/neon/config.json` (mode 0600) instead of the admin token:

```json
{"url": "http://127.0.0.1:6366", "token": "neon_...", "actor": "alice", "default_project": "myapp"}
```

Names are 1–40 characters: lowercase letters, digits, `.`, `_`, `-` (`admin` and `anonymous`
are reserved).

```bash
neon token list                  # names, created_at/by, last_used_at (updated at most once a minute), revoked_at
neon token rotate alice          # new secret, the old one stops working at once
neon token revoke alice          # stops working; the row is kept (rotate re-activates it with a new secret)
```

Token creation, rotation and revocation are written to the server log (`journalctl -u neon`)
with the acting identity. They are not project events. Keep the admin token for administration
and give day-to-day users and agents per-actor tokens.

## Using it from Claude

The skills are picked up automatically by any Claude Code session on the server:

| skill | say things like |
|-------|-----------------|
| `neon-feedback` | "Log this feedback: *users on Safari can't log in since yesterday, also someone wants CSV export*" |
| `neon-status` | "What's ongoing on myapp?", "Any updates since Monday?", "What's in 1.4.0?", "Status of APP-12" |
| `neon-release` | "Write the patch notes for 1.4.0", "Ship 1.4.0 and move what's left to 1.4.1" |
| `neon-project` | "Update the project state: we're in freeze", "Close APP-12, fixed in a1b2c3", "APP-15 is a duplicate of APP-9" |
| `neon-work` | "Work on APP-12", "Fix APP-7 and close it when done", "Start agents on the 1.4.0 tickets" |

`neon-work` hands tickets to Claude coding agents. For one ticket or every active ticket of a
release it claims the ticket, gives the agent `neon ticket brief KEY` as its task, and picks a
subagent (small, well-scoped tickets) or a separate Claude Code session (large or multi-component
ones), stating why. Release runs are ordered by urgency and `blocks` links, tickets touching the same
component run one after another, and the plan is shown for your OK first. Each ticket gets its own
branch and PR, with `fixed_in` set to the PR URL and the status from the project's
`completion_status` setting (`in_review` by default; "...and close it when done" overrides it for
that one ticket, never for a whole release). It ends with a roll-up table.

What triage produces for each ticket: `type` (bug, feature, improvement, performance, security,
docs, chore, question), `urgency` (P0–P3), `target_release` (a version or `backlog`),
`component`, `tags`, the verbatim `raw_feedback`, the `ai_rationale` and a `confidence` score.
Release suggestions start from a semver rule (`neon suggest-release`) that Claude can override
with a stated reason:

| urgency | meaning | default release |
|---------|---------|-----------------|
| P0 | critical: outage, data loss, security | hotfix (next patch, now) |
| P1 | high: core flow broken, no workaround | next patch (features: next minor) |
| P2 | medium: has a workaround | next minor (or a minor that's already planned) |
| P3 | low: polish, nice to have | `backlog` |

## Web UI

The server also serves a read-only web UI at `/` (same port, same tokens): a dashboard with the
ticket mix by type, filters on priority, version and status and a one-click hand-off to the ticket
list with those filters applied; a ticket list with filters, search and a two-level ordering
(for example version, then priority inside each version); ticket details with triage reasoning,
reports, links and history; releases with patch notes; the pull requests that closed tickets
(from `fixed_in`); the activity log; and the project brief and state.

```bash
neon ui            # prints http://127.0.0.1:6366/#/<project>/dashboard?token=... ; --open opens it
```

The token in that link is kept by the browser (localStorage) and removed from the address bar;
you can also paste a token on the page. Remote access goes through the same reverse proxy or
tunnel as the API. The UI is plain HTML/CSS/ES modules in `neon/web/` with no build step:
see [`neon/web/AGENTS.md`](neon/web/AGENTS.md) to change it or add a page (or have Claude do it).
`NEON_WEB_DIR=/path` serves a customised copy instead, `NEON_WEB_DIR=off` turns the UI off.

## CLI

```bash
neon summary                                    # brief, state, version, counts, urgent + most reported tickets, attention items
neon summary --stale-days 14                    # blocked tickets count as stale after 14 days (default 7)
neon ticket list --status active --brief        # ongoing work (active = open,in_progress,blocked,in_review)
neon ticket list --urgency P0,P1 -q "login"     # filter + search
#   -q: full-text search, stemmed ("searching" finds "Search is slow"), all words must match, or an
#   exact key (-q APP-12); results ranked by relevance with a "score" unless --sort is given
neon ticket similar --text "search takes forever on big projects" [--status active|closed|all] [--limit 5]
                                                # dedupe: top-N similar tickets, score 0..1 + matched_terms (--text - reads stdin)
neon ticket list --since 7d --sort updated
neon ticket list --status active --sort reports --brief   # most reported first (report_count DESC)
neon ticket show APP-12 / history APP-12
neon ticket brief APP-12 [--json] [--completion done|in_review]
                                                # self-contained Markdown task for a coding agent: problem, repro,
                                                # acceptance criteria, verbatim reports/comments fenced as untrusted
                                                # data, links, component, release, repo_url, branch name
                                                # (app-12-<title-slug>) and the completion rule (project setting,
                                                # or --completion for this ticket)
#   lists (ticket list/similar/history, updates, project/release/token list) print an aligned table
#   on a terminal and JSON when piped; force either with --format table|json or NEON_FORMAT=table|json
neon ticket create --title ... --type bug --urgency P1 --release 1.0.1   # or --json - for a full payload
neon ticket update APP-12 --status done --fixed-in a1b2c3 --resolution "Saving large files no longer crashes"
                                                # create/update print warnings to stderr (also in the JSON "warnings" list),
                                                # e.g. done without target_release or without fixed_in; the write still happens
neon ticket claim APP-12 [--assignee bob] [--comment ...]   # atomically take an open, unassigned ticket:
                                                # in_progress + assignee; 409 if someone else holds it or it isn't open
neon ticket update APP-12 --add-tag ux,login --remove-tag triage   # edit tags without resending the list
neon ticket list --needs-review                 # triage review queue (see Project settings)
neon ticket update APP-12 --reviewed            # a human checked the triage: clear needs_review
neon project update --setting triage_policy.urgency=0.8   # project settings: --setting KEY=VALUE / --settings-json
neon ticket update APP-12 --status in_review --expect-version 7    # alias --if-unchanged: 409 and no change unless
                                                # the ticket is still at that version (`version` in `ticket show`)
neon ticket link APP-12 APP-15 --kind blocks    # kinds: relates, blocks, regression_of, duplicate_of
neon ticket unlink APP-12 APP-15 --kind blocks  # links show up in `ticket show` (both directions)
neon ticket report APP-12 --feedback "<verbatim>" --source email --reporter bob   # duplicate report: report_count+1
                                                # --feedback - reads the feedback from stdin
neon updates --since 24h                        # audit-log activity feed, one line per event on a terminal
neon updates --after-event 1234                 # events after id 1234, oldest first (gap-free polling cursor)
neon suggest-release --urgency P2 --type feature
neon release list | create 1.1.0 | update 1.1.0 --status in_progress | ship 1.1.0 --carry-over-to 1.1.1
                                                # ship needs an existing release (404 otherwise); --create to make it on the fly
#   ship refuses (409) while active tickets still target the release: --carry-over-to moves them,
#   --force ships anyway and lists them as "unfinished"
#   --carry-over-to must not be the shipped version or a released/cancelled release (400); an unknown
#   version is recorded as a planned release (response: "carry_over_release_created": true)
#   ship is the only way to release: create/update with --status released is refused (400)
#   moving a shipped release back (update X --status planned|in_progress|cancelled) is 409 unless
#   --reopen: clears released_at, records release_reopened; project version is not rolled back
neon patchnotes --version 1.1.0 [--format json] # or --since 14d
neon patchnotes --version 1.1.0 --draft         # preview: all tickets of 1.1.0 (not wontfix/duplicate), with status
neon patchnotes --version 1.1.0 --with-resolution  # append " — <resolution note>" to lines that have one (combines with --draft)
neon health
neon ui [--open] [--no-token]                   # web UI link for the current project
neon token create alice | list | rotate alice | revoke alice   # per-actor tokens (admin token only)
```

Configuration comes from flags, then `NEON_URL` / `NEON_TOKEN` / `NEON_PROJECT` / `NEON_ACTOR`,
then `~/.config/neon/config.json`.

## HTTP API

All JSON. `/api/v1/*` requires `Authorization: Bearer <token>`: the admin token or an active
per-actor token (unknown or revoked → 401). The audit-log actor is derived from the token
(`admin` or the token's name). A differing `X-Neon-Actor` header is added as `<name> (via <header>)`.

| method & path | |
|---|---|
| `GET /healthz` | liveness (process up), no auth |
| `GET /readyz` | readiness: DB reachable and writable, schema current, disk space, backup age. `ok` / `degraded` → 200, `fail` → 503 |
| `GET /metrics` | Prometheus text: ticket gauges, DB size, backup age, uptime, webhook counters (when enabled). Open unless `NEON_METRICS_TOKEN` is set; then it needs `Authorization: Bearer` with that token (or the main token) |
| `GET /`, `GET /ui/*` | web UI static files (no auth: they hold no data; the page calls `/api/v1` with the user's token). Served with a strict CSP. `NEON_WEB_DIR` overrides the folder, `off` disables |
| `GET /api/v1/meta` | enumerations for clients (types, urgencies, statuses, active/closed statuses, release statuses, link kinds, sort keys, attention kinds), `project_settings` (each settings key with its `default` and `description`), server version, and the caller's `identity` |
| `GET, POST /api/v1/projects` | list / create |
| `GET, PATCH /api/v1/projects/{slug}` | brief, state, version, name, repo_url, `settings`. GET returns the effective settings; PATCH `{"settings": {...}}` merges by key: a key replaces that setting, `null` resets it to the default, and a dotted key (`"triage_policy.urgency": 0.8`) sets or resets one field. Unknown keys / invalid values → 400. Also accepted on `POST /api/v1/projects` |
| `GET /api/v1/projects/{slug}/summary?stale_days=7` | dashboard, plus `attention` (≤50 items `{kind, key, title, urgency, status, target_release, detail}`, sorted by urgency then kind) and `attention_counts` per kind (uncapped). Kinds: `urgent_not_started` (P0/P1 still open), `urgent_unassigned` (active P0/P1, no assignee), `needs_review` (active, triage awaiting human review, see *Project settings*), `stale_blocked` (blocked, no update for more than `stale_days`, 1–365, default 7), `released_target` / `cancelled_target` (active, targeting a released / cancelled release), `no_release` (active, no target release; `backlog` counts as scheduled). Closed tickets never appear; `most_reported` = top 5 active tickets with `report_count` > 1 |
| `GET /api/v1/projects/{slug}/events?since=&after_id=&limit=` | activity feed, oldest first. Without `after_id`: the newest `limit` (default 200, max 2000) events; `since` is inclusive (`ts >= since`). `after_id` is a cursor: only events with `id > after_id`, the *oldest* `limit` of them, so passing the last `id` you received pages forward with no gaps or repeats (also on `GET /api/v1/tickets/{key}/events`) |
| `GET /api/v1/projects/{slug}/suggest-release?urgency=&type=` | release suggestion |
| `GET /api/v1/projects/{slug}/patchnotes?version=\|since=&format=md\|json&include_chores=1&draft=1&with_resolution=1` | patch notes; `draft=1` (needs `version`) previews all non-wontfix/duplicate tickets of the version with their status; `with_resolution=1` appends ` — <resolution_note>` to Markdown lines that have one. JSON items include `fixed_in` and `resolution_note` |
| `GET, POST /api/v1/projects/{slug}/releases` · `PATCH .../releases/{v}` · `POST .../releases/{v}/ship` | releases (`status: released` only via `.../ship`; POST/PATCH with it → 400; PATCH out of `released` needs `"reopen": true`, else 409) |
| `GET, POST /api/v1/projects/{slug}/tickets` | filters: `status, urgency, type, release, component, assignee, tag, needs_review, q, updated_since, sort, limit` (`needs_review=true\|false`: the triage review queue). POST computes `needs_review` from the project's `triage_policy` (an explicit `"needs_review": true\|false` wins) and returns `review_reasons`. `q` is a full-text search (FTS5, porter stemming) over title, description, raw_feedback, component and tags, every word must match (or equal a ticket key); with `q` results are ordered by relevance (`sort=relevance`, the default then) and carry a `score` (bm25, higher = better); `sort=relevance\|urgency\|updated\|created\|reports` (reports = most reported first), or a comma-separated multi-key order over `release, urgency, status, type, created, updated, reports, key` (natural order: earliest version first with `backlog` then no version last, most urgent, workflow order, A–Z, newest, most reported, lowest key; prefix `-` to reverse), e.g. `sort=release,urgency`. `release` takes several comma-separated values; besides versions: `backlog`, `unset` (no target) and `none`/`unscheduled` (either). `updated_since` is inclusive (`updated_at >= updated_since`), see *Polling for changes* |
| `GET /api/v1/projects/{slug}/stats` | same filters as the ticket list (`status, urgency, type, release, component, assignee, tag, q, updated_since`): `total` and counts `by_type`, `by_urgency`, `by_status` (every value, zeros included), `by_release` (semver order, `backlog`, then `unset`), `by_component`, plus `versions` (every version known to the project, unfiltered) and `facets` (the same `type`, `urgency`, `status`, `release`, `component` counts with that dimension's own filter left out, for filter pickers) |
| `GET /api/v1/projects/{slug}/changes?release=` | code changes recorded in tickets' `fixed_in`, newest first: pull/merge request URLs (`kind: pull_request`, `number`), else commit SHAs (`commit`), links or notes. Tickets sharing a pull request are grouped: `{id, kind, url, number, commits, raw, releases, last_at, tickets[]}` |
| `GET /api/v1/projects/{slug}/tickets/similar?text=&status=active\|closed\|all&limit=5` | dedupe: tickets most similar to free text (any significant term may match; stopwords and 1–2 char words dropped), ranked by bm25. Each: `key, title, status, urgency, type, target_release, score` (0..1, relative to the best hit) and `matched_terms`. `limit` 1–50; empty `text` → 400 |
| `GET, POST /api/v1/tokens` | admin token only (else 403): list per-actor tokens (no secrets) / create `{"name"}` → 201 `{name, token, created_at}`; the token is shown only once |
| `POST /api/v1/tokens/{name}/revoke` · `POST .../rotate` | admin only: revoke (row kept) / issue a new secret (old one stops working) |
| `GET, PATCH /api/v1/tickets/{key}` · `POST .../comments` · `GET .../events` | single ticket (PATCH `"needs_review": false` = triage reviewed); GET includes `comments`, `report_count`, `reports` and `links` (`kind, key, title, status, direction`; incoming links use `blocked_by`, `has_regression`, `duplicated_by`) |
| optimistic concurrency on `PATCH /api/v1/tickets/{key}` | every ticket has an integer `version` (bumped on each change to it, including comments, links and reports); GET/PATCH/claim answer with `ETag: "<version>"`. Send `If-Match: "<version>"` (stale → **412**) or `"expected_version": N` in the body (stale → **409**): the check runs inside the write transaction and a mismatch changes nothing. `If-Match: *` or no header = unconditional. `"add_tags"` / `"remove_tags"` (list or comma string) edit the tag set atomically; they can't be combined with `"tags"` (whole-list replace) and the 30-tag cap is an error (400), not a silent truncation |
| `GET /api/v1/tickets/{key}/brief?format=md\|json&completion_status=in_review\|done` | agent task brief (`text/markdown`, or JSON with the same parts plus `markdown`): ticket fields, project `repo_url`, `branch` (`<key>-<title slug>`), problem, `repro` and `acceptance_criteria` (taken from the description's headings), verbatim `raw_feedback`, `reports`, `comments`, `links`, and `completion` (`status`, `source`: `project` setting or `override`, `rule`, `command`). All ticket-supplied text is in fenced blocks labelled as untrusted data (fences longer than any backtick run inside, so text cannot break out). On the server, not only in the CLI, so the web UI, an MCP server or any client gets the same brief |
| `POST /api/v1/tickets/{key}/claim` | `{"assignee"?, "comment"?, "expected_version"?}`: atomic claim. Succeeds (200, `status: in_progress`, `assignee` set) only if the ticket is `open` and unassigned, or already assigned to the same assignee (idempotent; a blocked/in_review holder keeps its status); otherwise **409** and nothing changes. Of concurrent claims exactly one wins. `assignee` defaults to the per-actor token's name (admin token / no auth: `X-Neon-Actor`). Honours `If-Match` (412) |
| `POST /api/v1/tickets/{key}/links` · `POST .../links/remove` | `{"to": "KEY", "kind": "relates\|blocks\|regression_of\|duplicate_of"}`: add (201; 409 if it exists) / remove a link. `duplicate_of` must stay in the same project and mirrors the ticket's `duplicate_of` field; `relates` is symmetric |
| `POST /api/v1/tickets/{key}/reports` | `{"feedback": "...", "source": "...", "reporter": "..."}` (feedback required): another report of the same issue. Increments `report_count`, bumps `updated_at`, logs a `report` event (body = feedback, field = source, new_value = reporter); returns the ticket (201) |

Ticket writes (create, update, comment) return the ticket plus a `warnings` list (always present, possibly
empty) of non-blocking hints: a `done` ticket without `target_release` (or with `backlog`) won't appear in
any versioned patch notes, and a `done` ticket should record `fixed_in`. Tickets carry optional
`fixed_in` (commit SHA, PR URL…, max 500 chars) and `resolution_note` (user-facing, max 5000 chars).

Nothing is ever deleted through the API. Tickets are closed as `done`, `wontfix` or `duplicate`.

### Polling for changes

Every write transaction takes one timestamp after it holds the database write lock, strictly
greater than any timestamp already committed (at least 1 ms after the newest event, even if the
wall clock steps back). All `created_at` / `updated_at` / `closed_at` / event `ts` values a
transaction writes are that timestamp, so timestamp order is commit order. To poll without missing
anything:

- `updated_since` (and `since`) are inclusive. Use as checkpoint the largest `updated_at` (or event
  `ts`) you have received, not your own clock: a write in flight while you polled can carry a
  timestamp a few milliseconds before your clock reading. Tickets at exactly the checkpoint come back
  again; dedupe by key and `updated_at`.
- Or follow the audit log with the event-id cursor: `GET .../events?after_id=<last id>`
  (`neon updates --after-event ID`).

## Operations

**Health.** `neon-health.timer` runs `python3 -m neon.health` every 2 minutes. Exit codes:
0 ok, 1 degraded (stale backup, logged, no action), 2 failing (`neon.service` is restarted).
`neon.service` also has `Restart=always`, and its systemd watchdog is pinged only while the DB
check passes, so a hung process is killed and restarted within 30s.

```bash
make status          # service + timers
neon health          # readiness JSON
journalctl -u 'neon*' -f
curl -s localhost:6366/metrics
```

**Metrics access.** `/metrics` is unauthenticated by default (for backward compatibility) and
shows project slugs and ticket counts. Set `NEON_METRICS_TOKEN` in `/etc/neon/neon.env` to
require `Authorization: Bearer <metrics token>` on it (the main `NEON_TOKEN` is accepted too);
other requests get 401. Give the metrics token to your Prometheus scraper
(`authorization: { credentials: ... }` in the scrape config) instead of the API token.
`/healthz` and `/readyz` stay open for probes.

```bash
curl -s -H "Authorization: Bearer $NEON_METRICS_TOKEN" localhost:6366/metrics
```

When you expose NEON through a reverse proxy, block `/metrics` there as well and scrape it on
localhost (or over your private network) only. For nginx:

```nginx
location = /metrics { deny all; }
```

**Backups.** `neon-backup.timer` runs every 6h (and catches up after downtime). Each backup is
an online SQLite snapshot, safe while the server is writing. It is checked with `PRAGMA integrity_check`
before it is kept, then gzipped, fsynced and atomically renamed. Retention keeps the newest 28
plus one per day for 30 days. Set `NEON_BACKUP_REMOTE=user@host:/path/` in `/etc/neon/neon.env`
to rsync the backup dir off the box after each run. **Do this.** A backup on the same disk
does not protect you if the server dies.

```bash
sudo systemctl start neon-backup.service                     # backup now
sudo -u neon env $(sudo cat /etc/neon/neon.env | xargs) PYTHONPATH=/opt/neon python3 -m neon.backup list
# restore (the current DB is kept as neon.db.pre-restore-<ts>)
sudo systemctl stop neon
sudo -u neon env $(sudo cat /etc/neon/neon.env | xargs) PYTHONPATH=/opt/neon \
     python3 -m neon.backup restore /var/backups/neon/neon-<ts>.db.gz
sudo systemctl start neon
```

**Webhooks.** NEON can POST to one or more URLs when an urgent ticket arrives, so a P0 filed at
3am does not wait for someone to ask. It notifies on:

- `ticket_created` with urgency at or above `NEON_WEBHOOK_MIN_URGENCY` (default `P1`),
- `ticket_urgency_changed` when a ticket is raised *into* that threshold (e.g. P2 → P1; P1 → P0 does not notify again),
- `release_shipped`, for every shipped release.

To post into Slack, create an [incoming webhook](https://api.slack.com/messaging/webhooks) for the
channel and add it to `/etc/neon/neon.env`, then `sudo systemctl restart neon`:

```bash
NEON_WEBHOOK_URLS=https://hooks.slack.com/services/T000/B000/XXXX   # comma-separate several URLs
NEON_WEBHOOK_MIN_URGENCY=P1   # P0 = only critical
NEON_WEBHOOK_TIMEOUT=5        # seconds per attempt
```

Only `http`/`https` URLs are accepted; the server refuses to start on a bad value. Each event is
POSTed as JSON. Slack shows `text`, and other receivers can use the structured `neon` object:

```json
{"text": ":rotating_light: P0 bug NEON-12: Title (project neon) — target 0.2.1",
 "neon": {"event": "ticket_created", "project": "neon", "actor": "claude", "ts": "2026-12-10T03:12:09.412Z",
          "ticket": {"key": "NEON-12", "title": "Title", "type": "bug", "urgency": "P0",
                     "status": "open", "target_release": "0.2.1"}}}
```

`ticket_urgency_changed` adds `"previous_urgency": "P2"`, and `release_shipped` carries
`"release": {"version": "0.2.1", "title": "..."}` instead of `ticket`. Deliveries run on a
background thread after the write is committed, so a slow or dead receiver never delays the
API. Each delivery is retried 3 times (after 0.5s, 2s and 5s) on connection errors, 5xx and 429,
then logged as a warning. If more than 1000 deliveries are waiting, new ones are dropped and logged.
Pending deliveries are lost on restart. Logs show only the scheme and host of a URL, because the
path is the secret. Watch `neon_webhooks_total{result="delivered|failed|dropped"}` in `/metrics`.

## Development

```bash
make test     # unit + API tests (stdlib unittest)
make smoke    # end-to-end: real server, CLI, backup, verify, health probe
make run      # dev server with ./data
```

CI (`.github/workflows/ci.yml`) runs ruff, shellcheck and a skill frontmatter check. It runs
the tests on Python 3.10, 3.12 and 3.13, the smoke test, and a full `install.sh` on a systemd runner
that checks the service, the health unit and `/readyz`. It also runs every night.

Schema changes: add a new numbered entry to `MIGRATIONS` in `neon/db.py`. Never edit an
existing one. Migrations run automatically at startup.

## Layout

```
neon/web/    web UI: index.html · css/ · js/ (api, router, pages/, components/) · AGENTS.md (how to change it)
neon/        server.py (HTTP) · store.py (logic) · brief.py (agent task briefs) · db.py (schema) · cli.py · backup.py · health.py · config.py · webhooks.py
skills/      neon-feedback · neon-status · neon-release · neon-project · neon-work   (Claude skills)
deploy/      systemd units + neon.env.example
scripts/     install.sh · smoke.sh
tests/       test_neon.py
```
