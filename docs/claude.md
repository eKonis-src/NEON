# Use NEON Tickets with Claude

How Claude Code works with NEON Tickets: the five `neon-*` skills, how AI triage is recorded,
measured and tuned, and the feedback inbox. For the rest of the reference see
[DOCUMENTATION.md](DOCUMENTATION.md); for other MCP clients and local models see
[Other MCP clients and local models](DOCUMENTATION.md#other-mcp-clients-and-local-models).

## Contents

- [Talk to it](#talk-to-it)
- [The skills](#the-skills)
- [Measuring and tuning AI triage](#measuring-and-tuning-ai-triage)
- [Feedback inbox (unattended intake)](#feedback-inbox-unattended-intake)

## Talk to it

In any Claude Code session on a machine set up with `install.sh` (server) or
`install.sh --client` (see [Add a collaborator](DOCUMENTATION.md#add-a-collaborator)), just talk:

- "Log this feedback: *users on Safari can't log in since yesterday, also someone wants CSV export*"
- "What's going on with myapp?" or "What changed since Monday?"
- "Close APP-12, fixed in a1b2c3" or "APP-15 is a duplicate of APP-9"
- "Write the patch notes for 1.1.0" or "Ship 1.1.0 and move what's left to 1.1.1"
- "Work on APP-12" to have a Claude coding agent implement a ticket and open a pull request

## The skills

The skills are picked up automatically by any Claude Code session on the server, and on any
machine set up with `install.sh --client` (see [Add a collaborator](DOCUMENTATION.md#add-a-collaborator)):

| skill | say things like |
|-------|-----------------|
| `neon-feedback` | "Log this feedback: *users on Safari can't log in since yesterday, also someone wants CSV export*", "Process the inbox" |
| `neon-status` | "What's ongoing on myapp?", "Any updates since Monday?", "What's in 1.4.0?", "Status of APP-12" |
| `neon-release` | "Write the patch notes for 1.4.0", "Ship 1.4.0 and move what's left to 1.4.1" |
| `neon-project` | "Update the project state: we're in freeze", "Close APP-12, fixed in a1b2c3", "APP-15 is a duplicate of APP-9" |
| `neon-work` | "Work on APP-12", "Fix APP-7 and close it when done", "Start agents on the 1.4.0 tickets" |

`neon-work` hands tickets to coding agents: Claude Code, or any other coding agent (it is also served
over MCP, see [Other MCP clients and local models](DOCUMENTATION.md#other-mcp-clients-and-local-models)). For one ticket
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

# Measuring and tuning AI triage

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

# Feedback inbox (unattended intake)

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
