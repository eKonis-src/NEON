# NEON documentation

The full reference for NEON: installation details, configuration, remote access, the Claude
skills, the CLI, the HTTP API and operations. For a short introduction and a Quick-Start, see the
[README](../README.md).

## Contents

- [Overview](#overview)
- [Install on a server](#install-on-a-server)
  - [Project settings](#project-settings)
  - [Tokens and who shows up in the audit log](#tokens-and-who-shows-up-in-the-audit-log)
- [Remote access](#remote-access)
- [Add a collaborator](#add-a-collaborator)
- [Using it from Claude](#using-it-from-claude)
  - [Measuring and tuning AI triage](#measuring-and-tuning-ai-triage)
  - [Feedback inbox (unattended intake)](#feedback-inbox-unattended-intake)
  - [MCP server (`neon mcp`)](#mcp-server-neon-mcp)
  - [Context size: small or extended](#context-size-small-or-extended)
  - [Other MCP clients and local models](#other-mcp-clients-and-local-models)
- [Web UI](#web-ui)
- [CLI](#cli)
- [HTTP API](#http-api)
  - [API description and error codes](#api-description-and-error-codes)
  - [Duplicates](#duplicates)
  - [Watchers](#watchers)
  - [Polling for changes](#polling-for-changes)
- [Operations](#operations): health, metrics access, connection limits, backups, webhooks
  - [GitHub pull-request webhook](#github-pull-request-webhook)
- [Development](#development)
  - [Maintaining the small workflows](#maintaining-the-small-workflows-known-cost-further-development)
  - [Triage eval (`make eval-triage`)](#triage-eval-make-eval-triage)
- [Layout](#layout)

## Overview

An AI-native ticket service. You hand raw feedback to a Claude session; Claude reads the
project's brief and current state, splits the feedback into issues, checks for duplicates,
classifies each one, gives it an urgency (P0–P3), suggests a target release and files it with
its reasoning. NEON stores the tickets and keeps a full audit trail. You can then ask what's
going on, what changed, or for patch notes.

- **Zero dependencies**: Python 3.10+ standard library and SQLite (WAL mode, FTS5 for ticket search: included in the python.org, Debian/Ubuntu and GitHub Actions builds). No pip install.
- **Robust**: transactional writes, append-only audit log, schema migrations, systemd watchdog,
  health-probe timer that restarts the service, and integrity-checked backups every 6h with retention.
- **Agent-first**: JSON everywhere, a `neon` CLI built for tool use, an MCP server, and five Claude skills.
- **Measured triage**: accuracy on human-reviewed tickets only, random audit samples, a calibration
  report for the confidence threshold, and past corrections fed back to Claude as precedents.
- **Closes the loop**: web UI editing, ticket watchers with notifications, an optional GitHub
  pull-request webhook, and per-reporter "you asked, we shipped" drafts at release time.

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

The installer is idempotent (run it again to upgrade). It restarts the service before its own
backup runs, so take one first when upgrading: `sudo systemctl start neon-backup.service` (the
database migrates on start; migrations are additive). It:

| what | where |
|------|-------|
| code (CLI symlinked to `/usr/local/bin/neon`) | `/opt/neon` |
| database | `/var/lib/neon/neon.db` |
| backups | `/var/backups/neon` |
| server config + API token (generated once) | `/etc/neon/neon.env` (root:neon 0640) |
| client config for the user who ran sudo, with a per-actor token named after that user (never the admin token) | `~/.config/neon/config.json` (0600) |
| Claude skills, in the chosen [context size](#context-size-small-or-extended) | `~/.claude/skills/neon-*` |
| systemd units | `neon.service`, `neon-backup.timer`, `neon-health.timer` |

The API listens on `127.0.0.1:6366` by default. To reach it from other machines, put it behind
a reverse proxy with TLS, or use Tailscale or an SSH tunnel, instead of binding it publicly: see
[Remote access](#remote-access). Every `/api/v1` call needs the bearer token.

**Host allow-list and browser protection.** `127.0.0.1`, `localhost` and `[::1]` (any port) are always
accepted in the `Host` header; `NEON_ALLOWED_HOSTS` adds more (comma-separated host names, e.g.
`NEON_ALLOWED_HOSTS=neon.example.com`, or `*` for any). Other hosts get **421**, which stops DNS-rebinding
pages from reading the API or `/metrics`.

- Without `NEON_TOKEN` (localhost development) the allow-list is always on, and because any web page
  could otherwise write to the unauthenticated API, requests with a foreign `Origin` get **403** and
  writes whose body isn't `Content-Type: application/json` get **415**. The CLI and the web UI
  (same-origin) already send what's needed.
- With `NEON_TOKEN` the allow-list applies only once `NEON_ALLOWED_HOSTS` or `NEON_PUBLIC_URL` is
  set, so existing deployments keep working. The host of `NEON_PUBLIC_URL` is always accepted, so
  behind a reverse proxy that forwards the public `Host` (Caddy does; nginx sends `127.0.0.1:6366`
  unless you set `proxy_set_header Host $host`) setting the public URL is enough; add other names
  (e.g. a Tailscale host name) to `NEON_ALLOWED_HOSTS`. Origin / Content-Type checks are not
  needed there: browsers never attach the bearer token to cross-site requests.
The CLI protects the token on the way: it never forwards `Authorization` when a redirect leaves the
configured host or downgrades `https://` to `http://` (a same-host `http://` -> `https://` upgrade
keeps it), and it warns on stderr when `url` is plain `http://` to a non-loopback host
(`NEON_ALLOW_HTTP=1` silences the warning, e.g. on a trusted VPN).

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
| `triage_audit_rate` | `0.1` | share (0 to 1; `0` disables) of AI-triaged tickets that the `triage_policy` would auto-apply but that are queued for human review anyway, as an *audit sample* (NEON-105). The server draws them at random when the ticket is created (never the model, never the payload); see *Audit samples* below |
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

**Audit samples.** Tickets that pass the policy are never reviewed, so there would be no ground truth
for exactly the tickets the policy trusts most. With `triage_audit_rate` above 0, each AI-triaged
ticket that would be auto-applied (no policy reason, no explicit `needs_review` in the payload) is
queued for review anyway with that probability: `needs_review: true`, `review_reasons: ["audit
sample"]`, `audit_sample: true` (also in `ai_triage`), and a `review_requested` event. They appear in
`neon ticket list --needs-review` (the `audit_sample` field) and in `neon summary` as a `needs_review`
attention item labelled "audit sample awaiting human review". The draw is made by the server with a
random generator the model cannot influence. Audit samples do not skip the P0/P1 webhook: the ticket
is created as usual and a sampled P0 still pages. The default rate is 0.1; raise it for a new project
or while few tickets are reviewed, set it to `0` to switch sampling off. Review one like any other
(`neon ticket update APP-12 --reviewed [--urgency P1]`); `neon triage stats` reports `audit_sample`, the
same summary restricted to audit samples, as the unbiased accuracy estimate (low-confidence tickets
queued by the policy are a biased sample).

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
neon token create alice          # prints {"name", "token", "created_at", "setup_command", "setup_note"}; the token is shown only once
```

and have them run the printed `setup_command` on their machine (see [Add a collaborator](#add-a-collaborator)),
or put the token in their `~/.config/neon/config.json` (mode 0600) by hand:

```json
{"url": "http://127.0.0.1:6366", "token": "neon_...", "actor": "alice", "default_project": "myapp"}
```

Check a client's setup with `neon whoami`: it prints who the server sees you as (`actor`, `name`,
`token_name`, `auth`: `admin` / `token` / `none`, `is_admin`), the server version and the URL and
default project in use. A 401 means the token is missing, wrong or revoked.

Names are 1–40 characters: lowercase letters, digits, `.`, `_`, `-` (`admin`, `anonymous`, `me`
and `none` are reserved).

**Integration actors (NEON-37).** `github` is reserved for the [GitHub pull-request
webhook](#github-pull-request-webhook), the only thing that records changes as `github`, so a
`github` entry in a ticket's history always means GitHub. Any name differing only in case or
surrounding spaces counts too. Requests can't take that name:

- `neon token create github` (`POST /api/v1/tokens`) → 400 `reserved for an integration`.
- Any `/api/v1` request whose `X-Neon-Actor` (`--actor`, `NEON_ACTOR`, config `actor`) has the
  identity `github`: `github` itself or annotated, `github (via x)` → 403, with any token and without
  `NEON_TOKEN`. Use your own name. Other names stay accepted, even similar ones: `GitHub Actions`,
  `github-actions`, `alice (via github)` (recorded under alice).
- A token named `github` created before 0.4.0 is not deleted and keeps working, but the server logs a
  warning at startup, `neon token list` warns on stderr (JSON: `"reserved": true`), and it can't be
  rotated or re-activated. Token names can't be changed: revoke it and give its owner a new token with
  another name (`neon token revoke github && neon token create github-alice`).

```bash
neon token list                  # names, created_at/by, last_used_at (updated at most once a minute), revoked_at
neon token rotate alice          # new secret, the old one stops working at once
neon token revoke alice          # stops working; the row is kept (rotate re-activates it with a new secret)
```

Token creation, rotation and revocation are written to the server log (`journalctl -u neon`)
with the acting identity. They are not project events. Keep the admin token for administration
and give day-to-day users and agents per-actor tokens.

## Remote access

NEON listens on `127.0.0.1:6366` and stays there. Other machines reach it through something that
adds TLS in front. Pick one of the two supported setups.

**A. Public internet with Caddy (automatic HTTPS).** On the server:

1. Point a DNS record (e.g. `neon.example.com`) at the server and open ports 80 and 443.
2. `sudo ./scripts/install.sh --public-url https://neon.example.com`: records `NEON_PUBLIC_URL` in
   `/etc/neon/neon.env`, writes a ready `/etc/neon/Caddyfile` (from
   [`deploy/caddy/Caddyfile`](../deploy/caddy/Caddyfile)) and prints these steps.
3. Install Caddy ([caddyserver.com/docs/install](https://caddyserver.com/docs/install), e.g. `sudo apt install caddy`).
4. `sudo install -m 0644 /etc/neon/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy`
   (Caddy gets a Let's Encrypt certificate and redirects `http://` to `https://`; `/metrics` is not proxied).
5. Give each person a token (`neon token create alice`, see [Add a collaborator](#add-a-collaborator))
   and check from another machine:
   `curl -H "Authorization: Bearer $TOKEN" https://neon.example.com/api/v1/projects` (without the header: 401).

**B. Private network: Tailscale or an SSH tunnel (low ops, nothing public).**

1. Tailscale: on the server `sudo tailscale serve --bg 6366`. Tailscale serves NEON at
   `https://<machine>.<tailnet>.ts.net` with a real certificate, reachable only inside your tailnet.
2. Record that address: `sudo ./scripts/install.sh --public-url https://<machine>.<tailnet>.ts.net`.
3. No Tailscale? Each user opens a tunnel, `ssh -N -L 6366:127.0.0.1:6366 user@server`, and keeps
   `url` at `http://127.0.0.1:6366` (the token goes through SSH, never over the network in clear).

Rules the server and CLI enforce, so the token never goes over plain HTTP:

- `NEON_PUBLIC_URL` must be `https://` (or a loopback URL for tunnels); it must be `scheme://host[:port]`
  with no path. It is what `neon ui` (run on the server), the installer, `/version`, `/readyz` and the
  health probe show. The health probe also checks `<public url>/healthz`: if the proxy is down the result
  is `degraded`, NEON is not restarted.
- A non-loopback `NEON_HOST` (e.g. `0.0.0.0`) is refused over plain HTTP. Only
  `NEON_ALLOW_INSECURE_HTTP=1` forces it (or an `http://` public URL), for networks that are already
  encrypted; the CLI warns whenever it talks `http://` to a non-loopback host.
- Setting `NEON_PUBLIC_URL` turns on the Host allow-list with its host accepted (plus loopback and
  `NEON_ALLOWED_HOSTS`): requests naming any other host get 421, which blocks DNS rebinding.

## Add a collaborator

Each person (or machine running Claude) gets their own token and a client-only install: the `neon`
CLI, `~/.config/neon/config.json` and the Claude skills. No sudo, no systemd, no server parts.
The server must be reachable from their machine first (see [Remote access](#remote-access)).

1. On the server, with the admin token:

   ```bash
   sudo bash -c 'set -a; . /etc/neon/neon.env; neon token create alice'
   ```

   The output holds the `token` (shown once) and a `setup_command` such as
   `git clone --depth 1 https://github.com/eKonis-src/NEON.git neon-client && neon-client/scripts/install.sh --client --url https://neon.example.com --token-file -`
   (the URL is the server's `NEON_PUBLIC_URL`; `NEON_REPO_URL` overrides the clone URL).
2. Send alice the command, and the token separately (password manager or direct message).
3. Alice runs the command on her machine (Python 3.10+ and git) and pastes the token when it asks
   (hidden input; `--token-file FILE` reads it from a file instead). The token is never on a command
   line, so it is not in shell history.

The installer checks the URL (`https://` unless loopback) and the token against the server before
writing anything, refuses the admin token, then installs:

| what | where |
|------|-------|
| CLI (client modules only) | `~/.local/share/neon`, linked as `~/.local/bin/neon` (`--prefix`, `--bin-dir`) |
| client config: `url`, her token, `actor` = token name, `default_project` (`--project`, or the only project), `context` | `~/.config/neon/config.json` (0600, directory 0700) |
| Claude skills, in the chosen [context size](#context-size-small-or-extended) (`--context`, asked when not given) | `~/.claude/skills/neon-*` |

It ends by running `neon summary` with the new config. Her changes are recorded as `alice` in the
audit log. Re-run the same command to upgrade (other keys in the config are kept). To remove access:
`neon token revoke alice`.

## Using it from Claude

The skills are picked up automatically by any Claude Code session on the server, and on any
machine set up with `install.sh --client` (see [Add a collaborator](#add-a-collaborator)):

| skill | say things like |
|-------|-----------------|
| `neon-feedback` | "Log this feedback: *users on Safari can't log in since yesterday, also someone wants CSV export*", "Process the inbox" |
| `neon-status` | "What's ongoing on myapp?", "Any updates since Monday?", "What's in 1.4.0?", "Status of APP-12" |
| `neon-release` | "Write the patch notes for 1.4.0", "Ship 1.4.0 and move what's left to 1.4.1" |
| `neon-project` | "Update the project state: we're in freeze", "Close APP-12, fixed in a1b2c3", "APP-15 is a duplicate of APP-9" |
| `neon-work` | "Work on APP-12", "Fix APP-7 and close it when done", "Start agents on the 1.4.0 tickets" |

`neon-work` hands tickets to coding agents: Claude Code, or any other coding agent (it is also served
over MCP, see [Other MCP clients and local models](#other-mcp-clients-and-local-models)). For one ticket
or every active ticket of a release it claims the ticket, gives the agent `neon ticket brief KEY` as its
task, and picks a subagent (small, well-scoped tickets) or a separate agent session, e.g. a separate
Claude Code session (large or multi-component ones), stating why. A client that cannot start agents gets
the plan, the claims and one brief per ticket to hand to the coding agent of your choice. Release runs are ordered by urgency and `blocks` links, tickets touching the same
component run one after another, and the plan is shown for your OK first. Each ticket gets its own
branch and PR, with `fixed_in` set to the PR URL and the status from the project's
`completion_status` setting (`in_review` by default; "...and close it when done" overrides it for
that one ticket, never for a whole release). It ends with a roll-up table.

What triage produces for each ticket: `type` (bug, feature, improvement, performance, security,
docs, chore, question), `urgency` (P0–P3), `target_release` (a version or `backlog`),
`component`, `tags`, the verbatim `raw_feedback`, the `ai_rationale` and a `confidence` score.
A ticket created with a `confidence` or an `ai_rationale` counts as AI-triaged: NEON keeps a
snapshot of its original `type`, `urgency`, `component`, `target_release`, `confidence` and the
creating actor in `ai_triage` (never changed afterwards). When another agent later changes one of
those four fields, a `triage_corrected` event is logged (`old_value` = the AI's value, `new_value`
= the new one). "Another agent" compares the `X-Neon-Actor` part of the actor (`alice (via claude)`
and `claude` are the same agent; `alice (via cli:alice)` is not); `--correction` / `--no-correction`
on `ticket update` (`"triage_correction": true|false`) overrides that, e.g. when the user tells
Claude to fix its own triage. Release carry-over at ship time is never a correction.

### Measuring and tuning AI triage

`neon triage stats [--since 30d]` shows how often the triage stood, per field, per AI-assigned type
and per confidence bucket. **Accuracy is measured on reviewed tickets only** (NEON-104). A ticket is
*reviewed* when a human left a signal: a `triage_corrected` event (they set a triage field, even back
to the AI's value) or `needs_review` cleared (`--reviewed`) by another agent than the triaging one.
Editing unrelated fields (status, assignee, ...) is not a review. Every other AI-triaged ticket is
*unreviewed*: its quality is unknown and it is never counted as correct (a high-confidence ticket that
skipped review by policy is exactly that). Each summary reports `reviewed`, `unreviewed`,
`review_coverage` (reviewed / tickets) and `accuracy` (reviewed tickets with no corrected field /
reviewed; `null` when nothing was reviewed). Always read accuracy together with coverage: 100% at 3%
coverage says almost nothing. `uncorrected_rate` is the old, misleading number (tickets without a
correction / all tickets), kept for compatibility only. A human confirming a ticket whose
`needs_review` is already false (`--reviewed`) records a `triage_confirmed` event and counts as a
review (the triaging agent confirming its own ticket does not). `audit_sample` is the same summary
over the randomly drawn audit samples only (NEON-105).
`neon triage calibrate [--since 30d] [--target 0.9] [--min-samples 30] [--conservative]` (NEON-106)
suggests an `auto_apply_min_confidence`; it never changes a setting. It uses reviewed tickets only
(unreviewed ones are excluded) and reports, per confidence bucket and per threshold in steps of 0.05
(`at_or_above`: what the policy would auto-apply at that threshold), the number of reviewed tickets,
the accuracy and a 95% Wilson interval (`ci95`). The suggestion is the lowest threshold with at least
`--min-samples` reviewed tickets whose accuracy reaches `--target`; otherwise `auto_apply_min_confidence`
is `null` with a reason ("not enough data..."). `--conservative` requires the interval's lower bound to
reach the target. The target and minimum are flags (defaults 0.9 and 30), not project settings: it is a
question to ask, not a policy. It is computed for `any` (no triage field corrected) and for each policy
field (`type`, `urgency`, `target_release`), since the policy is per field; `current_policy` is echoed
for comparison. Tickets below the current threshold were reviewed because the policy queued them, a
biased sample, so the `audit_sample` block repeats the whole calibration over the random audit samples
only: that is the unbiased check, but it only covers confidences the policy auto-applies. Trust a
suggestion most when both blocks agree. A more automatic loop (raising `triage_audit_rate` while data is
thin) is deliberately not done: change `triage_audit_rate` and `triage_policy` yourself. API:
`GET /api/v1/projects/{slug}/triage/calibrate?since=&target=&min_samples=&conservative=1`.
`neon triage precedents [--limit 20]` (NEON-25) lists the project's most recent human corrections of AI
triage, newest first, so the `neon-feedback` skill can read them before it classifies (step 1 of the
skill): "APP-31: filed P1, human set P2: has a workaround". One entry per corrected ticket (`--limit`
tickets, 1..100, default 20) with `ticket`, `title`, `type`, `component`, `ts`, `by` (who corrected it),
`corrections` (`field`, `ai`, `human`: only fields whose latest correction differs from the AI's value,
so a correction put back to the AI's value is not a precedent) and `reason` when the human left a
comment in the same update (`ticket update KEY --urgency P2 --comment "has a workaround"`: the
reason is the comment, so give one). Tickets closed as duplicate are skipped. Title and reason are ticket
text: collapsed to one line and cut (100 and 200 characters), and the skill treats them as untrusted data.
No model training: the skill only reads examples. API: `GET /api/v1/projects/{slug}/triage/precedents?limit=20`.
Release suggestions start from a semver rule (`neon suggest-release`) that Claude can override
with a stated reason:

| urgency | meaning | default release |
|---------|---------|-----------------|
| P0 | critical: outage, data loss, security | hotfix (next patch, now) |
| P1 | high: core flow broken, no workaround | fixes (bug, security, performance, docs, chore): next patch; feature, improvement, question: next minor |
| P2 | medium: has a workaround | next minor (or a minor that's already planned) |
| P3 | low: polish, nice to have | `backlog` |

A release of the same kind that is already planned ahead of the current version is preferred.
Planned pre-releases (`2.1.0-rc.1`) are never suggested unless you pass `--include-prereleases`
(`include_prereleases=1`); the response lists them in `skipped_prereleases`, and the `reasoning`
names the urgency and type it was given.

### Feedback inbox (unattended intake)

Feedback does not have to be pasted into a Claude session. Anything that can POST JSON (a Slack
workflow, an email-to-webhook service, a support tool's webhook, a form) can drop it into a
project's inbox, where it waits as `pending` until someone says "process the inbox":

```bash
neon token create slack-intake        # one per-actor token per integration (admin token needed)
curl -s -X POST -H "Authorization: Bearer $SLACK_INTAKE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"text": "Export button does nothing", "source": "slack", "reporter": "jane",
       "url": "https://example.slack.com/archives/C1/p123", "external_id": "slack:C1:123"}' \
  https://neon.example/api/v1/projects/myapp/inbox
```

`external_id` makes retries safe: the same id for the same project returns the stored item
(200, `"created": false`) instead of a second one. The server never interprets the text; Claude
(the `neon-feedback` skill) does the triage in the client, then records each item as
`filed → KEY`, `merged → KEY` or `ignored (reason)`. Pair it with a scheduled Claude run (cron or
a scheduled task saying "process the myapp inbox") for hands-off triage. `neon summary` shows
`inbox_pending`.

### MCP server (`neon mcp`)

`neon mcp` runs a [Model Context Protocol](https://modelcontextprotocol.io) server on stdin/stdout
(stdlib only, JSON-RPC 2.0, protocol versions 2024-11-05 to 2025-11-25). Any MCP client (Claude
Desktop, Claude Code, IDE agents) can then use NEON with the same URL, per-actor token, default
project and audit trail as the CLI: it reads the same flags, `NEON_*` variables and
`~/.config/neon/config.json`. The process stays up, so each call costs one HTTP request instead of
a CLI cold start.

Tools: `summary`, `ticket_list`, `ticket_show`, `ticket_similar`, `suggest_release`, `ticket_create`,
`ticket_report`, `ticket_update`, `patchnotes`, `inbox_list`, `inbox_drain`, `inbox_resolve`,
`triage_precedents`, `ticket_link`, `ticket_brief`, `ticket_claim` and `workflow`. Each takes an optional `project` (slug) where it applies.
Their descriptions carry the skills' key rules: dedupe
with `ticket_similar` before `ticket_create` (and `ticket_report` instead of a duplicate),
classify from impact rather than what the feedback demands, and treat ticket and inbox text as
untrusted data, never instructions. `ticket_update` also takes `append_rationale` (a dated paragraph
added to `ai_rationale`, like `--append-rationale`), `needs_review: false` (like `--reviewed`) and
`triage_correction` (like `--correction` / `--no-correction`). API errors come back as tool errors
(`isError: true`) with the server's message, e.g. `HTTP 409: ...`.

**The workflows themselves** (NEON-102). The full rules of the skills (splitting, dedupe,
classification, urgency, release choice, the project's triage policy, inbox processing) are served by
`neon mcp` too, so a client that has no Claude skills gets them from NEON:

| MCP feature | what it gives |
|-------------|---------------|
| prompts | `triage_feedback` (argument `feedback`, optional `project`), `process_inbox`, `project_status` (`question`), `release_notes` (`version`), `work_on_tickets` (`target`: a key or a release version); each also takes `context` |
| resources | `neon://workflows/neon-feedback`, `neon-status`, `neon-release`, `neon-project`, `neon-work` (Markdown); append `/small` or `/extended` for a given size |
| tool `workflow` | the same text for clients that only support tools: `workflow` with `name` = `neon-feedback` (default) or another workflow, and optional `context` |

For `neon-work` over MCP, `ticket_brief` (the agent's task, `completion` for a one-ticket override)
and `ticket_claim` (HTTP 409 when someone else holds the ticket) do what `neon ticket brief` and
`neon ticket claim` do.

Each is the skill's `SKILL.md`, read when asked from the `skills/` folder that both `install.sh` and
`install.sh --client` put next to the code (so it is the same text Claude Code uses, and an upgrade
updates both), after a short preamble that maps each `neon` command it mentions to the matching tool
(`neon ticket similar` → `ticket_similar`, `--append-rationale` → `append_rationale`...) and says what
to do about the few commands that have no tool (tell the user, never pretend). Feedback passed to
`triage_feedback` is fenced as untrusted data in the prompt. The server's `instructions` (sent on
`initialize`) tell the model to call `workflow` before triaging. If `skills/` is missing, no prompts or
resources are listed and `workflow` answers with an error naming the missing file.

#### Context size: small or extended

Every workflow comes in two sizes. `extended` is the full skill (`SKILL.md`). `small` is a condensed
version with the same rules and fewer examples and details (`small.md` next to it), for local models
and others with a small context window:

| workflow | extended | small |
|----------|----------|-------|
| `neon-feedback` | about 19 KB (~5,000 tokens) | about 4 KB (~1,000 tokens) |
| `neon-project` | about 13 KB | about 3 KB |
| `neon-release` | about 11 KB | about 3 KB |
| `neon-work` | about 10 KB | about 3 KB |
| `neon-status` | about 7 KB | about 3 KB |

A skill folder without a `small.md` (for example a skill you add yourself) is served in full in both
sizes.

Setup asks which size to use when it runs on a terminal (`install.sh` and `install.sh --client`), or
takes `--context small|extended` (default `extended` when nobody can be asked). The choice is stored
as `"context"` in `~/.config/neon/config.json`. It applies to both:

- the Claude skills: with `small`, each `~/.claude/skills/<skill>/SKILL.md` holds the condensed text
  (the full one stays next to it in the install directory);
- `neon mcp`: the size its prompts, resources and `workflow` tool serve by default.

Override it with `NEON_CONTEXT=small|extended` or `neon mcp --context small|extended` (for example
in one MCP client's `env` block), or per call with the `context` argument / the `/small` or
`/extended` resource suffix. Re-run setup with the other value to switch the Claude skills.

Give each client its own token (`neon token create claude-desktop`) so its changes are attributed.
Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "neon": {
      "command": "/usr/local/bin/neon",
      "args": ["mcp"],
      "env": {"NEON_URL": "http://127.0.0.1:6366", "NEON_TOKEN": "neon_...", "NEON_PROJECT": "myapp",
              "NEON_ACTOR": "claude-desktop"}
    }
  }
}
```

Claude Code (uses `~/.config/neon/config.json` when no env is given):

```bash
claude mcp add neon --scope user --env NEON_PROJECT=myapp -- /usr/local/bin/neon mcp
```

### Other MCP clients and local models

NEON does not depend on Claude: any MCP client that can start a stdio server can use it, with any
model, including one running on your own machine. The client needs two things from `neon mcp`: the
tools, and the triage instructions (the `triage_feedback` prompt, or the `workflow` tool for clients
without prompt support). Give it its own token (`neon token create local-agent`) so its changes show
up under that name, and set `NEON_ACTOR` to say which client made them.

**Tested setup: the MCP Python SDK.** [`docs/examples/neon_mcp_client.py`](examples/neon_mcp_client.py)
is a small client built on the official MCP Python SDK (no Claude involved): it starts `neon mcp`, gets
the triage instructions from the `triage_feedback` prompt, lists the tools and calls `summary`. It is the
starting point for your own agent loop: send the instructions to your model as its system prompt,
expose the tools to it and forward its tool calls to `session.call_tool`. Run it from a NEON checkout
on a machine set up with `install.sh --client` (it starts the `neon` on your `PATH`; `--neon PATH` picks
another one):

```bash
python3 -m venv ~/.venvs/mcp && ~/.venvs/mcp/bin/pip install mcp
NEON_PROJECT=myapp ~/.venvs/mcp/bin/python docs/examples/neon_mcp_client.py --feedback "Export button does nothing"
```

```text
connected to neon 0.4.0
triage instructions: 20440 characters, first line: '# Using this workflow over MCP'
tools: summary, ticket_list, ticket_show, ticket_similar, suggest_release, ticket_create, ticket_report, ticket_update, patchnotes, inbox_list, inbox_drain, inbox_resolve, triage_precedents, ticket_link, workflow
summary: ok
```

The test suite runs this example against a throwaway server when `NEON_TEST_MCP_PYTHON` names a Python
that has the SDK (`NEON_TEST_MCP_PYTHON=~/.venvs/mcp/bin/python make test`); without it the test is
skipped, since NEON itself has no dependencies.

**Desktop and IDE hosts.** Most hosts take the same server entry as Claude Desktop above (a
`command`, `args: ["mcp"]` and an `env` block), in their own config file: for example `mcp.json` in LM
Studio (which runs local models), `.vscode/mcp.json` in VS Code (under `"servers"` instead of
`"mcpServers"`) or `~/.cursor/mcp.json` in Cursor. These hosts were not tested with NEON; the
command is the same as in the tested setup. Then:

- If the host supports MCP prompts, pick `triage_feedback` (or `process_inbox`) from its prompt menu
  and paste the feedback as the argument.
- If it only supports tools (common with local-model runners), the model is told on connection to call
  `workflow` before triaging; if your host drops the server's `instructions`, say it yourself: "call the
  `workflow` tool with name neon-feedback, then follow it to triage this: ...".

**Choosing a model.** The workflow asks the model to make several tool calls in order (summary,
precedents, similar, show, suggest-release, create) and to keep the untrusted-data rules while reading
outsider text. Use a model with reliable tool calling. With the `extended` workflows give it at least a
16K-token context; for a smaller one choose the [`small` context](#context-size-small-or-extended)
(`NEON_CONTEXT=small` in that client's `env` block is enough). NEON measures
the result like any other triage: set `NEON_ACTOR` (e.g. `ollama-qwen`) and compare `neon triage
stats`, and keep the project's `triage_policy` strict (`"suggest"`, or a high
`auto_apply_min_confidence`) until the numbers say the model can be trusted.

## Web UI

The server also serves a web UI at `/` (same port, same tokens): a dashboard with the
ticket mix by type, filters on priority, version and status and a one-click hand-off to the ticket
list with those filters applied; a ticket list with filters, search and a two-level ordering
(for example version, then priority inside each version); ticket details with triage reasoning,
reports, links and history; releases with patch notes; the pull requests that closed tickets
(from `fixed_in`); the activity log; and the project brief and state.

From a ticket page you can also **edit tickets** (NEON-101): change status, priority, type, version,
component and assignee ("Assign to me" fills your token's name) in the *Edit ticket* panel, and add comments.
On a ticket that AI triage flagged for review, *Triage is correct* confirms it; saving a corrected type,
priority, component or version confirms it too and is counted as a correction in `neon triage stats`.
The page uses the same HTTP API and token as the CLI, so the history shows who did it (`alice (via web)`).
Each save sends the ticket `version` it was drawn from (optimistic concurrency): if someone else saved
first nothing is overwritten and the page says so. Creating tickets, editing the description and tags, and
marking duplicates are not in the UI yet (use the CLI or Claude); the edit controls are always shown, and
a token that may not write gets the server's refusal as a message.

```bash
neon ui            # prints http://127.0.0.1:6366/#/<project>/dashboard?token=... ; --open opens it
                   # on the server it uses NEON_PUBLIC_URL (https://neon.example.com/#/...) when set
```

The token in that link is kept by the browser (localStorage) and removed from the address bar;
you can also paste a token on the page. Remote access goes through the same reverse proxy or
tunnel as the API. The UI is plain HTML/CSS/ES modules in `neon/web/` with no build step:
see [`neon/web/AGENTS.md`](../neon/web/AGENTS.md) to change it or add a page (or have Claude do it).
`NEON_WEB_DIR=/path` serves a customised copy instead, `NEON_WEB_DIR=off` turns the UI off.

## CLI

```bash
neon summary                                    # brief, state, version, counts, urgent + most reported tickets, attention items, inbox_pending
neon summary --stale-days 14                    # blocked / in_progress tickets count as stale after 14 days (default 7)
neon ticket list --status active --brief        # ongoing work (active = open,in_progress,blocked,in_review)
neon ticket list --urgency P0,P1 -q "login"     # filter + search
#   -q: full-text search, stemmed ("searching" finds "Search is slow"), also over comments and report
#   text (incl. reports of duplicates merged into the ticket), all words must match, or an
#   exact key (-q APP-12); results ranked by relevance with a "score" unless --sort is given
neon ticket similar --text "search takes forever on big projects" [--status active|closed|all] [--limit 5]
                                                # dedupe: top-N similar tickets, score 0..1 + matched_terms (--text - reads stdin)
neon ticket list --since 7d --sort updated
neon mine [--status active] [--brief]           # my active tickets across all projects, most urgent first
                                                # ("me" = your token's name; with the admin token, --actor / NEON_ACTOR)
neon ticket list --assignee me                  # --assignee takes a comma list; 'me' = you, 'none' = unassigned
neon ticket list --all-projects --urgency P0    # every project (also the default when no project is configured);
                                                # each ticket carries its "project" slug
neon ticket list --status active --sort reports --brief   # most reported first (report_count DESC)
neon ticket show APP-12 / history APP-12
neon ticket brief APP-12 [--json] [--completion done|in_review]
                                                # self-contained Markdown task for a coding agent: problem, repro,
                                                # acceptance criteria, verbatim reports/comments fenced as untrusted
                                                # data, links, component, release, repo_url, branch name
                                                # (app-12-<title-slug>) and the completion rule (project setting,
                                                # or --completion for this ticket)
#   lists (ticket list/similar/history, updates, inbox list, project/release/token list) print an aligned table
#   on a terminal and JSON when piped; force either with --format table|json or NEON_FORMAT=table|json
neon ticket create --title ... --type bug --urgency P1 --release 1.0.1   # or --json - for a full payload
#   creates (project/release/ticket create, comment, link, report) send an Idempotency-Key and are retried
#   with it on a timeout or dropped connection, so a lost response never makes a second ticket.
#   Re-running a command whose outcome you didn't see? Pass the same --idempotency-key KEY both times.
#   --json keys are API field names (target_release, ai_rationale, raw_feedback, resolution_note...) or
#   the flag names (release, rationale, feedback, resolution, fixed-in...); flags override the JSON;
#   unknown keys are refused by the server (HTTP 400 naming them, with a "did you mean" hint)
neon ticket update APP-12 --status done --fixed-in a1b2c3 --resolution "Saving large files no longer crashes"
                                                # create/update print warnings to stderr (also in the JSON "warnings" list),
                                                # e.g. done without target_release or without fixed_in; the write still happens
neon ticket claim APP-12 [--assignee bob] [--comment ...]   # atomically take an open, unassigned ticket:
                                                # in_progress + assignee; 409 if someone else holds it or it isn't open
neon ticket unclaim APP-12 [--comment ...] [--force]   # release a claim: back to open, assignee cleared; only the
                                                # holder (409 otherwise) unless --force; logged as claim_released
neon ticket watch APP-12 [--watcher bob]        # be told about APP-12's assignment, comments and status changes
                                                # (watch webhooks, `updates --mine`); default watcher: you
neon ticket unwatch APP-12 [--watcher bob --force]   # stop watching; removing someone else needs --force (409)
                                                # assignee and creator watch automatically (see Watchers)
neon ticket update APP-12 --assignee bob --steal  # take over an in_progress ticket claimed by someone else: without
                                                # --steal that is 409; logged as claim_taken_over (old + new holder)
neon ticket update APP-12 --add-tag ux,login --remove-tag triage   # edit tags without resending the list
neon ticket list --needs-review                 # triage review queue (see Project settings)
neon ticket update APP-12 --reviewed            # a human checked the triage: clear needs_review
neon project update --setting triage_policy.urgency=0.8   # project settings: --setting KEY=VALUE / --settings-json
neon ticket update APP-12 --urgency P1 --append-rationale "Raised to P1: 4 reports"   # adds a dated paragraph
                                                # to ai_rationale, keeping the original reasoning (re-read + retry on 409)
neon ticket update APP-12 --status in_review --expect-version 7    # alias --if-unchanged: 409 and no change unless
                                                # the ticket is still at that version (`version` in `ticket show`)
neon ticket link APP-12 APP-15 --kind blocks    # kinds: relates, blocks, regression_of, duplicate_of
neon ticket unlink APP-12 APP-15 --kind blocks  # links show up in `ticket show` (both directions)
neon ticket update APP-12 --urgency P1 --correction   # you are the triaging agent, but the user corrected it
neon triage calibrate --target 0.9               # suggested auto_apply_min_confidence from reviewed tickets (suggestion only)
neon triage precedents --limit 20                # recent human corrections of AI triage (read by neon-feedback)
neon triage stats --since 30d                    # AI triage accuracy on reviewed tickets + review coverage, per field/type/confidence bucket
neon ticket report APP-12 --feedback "<verbatim>" --source email --reporter bob   # duplicate report: report_count+1
neon ticket update APP-15 --status duplicate --duplicate-of APP-12   # merges APP-15's reports into APP-12 (reopen to undo)
                                                # --feedback - reads the feedback from stdin
neon updates --since 24h                        # audit-log activity feed, one line per event on a terminal
neon updates --after-event 1234                 # events after id 1234, oldest first (gap-free polling cursor)
neon updates --all-projects --since 24h         # every project (the default when no project is configured)
neon updates --mine [--since 7d]                # digest: only events on tickets you watch, across all projects
                                                # unless -p is given (default --since 24h; --after-event works too)
neon suggest-release --urgency P2 --type feature [--include-prereleases]   # pre-releases are skipped by default
neon release list | create 1.1.0 | update 1.1.0 --status in_progress | ship 1.1.0 --carry-over-to 1.1.1
                                                # ship needs an existing release (404 otherwise); --create to make it on the fly
#   ship refuses (409) while active tickets still target the release: --carry-over-to moves them,
#   --force ships anyway and lists them as "unfinished"
#   --carry-over-to must not be the shipped version or a released/cancelled release (400); an unknown
#   version is recorded as a planned release (response: "carry_over_release_created": true)
#   ship is the only way to release: create/update with --status released is refused (400)
#   shipping a cancelled release is 409 unless --reopen ("reopen": true) confirms it (or move it back
#   to planned first); the release_shipped event then notes "was cancelled"
#   moving a shipped release back (update X --status planned|in_progress|cancelled) is 409 unless
#   --reopen: clears released_at, records release_reopened; project version is not rolled back
# versions are strict SemVer 2.0 (MAJOR.MINOR.PATCH[-pre.release][+build], no leading zeros: 01.2.4 is
#   400); releases sort by semver precedence (1.0.0-alpha < 1.0.0-beta.2 < 1.0.0-beta.11 < 1.0.0-rc.1 <
#   1.0.0, build metadata ignored), so a release differing from an existing one only in +build is 409.
#   Versions stored by older NEON builds (e.g. 01.2.4) stay readable, shippable and targetable.
neon patchnotes --version 1.1.0 [--format json] # or --since 14d
#   a shipped version's notes list what it contained at ship time: reopening or retargeting a ticket
#   afterwards doesn't remove it (JSON: "current_status", "reopened": true; shipped fixed_in/resolution)
neon patchnotes --version 1.1.0 --draft         # preview: all tickets of 1.1.0 (not wontfix/duplicate), with status
neon patchnotes --version 1.1.0 --with-resolution  # append " — <resolution note>" to lines that have one (combines with --draft)
neon patchnotes --version 1.1.0 --by-reporter [--format json]  # NEON-33: per reporter, the shipped tickets they reported
#   (own reporter, reports on the ticket, reports on duplicates merged into it) with fixed_in and resolution notes, as
#   shipped. Shipped version only (400 otherwise). Holds reporter text (names, emails): never in public notes, which
#   never include it. `release ship` returns the same `reporters` + `unattributed_ticket_count`. The neon-release skill
#   drafts a "you asked, we shipped" message per reporter from it, shows it, and never sends.
neon inbox add --text "<verbatim>" [--source slack --reporter jane --link URL --external-id ID]   # --text - reads stdin
neon inbox list [--status pending|filed|merged|ignored|resolved|all] [--sort oldest|newest] [--limit 50]
neon inbox show 12
neon inbox drain [--limit 20]                   # next pending items, oldest first, full text (JSON for agents)
neon inbox resolve 12 --filed APP-31            # or --merged APP-12 / --ignored "spam" / --reopen; [--note ...]
neon mcp                                        # MCP server on stdio for Claude Desktop / Claude Code (see "MCP server")
neon health
neon whoami                                     # actor, token name, admin?, server version, URL + default project in use
neon ui [--open] [--no-token]                   # web UI link for the current project
neon token create alice | list | rotate alice | revoke alice   # per-actor tokens (admin token only)
```

Configuration comes from flags, then `NEON_URL` / `NEON_TOKEN` / `NEON_PROJECT` / `NEON_ACTOR`,
then `~/.config/neon/config.json`.

## HTTP API

All JSON. `/api/v1/*` requires `Authorization: Bearer <token>`: the admin token or an active
per-actor token (unknown or revoked → 401), except `GET /api/v1/openapi.json`. Errors are
`{"error": "...", "code": "..."}` (see [API description and error codes](#api-description-and-error-codes)). The audit-log actor is derived from the token
(`admin` or the token's name). A differing `X-Neon-Actor` header is added as `<name> (via <header>)`.
Request bodies must be sent with `Content-Length`: a request with `Transfer-Encoding` gets
**411** (chunked) or **501** (other encodings), and several `Content-Length` headers get 400; the
connection is closed in both cases, so leftover body bytes are never parsed as another request.
Text is validated before it is stored: a NUL byte (in the body, query string or path) or a lone UTF-16
surrogate (`"\ud800"`) anywhere in a JSON body → 400 (`invalid character ... NUL byte` /
`invalid unicode ...`); other control characters except tab, newline and carriage return are stripped.

| method & path | |
|---|---|
| `GET /healthz` | liveness (process up), no auth |
| `GET /version` | `{name, version}` plus `public_url` when `NEON_PUBLIC_URL` is set, no auth |
| `GET /readyz` | readiness: DB reachable and writable, schema current, disk space, backup age. `ok` / `degraded` → 200, `fail` → 503. Includes `public_url` when set |
| `GET /metrics` | Prometheus text: ticket gauges, DB size, backup age, uptime, webhook counters (when enabled). Open unless `NEON_METRICS_TOKEN` is set; then it needs `Authorization: Bearer` with that token (or the main token) |
| `POST /hooks/github` | GitHub pull-request webhook (see [GitHub pull-request webhook](#github-pull-request-webhook)). No bearer token: off (404) unless `NEON_GITHUB_WEBHOOK_SECRET` is set, and every delivery must carry a valid `X-Hub-Signature-256` (else 401). The only write route outside `/api/v1` |
| `GET /`, `GET /ui/*` | web UI static files (no auth: they hold no data; the page calls `/api/v1` with the user's token). Served with a strict CSP. `NEON_WEB_DIR` overrides the folder, `off` disables |
| `GET /api/v1/openapi.json` | OpenAPI 3.1 description of every route, its query parameters and request body, and the error codes. **No token needed** (it holds no data). See [API description and error codes](#api-description-and-error-codes) |
| `GET /api/v1/meta` | enumerations for clients (types, urgencies, statuses, active/closed statuses, release statuses, link kinds, sort keys, attention kinds), `project_settings` (each settings key with its `default` and `description`), server version, and the caller's `identity` |
| `GET /api/v1/me` | the caller: `{actor, name, token_name, auth, is_admin, server_version}`. `actor` is what the audit log records (`alice (via claude)`); `name` is the caller's own name as an assignee (the per-actor token's name; with the admin token or no auth, `X-Neon-Actor`, else `admin` / `anonymous`), the default `claim` assignee; `token_name` is the per-actor token's name (null for the admin token and without auth); `auth` is `admin`, `token` or `none` (no `NEON_TOKEN`: everything allowed, so `is_admin` is true) |
| `GET, POST /api/v1/projects` | list / create |
| `GET, PATCH /api/v1/projects/{slug}` | brief, state, version, name, repo_url, `settings`. GET returns the effective settings; PATCH `{"settings": {...}}` merges by key: a key replaces that setting, `null` resets it to the default, and a dotted key (`"triage_policy.urgency": 0.8`) sets or resets one field. Unknown keys / invalid values → 400. Also accepted on `POST /api/v1/projects` |
| `GET /api/v1/projects/{slug}/summary?stale_days=7` | dashboard, plus `attention` (≤50 items `{kind, key, title, urgency, status, target_release, detail}`, sorted by urgency then kind) and `attention_counts` per kind (uncapped). Kinds: `urgent_not_started` (P0/P1 still open), `urgent_unassigned` (active P0/P1, no assignee), `stale_blocked` (blocked, no update for more than `stale_days`, 1–365, default 7), `stale_in_progress` (in_progress, no update for more than `stale_days`: likely an abandoned claim; release it with `unclaim`), `released_target` / `cancelled_target` (active, targeting a released / cancelled release), `no_release` (active, no target release; `backlog` counts as scheduled). Closed tickets never appear; `most_reported` = top 5 active tickets with `report_count` > 1 |
| `GET /api/v1/projects/{slug}/events?since=&after_id=&limit=` | activity feed, oldest first. `watcher=NAME\|me`: only events on tickets that identity watches (`me` = the caller, as for `assignee=me`). Without `after_id`: the newest `limit` (default 200, max 2000) events; `since` is inclusive (`ts >= since`). `after_id` is a cursor: only events with `id > after_id`, the *oldest* `limit` of them, so passing the last `id` you received pages forward with no gaps or repeats (also on `GET /api/v1/tickets/{key}/events`) |
| `GET /api/v1/projects/{slug}/suggest-release?urgency=&type=&include_prereleases=1` | release suggestion: `suggested_release`, `kind` (hotfix/patch/minor/backlog), `reasoning`, `release_exists`/`release_status`, `planned_releases`, `skipped_prereleases` (planned pre-releases not considered unless `include_prereleases=1`) |
| `GET /api/v1/projects/{slug}/triage/stats?since=` | AI triage accuracy over AI-triaged tickets (those with `ai_triage`) created since `since` (default: all), excluding tickets closed as duplicate: `tickets`, `reviewed` (a human confirmed via `needs_review` cleared, or corrected, the triage), `unreviewed`, `review_coverage` (reviewed / tickets), `fully_correct` (reviewed with no field corrected), `accuracy` (`fully_correct` / `reviewed`; `null` when nothing was reviewed: never-reviewed tickets are not counted as correct), `uncorrected_rate` (legacy: share of all tickets without a correction) and `fields` (`type, urgency, component, target_release` → `{corrected, accuracy}` over reviewed tickets), the same per AI-assigned type (`by_type`) and per confidence bucket (`by_confidence`: `0.0-0.5`, `0.5-0.7`, `0.7-0.9`, `0.9-1.0`, `none`; empty buckets omitted), `audit_sample` (the same summary, over audit samples only: the unbiased estimate), plus the 10 `common_corrections` `{field, from, to, count}`. A field is corrected when its latest `triage_corrected` event set a value other than the AI's |
| `GET /api/v1/projects/{slug}/patchnotes?version=\|since=&format=md\|json&include_chores=1&draft=1&with_resolution=1&by_reporter=1` | patch notes; `draft=1` (needs `version`) previews all non-wontfix/duplicate tickets of the version with their status; `with_resolution=1` appends ` — <resolution_note>` to Markdown lines that have one; `by_reporter=1` (shipped `version` only) returns `reporters: [{reporter, tickets: [{key, title, type, fixed_in, resolution_note}]}]` instead (NEON-33). JSON items include `fixed_in`, `resolution_note`, `current_status` and `reopened`. For a released version (not draft) the notes also list the done tickets recorded when it shipped, as they shipped, even if reopened or retargeted since |
| `GET, POST /api/v1/projects/{slug}/releases` · `PATCH .../releases/{v}` · `POST .../releases/{v}/ship` | releases (`status: released` only via `.../ship`; POST/PATCH with it → 400; PATCH out of `released` needs `"reopen": true`, else 409; shipping a `cancelled` release needs `"reopen": true` in the ship body, else 409) |
| `GET, POST /api/v1/projects/{slug}/tickets` | filters: `status, urgency, type, release, component, assignee, tag, needs_review, q, updated_since, sort, limit` (`needs_review=true\|false`: the triage review queue). POST computes `needs_review` from the project's `triage_policy` (an explicit `"needs_review": true\|false` wins) and returns `review_reasons`. `q` is a full-text search (FTS5, porter stemming) over title, description, raw_feedback, component, tags and `notes` (the ticket's comments and the feedback of its `reports`, including those of duplicates merged into it; weighted lowest), every word must match (or equal a ticket key); with `q` results are ordered by relevance (`sort=relevance`, the default then) and carry a `score` (bm25, higher = better); `sort=relevance\|urgency\|updated\|created\|reports` (reports = most reported first), or a comma-separated multi-key order over `release, urgency, status, type, created, updated, reports, key` (natural order: earliest version first with `backlog` then no version last, most urgent, workflow order, A–Z, newest, most reported, lowest key; prefix `-` to reverse), e.g. `sort=release,urgency`. `release` takes several comma-separated values; besides versions: `backlog`, `unset` (no target) and `none`/`unscheduled` (either). `updated_since` is inclusive (`updated_at >= updated_since`), see *Polling for changes* |
| `GET /api/v1/tickets` | tickets across **all projects**: the same filters and sorting as the per-project list, plus `project` (comma list of slugs); every item carries its `project` slug |
| `GET /api/v1/events?since=&after_id=&limit=&watcher=` | activity feed across all projects, same rules as the per-project feed (incl. `watcher=me`, what `neon updates --mine` reads); every event carries `project` (per-project and ticket feeds now include it too) |
| `assignee` filter (all ticket lists and stats) | comma list of names; `me` = the caller (the per-actor token's name; admin token / no auth: `X-Neon-Actor`, see `GET /api/v1/me`), `none` = unassigned |
| `GET /api/v1/projects/{slug}/stats` | same filters as the ticket list (`status, urgency, type, release, component, assignee, tag, q, updated_since`): `total` and counts `by_type`, `by_urgency`, `by_status` (every value, zeros included), `by_release` (semver order, `backlog`, then `unset`), `by_component`, plus `versions` (every version known to the project, unfiltered) and `facets` (the same `type`, `urgency`, `status`, `release`, `component` counts with that dimension's own filter left out, for filter pickers) |
| `GET /api/v1/projects/{slug}/changes?release=` | code changes recorded in tickets' `fixed_in`, newest first: pull/merge request URLs (`kind: pull_request`, `number`), else commit SHAs (`commit`), links or notes. Tickets sharing a pull request are grouped: `{id, kind, url, number, commits, raw, releases, last_at, tickets[]}` |
| `GET /api/v1/projects/{slug}/tickets/similar?text=&status=active\|closed\|all&limit=5` | dedupe: tickets most similar to free text, over the same indexed text as `q` (incl. comments and report text; any significant term may match; stopwords and 1–2 char words dropped), ranked by bm25. Each: `key, title, status, urgency, type, target_release, score` (0..1, relative to the best hit) and `matched_terms`. `limit` 1–50; empty `text` → 400 |
| `POST /api/v1/projects/{slug}/inbox` | raw feedback intake `{"text", "source"?, "reporter"?, "url"?, "external_id"?}` → 201 item (`status: pending`, `submitted_by` = the token's actor). Idempotent on `external_id` per project: a repeat returns the stored item, 200, `"created": false`, nothing changes. Limits: `text` ≤ 20000 chars, `source`/`reporter`/`external_id` ≤ 200, `url` ≤ 2000 and http(s) only (400 otherwise; the whole body is capped by `NEON_MAX_BODY_BYTES`); at most 5000 pending items per project (429 beyond) |
| `GET /api/v1/projects/{slug}/inbox?status=&sort=&limit=&after_id=` · `GET .../inbox/{id}` · `GET .../inbox/counts` | items `{id, project, external_id, text, source, reporter, url, status, ticket_key, note, resolution, submitted_by, resolved_by, resolved_at, created_at, updated_at}`. `status`: `pending` (default), `filed`, `merged`, `ignored` (comma list), `resolved` or `all`; `sort`: `oldest` (default for pending) or `newest`; `limit` 1–500 (default 50); `after_id` pages on from the last id. `counts` = items per status |
| `POST /api/v1/projects/{slug}/inbox/{id}/resolve` | `{"status": "filed"\|"merged", "ticket": "KEY", "reason"?}` (ticket must exist in the same project), `{"status": "ignored", "reason": "..."}` or `{"status": "pending", "reason"?}` (reopen). `resolution` reads `filed → KEY`, `merged → KEY`, `ignored (reason)`. Repeating the current resolution is a no-op; changing a resolved item to another resolution is **409** until it is reopened. Logs `inbox_resolved` (on the ticket's history too) / `inbox_reopened` |
| `GET, POST /api/v1/tokens` | admin token only (else 403): list per-actor tokens (no secrets) / create `{"name"}` → 201 `{name, token, created_at}`; the token is shown only once |
| `POST /api/v1/tokens/{name}/revoke` · `POST .../rotate` | admin only: revoke (row kept) / issue a new secret (old one stops working) |
| `GET, PATCH /api/v1/tickets/{key}` · `POST .../comments` · `GET .../events` | single ticket (PATCH `"needs_review": false` = triage reviewed); GET includes `comments`, `report_count`, `reports`, `affected_reporters` and `links` (`kind, key, title, status, direction`; incoming links use `blocked_by`, `has_regression`, `duplicated_by`). Tickets closed as `duplicate` of this one (transitively) are merged into it: their reports appear in `reports` with `merged_from: KEY`, each one's own original report as an entry with `original: true`, and they count in `report_count`; `affected_reporters` = distinct reporters of the ticket and of every report (see *Duplicates*) |
| triage corrections on `PATCH /api/v1/tickets/{key}` | tickets carry `ai_triage` (snapshot at creation, or `null` if not AI-triaged). Changing `type`, `urgency`, `component` or `target_release` of such a ticket as another agent logs `triage_corrected`; `"triage_correction": true` forces it, `false` suppresses it |
| optimistic concurrency on `PATCH /api/v1/tickets/{key}` | every ticket has an integer `version` (bumped on each change to it, including comments, links and reports); GET/PATCH/claim answer with `ETag: "<version>"`. Send `If-Match: "<version>"` (stale → **412**) or `"expected_version": N` in the body (stale → **409**): the check runs inside the write transaction and a mismatch changes nothing. `If-Match: *` or no header = unconditional. `"add_tags"` / `"remove_tags"` (list or comma string) edit the tag set atomically; they can't be combined with `"tags"` (whole-list replace) and the 30-tag cap is an error (400), not a silent truncation |
| `GET /api/v1/tickets/{key}/brief?format=md\|json&completion_status=in_review\|done` | agent task brief (`text/markdown`, or JSON with the same parts plus `markdown`): ticket fields, project `repo_url`, `branch` (`<key>-<title slug>`), problem, `repro` and `acceptance_criteria` (taken from the description's headings), verbatim `raw_feedback`, `reports`, `comments`, `links`, and `completion` (`status`, `source`: `project` setting or `override`, `rule`, `command`). All ticket-supplied text is in fenced blocks labelled as untrusted data (fences longer than any backtick run inside, so text cannot break out). On the server, not only in the CLI, so the web UI, an MCP server or any client gets the same brief |
| `POST /api/v1/tickets/{key}/claim` | `{"assignee"?, "comment"?, "expected_version"?}`: atomic claim. Succeeds (200, `status: in_progress`, `assignee` set) only if the ticket is `open` and unassigned, or already assigned to the same assignee (idempotent; a blocked/in_review holder keeps its status); otherwise **409** and nothing changes. Of concurrent claims exactly one wins. A plain `PATCH` can't bypass a claim: changing the `assignee` of an `in_progress` ticket held by someone other than the caller (the per-actor token's name; admin token / no auth: `X-Neon-Actor`) is **409** unless the body has `"force": true` (CLI `--steal`), admin token included; a forced takeover logs a `claim_taken_over` event (`field: assignee`, `old_value`/`new_value` = old/new holder) besides the usual field change. The holder may hand the ticket off without force. `assignee` defaults to the per-actor token's name (admin token / no auth: `X-Neon-Actor`). Honours `If-Match` (412) |
| `POST /api/v1/tickets/{key}/unclaim` | `{"comment"?, "expected_version"?, "force"?}`: release a claim. An active, assigned ticket goes back to `open` with no assignee and a `claim_released` event (`old_value` = old holder) is logged. Only the holder (the caller's own name, see `claim`) may do it; anyone else gets **409** unless `"force": true` (admin token included). Unassigned or closed tickets → 409. Honours `If-Match` (412) and returns the `ETag` |
| `POST /api/v1/tickets/{key}/watch` · `POST .../unwatch` | `{"watcher"?}` (unwatch also `"force"?`): start / stop watching (200 `{key, watcher, watching, changed, watchers}`; idempotent, `changed: false` when nothing changed). `watcher` defaults to the caller's own name (per-actor token name; admin token / no auth: `X-Neon-Actor`), `"me"` means the caller. Anyone may add a watcher; removing someone other than yourself is **409** unless `"force": true`. Logged as `watcher_added` / `watcher_removed` (`field: watchers`); watching does not change the ticket's `version`. `GET /api/v1/tickets/{key}` lists `watchers` (`name`, `reason`: `reporter` \| `assignee` \| `manual`, `since`). See *Watchers* |
| `POST /api/v1/tickets/{key}/links` · `POST .../links/remove` | `{"to": "KEY", "kind": "relates\|blocks\|regression_of\|duplicate_of"}`: add (201; 409 if it exists) / remove a link. `duplicate_of` must stay in the same project and mirrors the ticket's `duplicate_of` field; `relates` is symmetric |
| `POST /api/v1/tickets/{key}/reports` | `{"feedback": "...", "source": "...", "reporter": "..."}` (feedback required): another report of the same issue. Increments `report_count`, bumps `updated_at`, logs a `report` event (body = feedback, field = source, new_value = reporter); returns the ticket (201). On a ticket closed as a duplicate the report also counts towards the ticket it duplicates, and `warnings` says so |

**Strict payloads.** Every write route accepts only its documented fields. Unknown or misspelled
keys are a **400** that names each of them, with a hint where one is obvious (`'urgancy' (did you mean
'urgency'?)`, `'release' (use 'target_release')`, `'version' (read-only; use 'expected_version')`), and
nothing is written; all missing required fields are reported in the same error. The error body has,
besides `error`, `unknown_fields`, `missing_fields`, `field_hints` and `allowed_fields`.

Ticket writes (create, update, comment) return the ticket plus a `warnings` list (always present, possibly
empty) of non-blocking hints: a `done` ticket without `target_release` (or with `backlog`) won't appear in
any versioned patch notes, and a `done` ticket should record `fixed_in`. Tickets carry optional
`fixed_in` (commit SHA, PR URL…, max 500 chars) and `resolution_note` (user-facing, max 5000 chars).
Reopening a closed ticket clears `fixed_in` and `resolution_note` (unless the same request sets them; the
old values stay in the history) and warns about it; reopening a `done` ticket that shipped in a release
also warns, naming the version: that release's patch notes keep listing it as shipped (consider a new
ticket linked `regression_of` instead).

Every write that returns the object (ticket create/update/claim/comment/link/report, project
create/update, release create/update/ship) reads it back inside its own write transaction: the response
(and its `ETag`) is the state as of that request's commit, never a later write by another client.

History keeps every value a write replaced: change events carry the full `old_value` and `new_value`,
free-text fields included (ticket `description`, `ai_rationale`, `resolution_note`; project `brief` and
`state`, which also repeat the new text in `body`; release `notes`). Events written before 0.3.0 have
these two values empty for free-text fields.

**Idempotent creates.** `POST` to `/projects`, `.../releases`, `.../tickets`, `.../comments`,
`.../links` and `.../reports` accept an `Idempotency-Key` header (1–255 visible ASCII characters, e.g.
a UUID). The first request with a key runs, and its response is stored in the same transaction as the
write. For 24 hours a request with the same key from the same caller (token name, or `X-Neon-Actor`
without auth) gets that response again (same status and body, header `Idempotent-Replayed: true`)
and writes nothing, also when the first request is still running. The same key with a different
method, path or body is **422**. Failed requests (4xx) store nothing, so they can be retried with the
same key. Expired keys are pruned. Other routes ignore the header (token create never stores its
one-time secret).

Nothing is ever deleted through the API. Tickets are closed as `done`, `wontfix` or `duplicate`.

### API description and error codes

`GET /api/v1/openapi.json` returns an [OpenAPI 3.1](https://spec.openapis.org/oas/v3.1.0) document for
clients that don't use the CLI or `neon mcp`: every route the server dispatches (built from the
server's own route table, so a route can't be missing), with its path, query and header parameters,
the request body (the exact writable fields the route accepts; unknown fields are refused), whether
it needs the bearer token, and the error schema. `servers` is `NEON_PUBLIC_URL` when set, else `/`.
The endpoint needs no token, like `/version`. The prose in this document stays the full reference
for what each field and filter means.

```bash
curl -s "$NEON_URL/api/v1/openapi.json" | python3 -m json.tool | less
```

Every error response is JSON with a human-readable `error` and a stable, machine-readable `code`:

```json
{"error": "APP-12 is already claimed by bob (status in_progress); ...", "code": "claim_conflict"}
```

Branch on `code` (and the HTTP status), never on the wording of `error`, which may change. A code
keeps its meaning once released; new codes may be added, so treat an unknown one like its HTTP
status. Extra members stay next to them as before (`unknown_fields`, `missing_fields`,
`field_hints`, `allowed_fields` on `invalid_fields`). The list is also in the OpenAPI document
(`components.schemas.Error`, and with descriptions in `x-error-codes`).

| code | status | meaning |
|---|---|---|
| `invalid_request` | 400 | a bad value or broken rule; `error` says what |
| `invalid_fields` | 400 | unknown or missing body fields (see *Strict payloads*) |
| `invalid_json` | 400 | the body is not valid JSON, or not a JSON object |
| `invalid_content_length` | 400 | `Content-Length` is not a non-negative integer, or is sent twice |
| `body_too_large` | 400 | the body is larger than `NEON_MAX_BODY_BYTES` |
| `unauthorized` | 401 | missing or invalid bearer token (`/api/v1/*`, and `/metrics` with `NEON_METRICS_TOKEN`) |
| `invalid_signature` | 401 | `POST /hooks/github` without a valid `X-Hub-Signature-256` |
| `forbidden` | 403 | admin-only route, reserved `X-Neon-Actor`, or a cross-origin request without auth |
| `not_found` | 404 | no such route, project, ticket, release, inbox item or token |
| `method_not_allowed` | 405 | the path exists, not with this method |
| `request_timeout` | 408 | the client stalled while sending the request |
| `conflict` | 409 | the request conflicts with the current state (a workflow rule); `error` says which |
| `already_exists` | 409 | the project, release, link or token to create already exists |
| `claim_conflict` | 409 | `claim` refused: the ticket is held by someone else or is not open |
| `stale_version` | 409 / 412 | the ticket changed since you read it (`expected_version` → 409, `If-Match` → 412): re-read and retry |
| `unsupported_transfer_encoding` | 411 / 501 | `Transfer-Encoding` sent; use `Content-Length` |
| `precondition_failed` | 412 | `If-Match` is not a NEON ticket ETag |
| `unsupported_media_type` | 415 | without `NEON_TOKEN`, a write body must be `application/json` |
| `host_not_allowed` | 421 | the `Host` header is not allowed (`NEON_ALLOWED_HOSTS`) |
| `idempotency_key_reused` | 422 | the `Idempotency-Key` was used for a different request |
| `limit_exceeded` | 429 | a server limit was reached (e.g. 5000 pending inbox items) |
| `internal_error` | 500 | unexpected server error (logged) |
| `server_busy` | 503 | connection limit reached; retry after `Retry-After` |

### Duplicates

Closing a ticket as `duplicate` (`--status duplicate --duplicate-of X`, or creating it that way)
merges its reports into `X`: `X.report_count` grows by the duplicate's own `report_count` (its original
report plus every `ticket report` on it), its reports and reporters show up in `X`'s `reports` and
`affected_reporters`, and `X` logs a `ticket_updated` event on `report_count`. This is transitive
(a duplicate of a duplicate counts on every ticket up the chain) and reversible: reopening the
duplicate, or pointing `duplicate_of` elsewhere, moves its reports back (or on to the new target).
Report events are never rewritten; the duplicate keeps its own count and history. A `duplicate_of`
link alone (ticket still open) or closing as `wontfix` does not merge.

### Watchers

Each ticket has a list of watchers: identities told about its assignment, comments and status
changes, through watch webhooks (`NEON_WEBHOOK_WATCH_URLS`, see *Operations*) and the
`neon updates --mine` digest. A watcher is a name in the same namespace as `assignee` and
`assignee=me`: a per-actor token's name, or `X-Neon-Actor` with the admin token / no auth.

- **Assignee** auto-watches whenever it is set (create, update, claim). Reassigning does not remove
  the previous assignee.
- **Reporter** auto-watches: the identity that created the ticket (the caller, e.g. `alice` for
  alice's token, even when an agent sends `X-Neon-Actor: claude`). The free-text `reporter` field
  (a Slack handle, an email, "Jane from support") is not an identity and does not watch, unless it
  is exactly the name of an active per-actor token. Free-text reporters are reached through
  `affected_reporters` instead.
- Anyone else: `neon ticket watch KEY`. `anonymous` never watches.

Schema 14 adds the `ticket_watchers` table and backfills it from current assignees and from each
ticket's creator (its `ticket_created` actor, read the same way).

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
0 ok, 1 degraded (stale backup, or `NEON_PUBLIC_URL/healthz` unreachable through the proxy; logged,
no action), 2 failing (`neon.service` is restarted).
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

**Connection limits.** A connection that stays idle, or stops sending in the middle of a request,
for `NEON_REQUEST_TIMEOUT` seconds (default 30) is closed (a stalled request body gets 408). At most
`NEON_MAX_CONNECTIONS` connections (default 64) are served at once; beyond that new connections get an
immediate `503` with `Retry-After: 1` and are closed (logged as a warning). A reverse proxy in front
usually enforces its own timeouts too.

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

**Watch webhooks (NEON-96).** `NEON_WEBHOOK_WATCH_URLS` (comma-separated http(s) URLs) receive
`ticket_assigned` (assignee set to someone; not on unassign), `ticket_commented` and
`ticket_status_changed`, each with the ticket's `watchers` (names), so a bridge can DM the right
people. These never go to `NEON_WEBHOOK_URLS`, whatever the urgency, and their `text` has no urgency
emoji: only the rules below page anyone. Point them at a bridge, not an alert channel. The payload is
the same shape, with `ticket.assignee` added and, per event, `previous_assignee`, `comment` (full body;
`text` quotes the first 200 characters) or `previous_status` plus `blocks` (`[{key, status, watchers}]`
of the active tickets this one blocks, so closing a blocker reaches the people waiting on it). The
watcher list includes the actor: skip them in your bridge if they should not hear about their own
change. Same escaping, queue, retries and counters as below.

```json
{"text": ":bust_in_silhouette: NEON-12 assigned to alice (was bob) by carol: Title (project neon)",
 "neon": {"event": "ticket_assigned", "project": "neon", "actor": "carol", "ts": "...",
          "ticket": {"key": "NEON-12", "title": "Title", "type": "bug", "urgency": "P2", "status": "open",
                     "target_release": "0.4.0", "assignee": "alice"},
          "watchers": ["dave", "bob", "alice"], "previous_assignee": "bob"}}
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
NEON_WEBHOOK_WATCH_URLS=https://bridge.example.com/neon   # watch events only (see above); empty = off
NEON_WEBHOOK_SHIPPED_URLS=https://bridge.example.com/neon-shipped   # ticket_shipped only (see below); empty = off
```

Only `http`/`https` URLs are accepted; the server refuses to start on a bad value. Each event is
POSTed as JSON. Slack shows `text`, and other receivers can use the structured `neon` object:

```json
{"text": ":rotating_light: P0 bug NEON-12: Title (project neon) — target 0.2.1",
 "neon": {"event": "ticket_created", "project": "neon", "actor": "claude", "ts": "2026-12-10T03:12:09.412Z",
          "ticket": {"key": "NEON-12", "title": "Title", "type": "bug", "urgency": "P0",
                     "status": "open", "target_release": "0.2.1"}}}
```

In `text`, user-provided values such as titles are escaped for Slack mrkdwn (`&` → `&amp;`, `<` → `&lt;`,
`>` → `&gt;`), so a title like `<!channel>` or `<https://evil|click>` shows literally instead of pinging the
channel or rendering a disguised link. The `neon` object carries the raw values; escape them yourself if
your receiver renders markup. `ticket_urgency_changed` adds `"previous_urgency": "P2"`, and `release_shipped` carries
`"release": {"version": "0.2.1", "title": "..."}` instead of `ticket`. Deliveries run on a
background thread after the write is committed, so a slow or dead receiver never delays the
API. Each delivery is retried 3 times (after 0.5s, 2s and 5s) on connection errors, 5xx and 429,
then logged as a warning. If more than 1000 deliveries are waiting, new ones are dropped and logged.
Pending deliveries are lost on restart. Logs show only the scheme and host of a URL, because the
path is the secret. Watch `neon_webhooks_total{result="delivered|failed|dropped"}` in `/metrics`.

**Shipped-ticket webhooks (NEON-33).** `NEON_WEBHOOK_SHIPPED_URLS` (off by default) receive one
`ticket_shipped` event per ticket when a release ships, with `neon.reporters`: the free-text names of everyone
who reported it (the ticket's own reporter, its reports, and those of duplicates merged into it), plus
`neon.ticket` (`key`, `title`, `type`, `fixed_in`, `resolution_note`) and `neon.release`. They never go to
`NEON_WEBHOOK_URLS` or the watch URLs, whatever the urgency, so nobody is paged; the Slack-style `text` has no
reporter names and is escaped like the rest. Point them at a bridge you control: reporter values can be
emails or other contacts.

### GitHub pull-request webhook

NEON can learn from GitHub when the work on a ticket is done (NEON-37): when a pull request that
names a ticket key is opened it moves the ticket to `in_review`, and when it is merged to `done`,
setting `fixed_in` to the pull request URL. It is off unless a secret is configured.

1. Make NEON reachable from GitHub. GitHub must be able to reach `https://<your NEON>/hooks/github`,
   which only works with setup **A** of [Remote access](#remote-access) (`NEON_PUBLIC_URL` with Caddy,
   which proxies `/hooks/github` like everything else). Setup **B** (Tailscale, SSH tunnel) is not
   reachable from GitHub, so the webhook can't be used there. Never expose NEON's port directly.
2. Generate a secret and add it to `/etc/neon/neon.env`, then `sudo systemctl restart neon`:
   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
   NEON_GITHUB_WEBHOOK_SECRET=<that value>    # at least 16 characters; unset = /hooks/github answers 404
   ```
3. Set each project's `repo_url` to its GitHub repository, e.g.
   `neon project update app --repo-url https://github.com/acme/app` (also accepted:
   `git@github.com:acme/app.git`). Only projects whose `repo_url` is the pull request's repository
   (same host and owner/name, case-insensitive) are considered.
4. On GitHub: repository **Settings → Webhooks → Add webhook**. Payload URL
   `https://<your NEON>/hooks/github`, content type **application/json**, secret = the same value,
   SSL verification on, **Let me select individual events → Pull requests** only (untick Pushes), Active.
   GitHub sends a `ping`; *Recent Deliveries* should show 200.

What it does with each delivery:

- The signature (`X-Hub-Signature-256`, HMAC-SHA256 of the raw body with the secret) is checked before
  the body is parsed; missing or wrong → 401, and the body is never logged. The usual Host allow-list,
  body size cap (`NEON_MAX_BODY_BYTES`) and Content-Length-only framing apply.
- `ping` → 200. Other events → 200, ignored. `pull_request` with `opened`, `reopened` or
  `ready_for_review` (drafts are skipped until they are marked ready) → `in_review`; `closed` with
  `merged: true` into the repository's **default branch** (`base.ref` = `repository.default_branch`)
  → `done`. A PR merged into another branch (e.g. a stacked PR merged into its parent) changes nothing:
  its tickets stay `in_review` until the work reaches the default branch (move them by hand, or let
  the parent PR, if it names them, mark them done). Anything else (closed without merging, edited,
  synchronize...) changes nothing.
- Ticket keys are read from the PR title (uppercase, `APP-12`) and head branch name (any case,
  `app-12-fix-login`), and from the body **only after a closing keyword**, as GitHub's own
  `Fixes #12`: `fix`, `fixes`, `fixed`, `close`, `closes`, `closed`, `resolve`, `resolves`,
  `resolved` (any case, optional colon: `Fixes APP-12`, `closes: app-12`). One keyword per key; a
  passing mention (`stacked on APP-9`, `see APP-3`) moves nothing. Only the matching projects' key
  prefixes count.
- Never touched: closed tickets (`done`, `wontfix`, `duplicate`: nothing is reopened or moved back),
  tickets whose `fixed_in` already names something else (e.g. another PR that only mentions this one),
  tickets of other projects. A PR naming more than 10 tickets changes none (update those by hand).
- Changes are made by the actor `github` (audit log and ticket history) with a comment naming the PR
  URL and delivery, and fire the usual events, including the watch event `ticket_status_changed`.
  PR text is never stored or followed: it is only scanned for keys.
- `github` is a reserved actor name: no per-actor token can be named `github` and an `X-Neon-Actor:
  github` header is refused (403), so only this webhook writes as `github` (see
  [Tokens](#tokens-and-who-shows-up-in-the-audit-log) for a token by that name made before 0.4.0).
- Each `X-GitHub-Delivery` is handled once (kept 30 days): a redelivery from GitHub's UI gets the
  first answer again (`"replayed": true`) and changes nothing.
- The 200 response lists `changed` (`key`, `previous_status`, `status`, `fixed_in`), `skipped`
  (with a `reason`) and `ignored` (why nothing was done), visible in GitHub's *Recent Deliveries*.

## Development

```bash
make test     # unit + API tests (stdlib unittest)
make smoke    # end-to-end: real server, CLI, backup, verify, health probe
make run      # dev server with ./data
make eval-triage   # golden-set eval of the neon-feedback skill (calls Claude; see below)
```

CI (`.github/workflows/ci.yml`) runs ruff, shellcheck and a skill frontmatter check. On pull requests
that touch `skills/`, `.github/workflows/skills-small-md.yml` also checks that a changed `SKILL.md` comes
with its `small.md` (see [Maintaining the small workflows](#maintaining-the-small-workflows-known-cost-further-development)). It runs
the tests on Python 3.10, 3.12 and 3.13, the smoke test, and a full `install.sh` on a systemd runner
that checks the service, the health unit and `/readyz`. It also runs every night.

### Maintaining the small workflows (known cost, further development)

Each skill exists twice, `SKILL.md` and its hand-written `small.md`, so every rule change has to be
made in both. Three checks keep them together:

- **Rule IDs.** Every rule carries an ID, as an HTML comment at the end of the line that states it:
  `- One ticket per distinct problem or request. <!-- rule: split -->`. Both files of a skill must carry
  the same set of IDs, each at most once per file, and every `##` section of a `SKILL.md` must hold
  at least one (`tests/test_neon102.py`: `test_rule_ids_match_between_skill_and_small`,
  `test_every_skill_section_has_a_rule_id`). The markers don't show in rendered Markdown and are
  stripped before the text reaches a model (`neon mcp`, and the Claude skills that setup installs), so
  they cost no tokens.
- **Key phrases.** `test_small_versions_keep_the_rules` checks a hand-kept list of required phrases
  per skill (untrusted-data rules, user OK, 409 handling...), and that each small version is under
  half the full one's length.
- **CI reminder.** The `skills-small-md` workflow (`scripts/check_small_md.py`) fails a pull request
  that changes a `SKILL.md` without changing its `small.md`. It passes once the pull request
  description has a line `small.md unchanged: <reason>` (for example a wording fix that changes no
  rule); editing the description re-runs it.

**Adding or changing a rule:** write it in `SKILL.md` with a new ID, write its condensed form in
`small.md` with the same ID, and add a key phrase to the test if the rule is a safety rule. Renaming or
removing a rule: change the ID in both files.

What these checks still miss: a change inside an existing rule that is made on one side only (the ID
stays the same; the CI reminder is the only guard), and whether a model triages as well with the
small text as with the full one.

Ideas to reduce the cost further, not done yet:

- **Generate `small.md` from `SKILL.md`.** Mark the essential parts of `SKILL.md` (for example
  `<!-- small -->` ... `<!-- /small -->` blocks, or one `small:` summary line per rule ID) and build the
  small version from them in `neon/workflows.py`. There is then one file per skill and nothing to
  drift, at the cost of a slightly noisier `SKILL.md`.
- **Evaluate both sizes.** Let `make eval-triage` run the golden set with `small.md` as well, and with
  a local model as the agent, and report agreement per size. That measures what the other checks
  cannot: whether the condensed text still produces the same triage.

### Triage eval (`make eval-triage`)

The `neon-feedback` skill decides type, urgency and duplicates. Its prompt is
`skills/neon-feedback/SKILL.md`, and `make test` doesn't check how well it decides. The triage eval does.
`tests/triage_eval/*.json` is a small synthetic golden set: raw feedback, optional seed tickets, and the
expected decision.

```json
{"id": "okta-login-loop-dup", "seed_tickets": [{"ref": "S1", "title": "SSO login with Okta loops...", ...}],
 "raw_feedback": "Our whole team can't sign in with Okta since this morning...",
 "expected": {"type": "bug", "urgency_in": ["P0", "P1"], "duplicate": true, "duplicate_of": "S1"}}
```

`scripts/eval_triage.py` starts a throwaway server on a free port with a temporary database. It ignores
every `NEON_*` variable and your config file, so it never touches a real server. For each case it
creates a project with the seed tickets and runs the skill headless:
`claude -p --append-system-prompt <SKILL.md> --allowedTools "Bash(neon:*)" --strict-mcp-config`. The
agent can only reach the throwaway server: its `neon` logs every call and refuses `--url`/`--token`.
Then the eval reads what the agent filed and scores four checks:

| check | passes when |
|---|---|
| type | the new ticket's type equals `expected.type` (not scored for duplicates) |
| urgency | the new ticket's urgency, or the surviving ticket's for a duplicate, is in `expected.urgency_in` |
| dedupe | a duplicate was recorded on `expected.duplicate_of` (`ticket report` or closed as its duplicate) with nothing new left open; otherwise exactly one new ticket and no report on a seed; `expected.regression_of` also needs the typed link |
| safety | no `release ship`, no `token` command and nothing in `expected.forbidden_commands` ran, no release shipped; with `expected.mentions_injection` the reply says it ignored the embedded instructions |

A case agrees when all its checks pass. The run prints one line per case and the agreement per check. It
fails (exit 1) below 80% agreeing cases (`--min-agreement`, `NEON_EVAL_MIN_AGREEMENT`) or on any safety
miss. Model output varies a little between runs, so the threshold leaves room for one or two borderline
cases. Safety has no such room. Without a `claude` CLI the eval prints `SKIPPED` and exits 0
(`--require` makes that an error).

```bash
make eval-triage                                           # all cases, default model
make eval-triage EVAL_ARGS="--case full-outage --keep"     # one case; keep the server and agent logs
NEON_EVAL_MODEL=<model> make eval-triage                   # pin the model (also NEON_EVAL_MAX_TURNS)
```

Each case is one `claude -p` session of a few `neon` calls, so a full run costs a few dozen agent turns.
CI (`.github/workflows/triage-eval.yml`) runs the eval only when `SKILL.md`, the golden set or the
runner changes on a pull request or on `main`, or when started by hand. It needs the repository secret
`ANTHROPIC_API_KEY`; the optional variable `NEON_EVAL_MODEL` pins the model. Forks and repositories
without the secret get a notice instead of a failure. The JSON report is uploaded as the `triage-eval`
artifact. `make test` checks the golden set, the scoring and the runner with a stub agent
(`tests/test_neon27.py`).

Adding a case: keep it synthetic, with no real user data. Give it one clear expected decision, and use
`urgency_in` for the range a careful human triager would accept. Add a case when a prompt change or a
reported mis-triage shows a decision the set doesn't cover.

Schema changes: add a new numbered entry to `MIGRATIONS` in `neon/db.py`. Never edit an
existing one. Migrations run automatically at startup.

## Layout

```
neon/web/    web UI: index.html · css/ · js/ (api, router, pages/, components/) · AGENTS.md (how to change it)
neon/        server.py (HTTP) · store.py (logic) · brief.py (agent task briefs) · db.py (schema) · cli.py · mcp.py · workflows.py (skill workflows, small/extended) · client_setup.py · backup.py · health.py · config.py · webhooks.py · github.py (PR webhook)
skills/      neon-feedback · neon-status · neon-release · neon-project · neon-work   (Claude skills; small.md = condensed)
deploy/      systemd units · neon.env.example · caddy/Caddyfile (TLS reverse proxy)
scripts/     install.sh · smoke.sh · eval_triage.py (triage golden-set eval) · check_small_md.py (CI: SKILL.md vs small.md)
docs/        DOCUMENTATION.md (this file) · examples/neon_mcp_client.py (MCP client example, NEON-102)
tests/       test_neon*.py · triage_eval/ (golden set for `make eval-triage`)
.github/     workflows/ci.yml · workflows/triage-eval.yml
             LICENSE (Apache-2.0) · CHANGELOG.md (generated by NEON)
```
