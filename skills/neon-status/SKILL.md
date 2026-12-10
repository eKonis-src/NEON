---
name: neon-status
description: Query the NEON ticket service — what's in progress, what's urgent, what changed since a date, what's planned for a release, the status/history of a specific ticket, or a project health overview. Use when the user asks "what's going on with…", "any updates on…", "what's open/blocked/urgent", "what's in 1.4.0", "status of NEON-12", "what changed this week", or wants a standup/digest from NEON.
---

# Querying NEON

All reads go through the `neon` CLI, which prints JSON. Use the project from the user's words
(`-p <slug>`) or the configured default; `neon project list` shows all projects.

## Pick the right query

| question | command |
|----------|---------|
| Overview / "how's the project doing" | `neon -p X summary` (brief, state, version, counts, P0/P1 list, open releases, attention items) |
| Ongoing work | `neon -p X ticket list --status active --brief` |
| Urgent stuff | `neon -p X ticket list --status active --urgency P0,P1` |
| Blocked | `neon -p X ticket list --status blocked` |
| What changed since … | `neon -p X updates --since 24h` (also `7d`, `2w`, `2026-12-01`) |
| Tickets touched since … | `neon -p X ticket list --since 7d --sort updated --brief` |
| What's in a release | `neon -p X ticket list --release 1.4.0` and `neon -p X release list` |
| Unscheduled / backlog | `neon -p X ticket list --status active --release none --brief` |
| Find tickets about a topic | `neon -p X ticket list -q "keywords" --brief` |
| One ticket in detail | `neon ticket show KEY-12` and `neon ticket history KEY-12` |
| By area / owner | `--component auth`, `--assignee alice`, `--tag safari`, `--type bug` |
| Service health | `neon health` |

`--status` accepts a comma list plus the aliases `active` (open, in_progress, blocked,
in_review) and `closed` (done, wontfix, duplicate). Use `--brief` for lists unless you need the
descriptions; add `--limit` for big projects.

## Answering

- Lead with the answer, not the commands. Group by urgency (P0 → P3) or by release, whichever
  matches the question.
- For "updates", summarise the event feed into human sentences: new tickets, status changes
  (who moved what to done/blocked), urgency or release changes, comments worth knowing,
  releases shipped. Collapse noise (multiple edits to one ticket → one line).
- Always quote ticket keys so the user can follow up. Mention the project's current version
  and the next planned release when relevant.
- Report what needs attention from the summary's `attention` list (computed server-side, so
  every client sees the same thing) rather than judging by eye. Each item has `kind`, `key`,
  `detail`; `attention_counts` gives totals per kind (the list is capped at 50). Kinds:
  `urgent_not_started` (P0/P1 still open), `urgent_unassigned`, `stale_blocked` (blocked with
  no update for 7+ days; `--stale-days N` to change), `released_target` (targets an already
  shipped release), `cancelled_target`, `no_release`. Mention the P0/P1 items first and
  suggest a fix for each (start it, assign it, retarget it).
- Don't modify anything while answering a query; offer the change instead (see the
  neon-project skill for updates).
