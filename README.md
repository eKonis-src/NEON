# NEON Tickets

NEON Tickets (NEON for short) is an AI-native ticket service. Instead of filling in forms, you hand raw feedback (a bug
report, a Slack thread, notes from a customer call) to an AI agent: a Claude Code session, or any
MCP client, including local models. The agent reads your project's brief and current state, splits the feedback into separate issues, checks for
duplicates, classifies each one, gives it an urgency (P0–P3), suggests a target release and files
it with its reasoning. NEON stores the tickets and keeps a full audit trail, so you can later ask
what's going on, what changed this week, or for the patch notes of a release.

It is built for small teams that work with AI agents: one shared NEON server holds the
tickets, and everyone (people and agents alike) talks to it through the same `neon` CLI or
`neon mcp`, with their own token.

```
 feedback ──▶ AI agent ──(neon-feedback workflow)──▶ neon CLI or MCP ──HTTP+token──▶ neon server ──▶ SQLite (WAL)
                 ▲                                                                        │             │
                 └──── neon-status / neon-release / neon-project workflows ◀──────────────┘         neon-backup.timer (6h)
                                                                                                    neon-health.timer (2m)
```

## Key features

- **AI does the triage, with Claude or any other model.** Five workflows turn feedback into
  tickets, answer status questions, write patch notes, manage the ticket workflow and hand
  tickets to coding agents, one branch and pull request per ticket. Claude Code gets them as
  skills ([Use NEON Tickets with Claude](docs/claude.md)); any other MCP client or local model
  gets the same rules from `neon mcp` as prompts, resources and a `workflow` tool, in a `small`
  (for small-context models) or `extended` version
  ([Other MCP clients and local models](docs/DOCUMENTATION.md#other-mcp-clients-and-local-models)).
- **Agent-first CLI and API.** Everything speaks JSON. The `neon` CLI is built for tool use,
  `neon mcp` exposes the same functions to any MCP client, and the HTTP API describes itself at
  `/api/v1/openapi.json`, with a stable code on every error.
- **A web UI for people.** A dashboard, ticket list, ticket details with the triage reasoning,
  releases with patch notes and the activity log. Product and support people can edit tickets,
  comment, and confirm or correct the AI's triage from the browser, without the CLI.
- **Unattended intake.** Slack, email or support webhooks can drop feedback into a project's
  inbox, to be triaged later by an agent.
- **Accountable, and honest about AI accuracy.** Every change is recorded in an append-only audit
  log under the name of the token that made it. AI triage accuracy is measured only on tickets a
  person actually reviewed; a random audit sample of auto-applied triage goes to review, a
  calibration report suggests how much to trust the model's confidence, and the triage agent
  learns from past corrections.
- **Closes the loop.** Watch tickets and get notified on assignment, comments and status changes;
  an optional GitHub webhook moves tickets to review and done as their pull requests open and
  merge; at release time the release workflow drafts a "you asked, we shipped" message for each reporter.
- **Zero dependencies and robust.** Python 3.10+ standard library and SQLite only, no pip
  install. Transactional writes, schema migrations, a systemd watchdog, a health probe that
  restarts the service, and integrity-checked backups every 6 hours.

## Quick-Start

### 1. Install the server

Run the published image on the machine that will host NEON:

```bash
docker run -d --name neon --restart unless-stopped -p 127.0.0.1:6366:6366 -v neon-data:/data ghcr.io/ekonis-src/neon-tickets:latest
docker exec neon neon whoami
```

The container keeps the database and its backups (every 6 hours) in the `neon-data` volume and
generates an admin token on first start (`docker exec neon neon-token` prints it). Run the `neon`
commands below with `docker exec neon` in front, or from a machine set up as a client (step 3).
NEON listens on `127.0.0.1:6366` only; to reach it from other machines, put it behind Caddy or
Tailscale as described in [Remote access](docs/DOCUMENTATION.md#remote-access). Docker Compose,
upgrades and backups are covered in [Docker](docs/DOCUMENTATION.md#docker). No Docker? See
[Standalone installation](#standalone-installation).

### 2. Register your project

```bash
neon project create myapp --name "My App" --prefix APP --version 1.0.0 --brief-file BRIEF.md
neon -p myapp project update --state "Beta. 1.1.0 in progress."
```

The brief and state are what the triage agent reads before it triages, so a few lines on what the product
is and where it stands go a long way. Set `default_project` in `~/.config/neon/config.json` so
you can drop `-p`. You can also just ask Claude: "add the project myapp to NEON".

### 3. Add a collaborator or a client-only machine

Each person, and each machine that runs an agent, gets their own token. On the server:

```bash
docker exec neon neon token create alice
```

(On a [standalone installation](#standalone-installation):
`sudo bash -c 'set -a; . /etc/neon/neon.env; neon token create alice'`.)

This prints the token (shown only once) and a `setup_command`. Send alice the command, and the
token separately. She runs the command on her machine and pastes the token when asked: it
installs only the `neon` CLI, her config and the Claude skills, with no sudo and no server
parts. Her changes then show up as `alice` in the audit log. See
[Add a collaborator](docs/DOCUMENTATION.md#add-a-collaborator) for details.

### 4. Create your first ticket

```bash
neon ticket create --title "Export button does nothing" --type bug --urgency P2
neon ticket list --status active --brief
neon ui --open
```

`neon ui` opens the web UI for your project.

### 5. Use it from Claude

In any Claude Code session on a machine set up as above, just talk: "Log this feedback: ...",
"What changed since Monday?", "Ship 1.1.0". See **[Use NEON Tickets with Claude](docs/claude.md)** for
the skills and what to say. Other MCP clients and local models: see
[Other MCP clients and local models](docs/DOCUMENTATION.md#other-mcp-clients-and-local-models).

### Standalone installation

To run NEON without Docker, on a Linux host with systemd and Python 3.10+:

```bash
git clone https://github.com/eKonis-src/NEON-Tickets.git NEON && cd NEON
sudo ./scripts/install.sh
neon whoami
```

The installer sets up the service, backups every 6 hours and a health check, installs the
`neon` CLI and the Claude skills, and gives you a personal token. It asks whether AI clients should
get the `small` or `extended` workflows (`--context small|extended`; see
[Context size](docs/DOCUMENTATION.md#context-size-small-or-extended)). Run it again at any time to
upgrade (take a backup first: `sudo systemctl start neon-backup.service`). As with Docker, NEON
listens on `127.0.0.1:6366` only; see [Remote access](docs/DOCUMENTATION.md#remote-access).
Then continue from step 2 above.

## Documentation

Everything else is in **[docs/DOCUMENTATION.md](docs/DOCUMENTATION.md)**:

- [Docker](docs/DOCUMENTATION.md#docker): the container image and Docker Compose
- [Install on a server](docs/DOCUMENTATION.md#install-on-a-server): what the installer puts where,
  [project settings](docs/DOCUMENTATION.md#project-settings) (triage policy, completion status) and
  [tokens](docs/DOCUMENTATION.md#tokens-and-who-shows-up-in-the-audit-log)
- [Remote access](docs/DOCUMENTATION.md#remote-access) with Caddy, Tailscale or an SSH tunnel
- [Add a collaborator](docs/DOCUMENTATION.md#add-a-collaborator)
- [Use NEON Tickets with Claude](docs/claude.md): the skills, what triage records,
  [measuring and tuning AI triage](docs/claude.md#measuring-and-tuning-ai-triage) and the
  [feedback inbox](docs/claude.md#feedback-inbox-unattended-intake)
- [MCP clients](docs/DOCUMENTATION.md#mcp-clients): the [MCP server](docs/DOCUMENTATION.md#mcp-server-neon-mcp) and
  [other MCP clients and local models](docs/DOCUMENTATION.md#other-mcp-clients-and-local-models)
- [Web UI](docs/DOCUMENTATION.md#web-ui)
- [CLI reference](docs/DOCUMENTATION.md#cli)
- [HTTP API](docs/DOCUMENTATION.md#http-api), including
  [duplicates](docs/DOCUMENTATION.md#duplicates), [watchers](docs/DOCUMENTATION.md#watchers) and
  [polling for changes](docs/DOCUMENTATION.md#polling-for-changes)
- [Operations](docs/DOCUMENTATION.md#operations): health checks, metrics, backups and restore,
  webhooks and the [GitHub pull-request webhook](docs/DOCUMENTATION.md#github-pull-request-webhook)
- [Development](docs/DOCUMENTATION.md#development), the
  [triage eval](docs/DOCUMENTATION.md#triage-eval-make-eval-triage) and the
  [code layout](docs/DOCUMENTATION.md#layout)

Release history is in [CHANGELOG.md](CHANGELOG.md).

## License

NEON is licensed under the [Apache License 2.0](LICENSE) (SPDX: `Apache-2.0`).
