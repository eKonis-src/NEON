---
name: neon-project
description: Manage NEON projects and ticket lifecycle — register a project, write or refresh its brief, current state and version, and move tickets through their workflow (start, block, review, close, won't-fix, mark duplicate, reassign, re-prioritise, comment). Use when the user says "add project", "update the brief/state", "we're now on version X", "start/close/assign NEON-12", "mark as duplicate", or otherwise changes ticket or project data.
---

# Managing NEON projects and tickets

Use the `neon` CLI. Pass `--actor claude` on writes so the audit log shows who changed what.
Nothing is ever deleted: closed tickets use a terminal status, and every change is in history.

## Projects

The **brief** and **state** are what triage (neon-feedback) reads to judge urgency, so keep them
useful:

- **Brief** (stable): what the product is, who uses it, what matters most (goals, key metrics,
  critical flows), main components, and what is explicitly out of scope.
- **State** (changes often): current phase (alpha/beta/GA/freeze), what's in flight, known
  fires, upcoming milestones, constraints ("no schema changes until 2.0").

```bash
neon project list
neon project create acme --name "Acme App" --prefix ACME --version 0.3.0 --brief-file brief.md
neon -p acme project show
neon -p acme project update --state-file - <<'EOF'
Beta. 1.4.0 in progress (onboarding rework), release freeze from Dec 15.
Known issue: intermittent 502s on /export under load.
EOF
neon -p acme project update --version 1.4.1
```

When asked to write a brief from a codebase or README, read it first and draft the brief with
the sections above; show it to the user before saving if it is substantial. Prefix: 2–10
uppercase characters, used in ticket keys (`ACME-42`). It cannot be changed later.

## Ticket lifecycle

Statuses: `open → in_progress → in_review → done`, plus `blocked`, `wontfix`, `duplicate`.
`closed_at` is set automatically when a ticket enters done/wontfix/duplicate and cleared if it
is reopened.

```bash
neon ticket update ACME-12 --status in_progress --assignee alice
neon ticket update ACME-12 --status blocked --comment "waiting on API key from vendor"
neon ticket update ACME-12 --status done --fixed-in a1b2c3d \
  --resolution "Exports no longer time out on large projects"
neon ticket update ACME-13 --status duplicate --duplicate-of ACME-12
neon ticket update ACME-14 --status wontfix --comment "out of scope per brief"
neon ticket update ACME-15 --urgency P1 --release 1.4.1 --rationale "customer escalation"
neon ticket comment ACME-12 "repro steps confirmed on staging"
```

Always add a `--comment` explaining *why* for status changes other than starting work, and a
`--rationale` when you change urgency or release.

When closing as **done**, pass `--fixed-in` with the commit SHA or PR URL that resolved it, and
`--resolution` with one plain-language, user-facing line describing the outcome (it can end up
in patch notes, so no internal jargon). Ticket writes return a `warnings` list (also printed to
stderr); heed it. "target_release is not set" means the ticket won't appear in any versioned
patch notes: set `--release` to the version it ships in (ask the user if unsure). "without
fixed_in" means the resolution isn't traceable: add `--fixed-in` if you know it. Warnings never
block the write, so fix them with a follow-up update. When closing as duplicate, also comment on
the surviving ticket with any new information from the duplicate.

If the user asks to close tickets in bulk (e.g. "everything merged in this PR"), list the
matching tickets first, confirm, then update each.
