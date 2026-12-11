# NEON

An AI-native ticket service. You hand raw feedback to a Claude session; Claude reads the
project's brief and current state, splits the feedback into issues, checks for duplicates,
classifies each one, gives it an urgency (P0–P3), suggests a target release and files it with
its reasoning. NEON stores the tickets and keeps a full audit trail. You can then ask what's
going on, what changed, or for patch notes.

- **Zero dependencies**: Python 3.10+ standard library and SQLite (WAL mode, FTS5 for ticket search: included in the python.org, Debian/Ubuntu and GitHub Actions builds). No pip install.
- **Robust**: transactional writes, append-only audit log, schema migrations, systemd watchdog,
  health-probe timer that restarts the service, and integrity-checked backups every 6h with retention.
- **Agent-first**: JSON everywhere, a `neon` CLI built for tool use, and four Claude skills.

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
| client config for the user who ran sudo | `~/.config/neon/config.json` (0600) |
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

## Using it from Claude

The skills are picked up automatically by any Claude Code session on the server:

| skill | say things like |
|-------|-----------------|
| `neon-feedback` | "Log this feedback: *users on Safari can't log in since yesterday, also someone wants CSV export*" |
| `neon-status` | "What's ongoing on myapp?", "Any updates since Monday?", "What's in 1.4.0?", "Status of APP-12" |
| `neon-release` | "Write the patch notes for 1.4.0", "Ship 1.4.0 and move what's left to 1.4.1" |
| `neon-project` | "Update the project state: we're in freeze", "Close APP-12, fixed in a1b2c3", "APP-15 is a duplicate of APP-9" |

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

## CLI

```bash
neon summary                                    # brief, state, version, counts, urgent tickets
neon ticket list --status active --brief        # ongoing work (active = open,in_progress,blocked,in_review)
neon ticket list --urgency P0,P1 -q "login"     # filter + search
#   -q: full-text search, stemmed ("searching" finds "Search is slow"), all words must match, or an
#   exact key (-q APP-12); results ranked by relevance with a "score" unless --sort is given
neon ticket similar --text "search takes forever on big projects" [--status active|closed|all] [--limit 5]
                                                # dedupe: top-N similar tickets, score 0..1 + matched_terms (--text - reads stdin)
neon ticket list --since 7d --sort updated
neon ticket show APP-12 / history APP-12
neon ticket create --title ... --type bug --urgency P1 --release 1.0.1   # or --json - for a full payload
neon ticket update APP-12 --status done --comment "fixed in a1b2c3"
neon updates --since 24h                        # audit-log activity feed
neon suggest-release --urgency P2 --type feature
neon release list | create 1.1.0 | update 1.1.0 --status in_progress | ship 1.1.0 --carry-over-to 1.1.1
                                                # ship needs an existing release (404 otherwise); --create to make it on the fly
#   ship refuses (409) while active tickets still target the release: --carry-over-to moves them,
#   --force ships anyway and lists them as "unfinished"
neon patchnotes --version 1.1.0 [--format json] # or --since 14d
neon patchnotes --version 1.1.0 --draft         # preview: all tickets of 1.1.0 (not wontfix/duplicate), with status
neon health
```

Configuration comes from flags, then `NEON_URL` / `NEON_TOKEN` / `NEON_PROJECT` / `NEON_ACTOR`,
then `~/.config/neon/config.json`.

## HTTP API

All JSON. `/api/v1/*` requires `Authorization: Bearer <token>`; `X-Neon-Actor` names who made the
change in the audit log.

| method & path | |
|---|---|
| `GET /healthz` | liveness (process up), no auth |
| `GET /readyz` | readiness: DB reachable and writable, schema current, disk space, backup age. `ok` / `degraded` → 200, `fail` → 503 |
| `GET /metrics` | Prometheus text: ticket gauges, DB size, backup age, uptime |
| `GET, POST /api/v1/projects` | list / create |
| `GET, PATCH /api/v1/projects/{slug}` | brief, state, version, name, repo_url |
| `GET /api/v1/projects/{slug}/summary` | dashboard |
| `GET /api/v1/projects/{slug}/events?since=` | activity feed |
| `GET /api/v1/projects/{slug}/suggest-release?urgency=&type=` | release suggestion |
| `GET /api/v1/projects/{slug}/patchnotes?version=\|since=&format=md\|json&include_chores=1&draft=1` | patch notes; `draft=1` (needs `version`) previews all non-wontfix/duplicate tickets of the version with their status |
| `GET, POST /api/v1/projects/{slug}/releases` · `PATCH .../releases/{v}` · `POST .../releases/{v}/ship` | releases |
| `GET, POST /api/v1/projects/{slug}/tickets` | filters: `status, urgency, type, release, component, assignee, tag, q, updated_since, sort, limit`. `q` is a full-text search (FTS5, porter stemming) over title, description, raw_feedback, component and tags, every word must match (or equal a ticket key); with `q` results are ordered by relevance (`sort=relevance`, the default then) and carry a `score` (bm25, higher = better) |
| `GET /api/v1/projects/{slug}/tickets/similar?text=&status=active\|closed\|all&limit=5` | dedupe: tickets most similar to free text (any significant term may match; stopwords and 1–2 char words dropped), ranked by bm25. Each: `key, title, status, urgency, type, target_release, score` (0..1, relative to the best hit) and `matched_terms`. `limit` 1–50; empty `text` → 400 |
| `GET, PATCH /api/v1/tickets/{key}` · `POST .../comments` · `GET .../events` | single ticket |

Nothing is ever deleted through the API. Tickets are closed as `done`, `wontfix` or `duplicate`.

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
neon/        server.py (HTTP) · store.py (logic) · db.py (schema) · cli.py · backup.py · health.py · config.py
skills/      neon-feedback · neon-status · neon-release · neon-project   (Claude skills)
deploy/      systemd units + neon.env.example
scripts/     install.sh · smoke.sh
tests/       test_neon.py
```
