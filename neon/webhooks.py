"""Outbound webhooks: POST a JSON notification for urgent tickets and shipped releases, and (NEON-96)
watch events to a separate set of URLs.

A `WebhookDispatcher` is registered as a Store listener, so it only ever sees committed writes.
Deliveries go through a bounded in-memory queue drained by one daemon thread: the request that
caused the event never waits on the network. When the queue is full the notification is dropped
and logged. Failed deliveries are retried with backoff, then logged and counted.

Payload (Slack incoming webhooks read `text`; other receivers can use the structured `neon` object):

    {"text": ":rotating_light: P0 bug NEON-12: Title (project neon) — target 0.2.1",
     "neon": {"event": "ticket_created", "project": "neon", "actor": "...", "ts": "...",
              "ticket": {"key", "title", "type", "urgency", "status", "target_release"}}}

Shipped tickets (NEON-33): `ticket_shipped`, one per ticket of a release when it ships, goes only to
`shipped_urls` (NEON_WEBHOOK_SHIPPED_URLS, off by default), never to the alert or watch URLs. `neon.reporters`
lists the free-text reporter names (ticket's own, its reports, those of merged duplicates); the Slack text
carries none of them. Extra members: `release` {version, title}, `ticket.fixed_in` / `resolution_note`.

Watch events (NEON-96) — `ticket_assigned`, `ticket_commented`, `ticket_status_changed` — go only to the
`watch_urls` (NEON_WEBHOOK_WATCH_URLS), never to the alert URLs, whatever the ticket's urgency: they are
for a bridge that DMs the people in `neon.watchers`, not for paging. Their text has no urgency emoji
and no mentions. Extra `neon` members: `watchers` (names), `ticket.assignee`, and per event
`previous_assignee` / `comment` / `previous_status` + `blocks` ([{key, status, watchers}] of the active
tickets this one blocks).
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Sequence
from urllib.parse import urlparse

from . import __version__

log = logging.getLogger("neon.webhooks")

URGENCY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
URGENCY_EMOJI = {"P0": ":rotating_light:", "P1": ":warning:", "P2": ":large_blue_circle:", "P3": ":white_circle:"}
DEFAULT_BACKOFF = (0.5, 2.0, 5.0)
WATCH_EVENTS = ("ticket_assigned", "ticket_commented", "ticket_status_changed")
SHIPPED_EVENTS = ("ticket_shipped",)
COMMENT_PREVIEW = 200  # characters of a comment quoted in the Slack text (the full body is in `neon.comment`)
_STOP = object()


def redact(url: str) -> str:
    """Webhook URLs usually embed a secret (Slack puts it in the path): log only scheme and host."""
    p = urlparse(url)
    return f"{p.scheme}://{p.hostname or ''}{f':{p.port}' if p.port else ''}/…"


def at_or_above(urgency: str | None, minimum: str) -> bool:
    return urgency in URGENCY_RANK and URGENCY_RANK[urgency] <= URGENCY_RANK[minimum]


def should_send(event: dict, min_urgency: str) -> bool:
    """Whether an event goes to the alert URLs. Watch events never do (see `is_watch_event`)."""
    kind = event.get("kind")
    if kind == "release_shipped":
        return True
    ticket = event.get("ticket") or {}
    if kind == "ticket_created":
        return at_or_above(ticket.get("urgency"), min_urgency)
    if kind == "ticket_urgency_changed":
        # only a raise *into* the threshold: P2 -> P1 notifies, P0 -> P1 or P1 -> P0 does not
        return at_or_above(ticket.get("urgency"), min_urgency) and \
            not at_or_above(event.get("previous_urgency"), min_urgency)
    return False


def is_watch_event(event: dict) -> bool:
    return event.get("kind") in WATCH_EVENTS


def is_shipped_event(event: dict) -> bool:
    return event.get("kind") in SHIPPED_EVENTS


def escape_mrkdwn(value) -> str:
    """Escape Slack's three control characters so user text renders literally.

    Slack parses `<...>` as links and mentions (`<!channel>`, `<https://x|label>`, `<@U123>`), and
    `&` starts an entity; its docs require `&amp;`, `&lt;`, `&gt;` for user-provided text. Other
    receivers get the unescaped values in the structured `neon` object.
    """
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_text(event: dict) -> str:
    """Slack-compatible one-liner. Every interpolated value is escaped: titles come from feedback."""
    e = escape_mrkdwn
    kind, project = event.get("kind"), e(event.get("project"))
    if kind == "ticket_shipped":  # NEON-33: no reporter names in the text, they are in `neon.reporters`
        t, rel = event.get("ticket") or {}, event.get("release") or {}
        note = f" — {e(t['resolution_note'])}" if t.get("resolution_note") else ""
        return (f":package: {e(t.get('key'))} shipped in {e(rel.get('version'))}: {e(t.get('title'))}"
                f" (project {project}){note}")
    if kind == "release_shipped":
        rel = event.get("release") or {}
        title = f" — {e(rel['title'])}" if rel.get("title") else ""
        return f":rocket: {project} {e(rel.get('version'))} shipped{title}"
    t = event.get("ticket") or {}
    if kind in WATCH_EVENTS:
        return format_watch_text(event)
    target = f" — target {e(t['target_release'])}" if t.get("target_release") else ""
    emoji = URGENCY_EMOJI.get(t.get("urgency"), "")
    key, title, ttype, urgency = e(t.get("key")), e(t.get("title")), e(t.get("type")), e(t.get("urgency"))
    if kind == "ticket_urgency_changed":
        return (f"{emoji} {key} raised {e(event.get('previous_urgency'))} → {urgency}:"
                f" {title} ({ttype}, project {project}){target}")
    return f"{emoji} {urgency} {ttype} {key}: {title} (project {project}){target}"


def format_watch_text(event: dict) -> str:
    """Plain one-liner for a watch event: no urgency emoji, every value escaped (no mentions, no links)."""
    e, kind = escape_mrkdwn, event.get("kind")
    t = event.get("ticket") or {}
    key, title, project, actor = e(t.get("key")), e(t.get("title")), e(event.get("project")), e(event.get("actor"))
    if kind == "ticket_assigned":
        prev = f" (was {e(event['previous_assignee'])})" if event.get("previous_assignee") else ""
        return (f":bust_in_silhouette: {key} assigned to {e(t.get('assignee'))}{prev} by {actor}:"
                f" {title} (project {project})")
    if kind == "ticket_status_changed":
        blocks = [b.get("key") for b in event.get("blocks") or []]
        unblocks = f" — it blocks {e(', '.join(blocks))}" if blocks else ""
        return (f":arrows_counterclockwise: {key} {e(event.get('previous_status'))} → {e(t.get('status'))}"
                f" by {actor}: {title} (project {project}){unblocks}")
    body = " ".join(str(event.get("comment") or "").split())
    if len(body) > COMMENT_PREVIEW:
        body = body[:COMMENT_PREVIEW - 1].rstrip() + "…"
    return f":speech_balloon: {actor} commented on {key}: {title} (project {project}): {e(body)}"


def build_payload(event: dict) -> dict:
    neon = {"event": event.get("kind"), "project": event.get("project"),
            "actor": event.get("actor"), "ts": event.get("ts")}
    for k in ("ticket", "previous_urgency", "release", "watchers", "previous_assignee", "comment",
              "previous_status", "blocks", "reporters"):
        if k in event:
            neon[k] = event[k]
    return {"text": format_text(event), "neon": neon}


class WebhookDispatcher:
    """Store listener that POSTs matching events to every configured URL from a background thread."""

    def __init__(self, urls: Sequence[str], min_urgency: str = "P1", timeout: float = 5.0,
                 queue_size: int = 1000, backoff: Sequence[float] = DEFAULT_BACKOFF,
                 sleep: Callable[[float], None] = time.sleep, watch_urls: Sequence[str] = (),
                 shipped_urls: Sequence[str] = ()):
        self.urls = tuple(urls)
        self.watch_urls = tuple(watch_urls)  # NEON-96: receive watch events only
        self.shipped_urls = tuple(shipped_urls)  # NEON-33: receive ticket_shipped only (reporters attached)
        self.min_urgency = min_urgency
        self.timeout = timeout
        self.backoff = tuple(backoff)  # one delay per retry: len(backoff) retries after the first attempt
        self._sleep = sleep
        self._queue: queue.Queue = queue.Queue(maxsize=queue_size)
        self._lock = threading.Lock()
        self.counters = {"delivered": 0, "failed": 0, "dropped": 0}
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------- producer side (request threads)
    def __call__(self, event: dict) -> None:
        if is_watch_event(event):
            urls = self.watch_urls
        elif is_shipped_event(event):
            urls = self.shipped_urls
        elif should_send(event, self.min_urgency):
            urls = self.urls
        else:
            return
        if not urls:
            return
        payload = build_payload(event)
        for url in urls:
            try:
                self._queue.put_nowait((url, payload))
            except queue.Full:
                self._count("dropped")
                log.warning("webhook queue full (%d), dropping %s for %s",
                            self._queue.maxsize, payload["neon"]["event"], redact(url))

    # ------------------------------------------------------------- worker
    def start(self) -> "WebhookDispatcher":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="webhooks")
            self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        """Ask the worker to finish what is queued, waiting at most `timeout` seconds."""
        if self._thread is None:
            return
        try:
            self._queue.put(_STOP, timeout=timeout)
        except queue.Full:
            pass
        self._thread.join(timeout)
        self._thread = None

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every queued delivery has finished (tests, shutdown). True if the queue drained."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.01)
        return True

    def stats(self) -> dict:
        with self._lock:
            return {**self.counters, "queued": self._queue.qsize()}

    def _count(self, name: str) -> None:
        with self._lock:
            self.counters[name] += 1

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                self._deliver(*item)
            except Exception:  # noqa: BLE001 - the worker must survive anything
                log.exception("webhook worker error")
            finally:
                self._queue.task_done()

    def _deliver(self, url: str, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        event = payload["neon"]["event"]
        error = ""
        for attempt in range(len(self.backoff) + 1):
            if attempt:
                self._sleep(self.backoff[attempt - 1])
            req = urllib.request.Request(url, data=data, method="POST", headers={
                "Content-Type": "application/json; charset=utf-8", "User-Agent": f"neon/{__version__}"})
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 - http(s) only, checked in config
                    resp.read()
                self._count("delivered")
                return
            except urllib.error.HTTPError as e:
                error = f"HTTP {e.code}"
                if e.code < 500 and e.code != 429:
                    break  # the receiver rejected the payload; retrying will not help
            except (urllib.error.URLError, OSError, ValueError) as e:
                error = str(getattr(e, "reason", e))
        self._count("failed")
        log.warning("webhook %s to %s failed after %d attempt(s): %s", event, redact(url), attempt + 1, error)
