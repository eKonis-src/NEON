"""Human-readable CLI output: aligned tables for lists, one line per event for activity.

The CLI prints these when `--format table` is chosen, which is the default when stdout is a
terminal. Pipes, scripts and agents get JSON unless they ask for a table.
"""

from __future__ import annotations

import shutil
from datetime import datetime


def _width() -> int:
    return max(shutil.get_terminal_size((120, 24)).columns, 60)


_CONTROL = {c: None for c in (*range(0, 32), *range(127, 160))}


def _one_line(text) -> str:
    # no newlines or runs of spaces; no control characters (ANSI escapes in feedback can't drive the terminal)
    return " ".join(str(text).split()).translate(_CONTROL)


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[: max(n - 1, 0)] + "…"


def _when(ts: str | None) -> str:
    """'Dec 11 14:02' in local time (ISO UTC in, as the API returns it)."""
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return ts[:16]
    return dt.strftime("%b %d %H:%M")


def table(rows: list[dict], columns: list[tuple[str, str]], flex: str | None = None) -> str:
    """Align `rows` under `columns` [(key, header)]. The `flex` column takes the room left over
    in the terminal and is clipped to fit; the others keep their natural width."""
    if not rows:
        return "(nothing)"
    columns = [(k, h) for k, h in columns if any(r.get(k) not in (None, "") for r in rows)]  # drop empty ones
    cells = [[_one_line("" if r.get(k) is None else r[k]) for k, _ in columns] for r in rows]
    widths = [max(len(h), *(len(c[i]) for c in cells)) for i, (_, h) in enumerate(columns)]
    if flex:
        i = [k for k, _ in columns].index(flex)
        room = _width() - (sum(widths) - widths[i]) - 2 * (len(columns) - 1)
        widths[i] = max(min(widths[i], room), 12)
    def line(values):
        return "  ".join(_clip(v, widths[i]).ljust(widths[i]) for i, v in enumerate(values)).rstrip()
    out = [line([h for _, h in columns]), line(["-" * w for w in widths])]
    out += [line(c) for c in cells]
    return "\n".join(out)


def tickets(items: list[dict]) -> str:
    rows = [{**t, "release": t.get("target_release") or "-",
             "reports": t.get("report_count") if (t.get("report_count") or 0) > 1 else "",
             "updated": _when(t.get("updated_at")),
             "score": f"{t['score']:.2f}" if isinstance(t.get("score"), (int, float)) else t.get("score")}
            for t in items]
    cols = [("key", "KEY"), ("urgency", "PRI"), ("type", "TYPE"), ("status", "STATUS"),
            ("release", "VERSION"), ("title", "TITLE"), ("reports", "REP"), ("updated", "UPDATED")]
    if items and "score" in items[0]:
        cols.append(("score", "SCORE"))
    if len({t.get("project") for t in items}) > 1:  # cross-project list (NEON-94)
        cols.insert(1, ("project", "PROJECT"))
    footer = f"\n{len(items)} ticket{'s' if len(items) != 1 else ''}"
    return table(rows, cols, flex="title") + footer


LONG_FIELDS = ("description", "ai_rationale", "resolution_note", "brief", "state", "notes")


def event_line(e: dict, width: int | None = None) -> str:
    """One line per audit-log event: when, who, what."""
    what = e["kind"].replace("_", " ")
    if e.get("ticket"):  # the key says it is a ticket: "NEON-17 status: open -> done"
        what = e["ticket"] + {"ticket_created": " created: " + (e.get("ticket_title") or ""),
                              "ticket_updated": ""}.get(e["kind"], " " + what)
    if e.get("field"):
        old, new = e.get("old_value"), e.get("new_value")
        if e["field"].rsplit(".", 1)[-1] in LONG_FIELDS:  # free text: the new text only (old is in --format json)
            change = new if new not in (None, "") else "cleared"
        else:
            change = f"{old} -> {new}" if old not in (None, "") else (new if new not in (None, "") else "cleared")
        what += f" {e['field']}: {change}"
    elif e.get("body") and e["kind"] != "ticket_created":
        what += f": {e['body']}"
    line = f"{_when(e.get('ts')):<12}  {_clip(_one_line(e.get('actor') or '-'), 22):<22}  {_one_line(what)}"
    return _clip(line, width or _width())


def events(items: list[dict]) -> str:
    if not items:
        return "(no activity)"
    width = _width()
    return "\n".join(event_line(e, width) for e in items)


def projects(items: list[dict]) -> str:
    rows = [{**p, "completion": (p.get("settings") or {}).get("completion_status", "")} for p in items]
    return table(rows, [("slug", "SLUG"), ("name", "NAME"), ("version", "VERSION"), ("key_prefix", "KEYS"),
                        ("completion", "COMPLETION")], flex="name")


def releases(items: list[dict]) -> str:
    rows = [{**r, "done": f"{r.get('tickets_done', '')}/{r.get('tickets_total', '')}"
             if "tickets_total" in r else "", "date": r.get("released_at", "")[:10] if r.get("released_at")
             else (r.get("target_date") or "")} for r in items]
    return table(rows, [("version", "VERSION"), ("status", "STATUS"), ("date", "DATE"), ("done", "DONE"),
                        ("title", "TITLE")], flex="title")


def tokens(items: list[dict]) -> str:
    rows = [{**t, "active": "yes" if t.get("active") else "no", "last": _when(t.get("last_used_at"))}
            for t in items]
    return table(rows, [("name", "NAME"), ("active", "ACTIVE"), ("last", "LAST USED")])


def inbox(items: list[dict]) -> str:
    rows = [{**i, "received": _when(i.get("created_at")), "resolution": i.get("resolution") or ""}
            for i in items]
    return table(rows, [("id", "ID"), ("status", "STATUS"), ("source", "SOURCE"), ("reporter", "REPORTER"),
                        ("text", "TEXT"), ("resolution", "RESOLUTION"), ("received", "RECEIVED")], flex="text")
