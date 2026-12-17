"""GitHub pull-request webhook receiver (NEON-37): `POST /hooks/github`.

Off unless NEON_GITHUB_WEBHOOK_SECRET is set. Every delivery must carry a valid
`X-Hub-Signature-256` (HMAC-SHA256 of the raw body with that secret), checked before the body is
parsed. Only `pull_request` events act:

- opened / reopened / ready_for_review (not drafts) -> active tickets go to `in_review`;
- closed with merged=true into the repository's default branch -> active tickets go to `done`
  (a PR merged into another branch, e.g. a stacked PR into its parent, changes nothing);
- anything else (closed unmerged, edited, synchronize, ...) changes nothing.

Ticket keys are taken from the PR title and head branch name, and from the body only after a closing
keyword (`Fixes NEON-12`, like GitHub's own), with a strict regex, and only
for projects on this server whose `repo_url` is the PR's repository (normalised host/owner/name).
Closed tickets (done, wontfix, duplicate) are never touched, so nothing is reopened or moved back;
a ticket whose `fixed_in` already names something else is left alone; a PR naming more than
MAX_TICKETS_PER_PR tickets changes none. Changes go through Store.update_ticket under the actor
`github`, so the audit log and NEON-96 watch events see them like any other status change.
Each X-GitHub-Delivery is handled once: a redelivery gets the stored response and writes nothing.

PR text is untrusted: it is only scanned for keys, never stored, echoed or acted upon.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

from . import db
from .store import CLOSED_STATUSES, RESERVED_ACTORS, Invalid, Store

ACTOR = "github"
assert ACTOR in RESERVED_ACTORS  # nobody else can hold a token or send X-Neon-Actor by this name
MAX_TICKETS_PER_PR = 10
DELIVERY_TTL = timedelta(days=30)
OPEN_ACTIONS = ("opened", "reopened", "ready_for_review")
MIN_SECRET_LENGTH = 16

SIGNATURE_RE = re.compile(r"^sha256=([0-9a-fA-F]{64})$")
DELIVERY_RE = re.compile(r"^[0-9A-Za-z-]{1,100}$")
EVENT_RE = re.compile(r"^[a-z_]{1,64}$")
# A ticket key: a project prefix (2-10 letters/digits starting with a letter) and a number, not glued
# to other letters or digits on either side. Title and body: uppercase only (NEON-12, as written in
# prose); branch names are usually lowercase (neon-12-fix-login), so they are matched ignoring case.
KEY_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,9})-([1-9][0-9]{0,8})(?![A-Za-z0-9])")
BRANCH_KEY_RE = re.compile(KEY_RE.pattern, re.IGNORECASE)
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
SCAN_LIMITS = {"title": 1024, "body": 65536, "branch": 255}
# In the body a key counts only right after a closing keyword, as GitHub's own "Fixes #12" (any case,
# optional colon): passing mentions ("stacked on NEON-96", "see NEON-3") never move a ticket.
CLOSING_KEYWORDS = ("fix", "fixes", "fixed", "close", "closes", "closed", "resolve", "resolves", "resolved")
BODY_KEY_RE = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(CLOSING_KEYWORDS) + r")(?:[ \t]*:[ \t]*|[ \t]+)"
                         r"([A-Za-z][A-Za-z0-9]{1,9})-([1-9][0-9]{0,8})(?![A-Za-z0-9])", re.IGNORECASE)


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """True if `header` is `sha256=<hex HMAC-SHA256 of body with secret>` (constant-time compare)."""
    m = SIGNATURE_RE.match((header or "").strip())
    if not m or not secret:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), m.group(1).lower().encode())


def repo_id(url: str | None) -> tuple[str, str] | None:
    """(host, "owner/name") of a repository URL, lowercased, or None if it isn't one.
    Accepts https://host/owner/name[.git][/], ssh://git@host/owner/name.git and git@host:owner/name.git."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    m = re.match(r"^[A-Za-z0-9_.-]+@([A-Za-z0-9.-]+):(?!/)(.+)$", url)
    if m:
        host, path = m.group(1), m.group(2)
    else:
        try:
            parsed = urlparse(url)
            host = parsed.hostname
        except ValueError:
            return None
        if parsed.scheme not in ("https", "http", "ssh", "git") or not host or parsed.query or parsed.fragment:
            return None
        path = parsed.path
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or not all(NAME_RE.match(p) and p not in (".", "..") for p in parts):
        return None
    host = host.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host, f"{parts[0]}/{parts[1]}".lower()


def extract_keys(title: str, body: str, branch: str, prefixes) -> list[str]:
    """Ticket keys (PREFIX-N, uppercased, first occurrence order) with a prefix in `prefixes`: any in the
    title (uppercase) or branch (any case), and in the body only after a closing keyword."""
    found: list[str] = []
    for text, regex, limit in ((title, KEY_RE, SCAN_LIMITS["title"]), (branch, BRANCH_KEY_RE, SCAN_LIMITS["branch"]),
                               (body, BODY_KEY_RE, SCAN_LIMITS["body"])):
        for prefix, number in regex.findall((text or "")[:limit]):
            key = f"{prefix.upper()}-{number}"
            if prefix.upper() in prefixes and key not in found:
                found.append(key)
    return found


def _str(value, field: str, *, required=True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise Invalid(f"pull_request payload: '{field}' must be a string")
    return value


def parse_pull_request(payload: dict) -> dict:
    """The fields NEON uses from a `pull_request` event payload, validated (Invalid -> 400)."""
    pr, repo = payload.get("pull_request"), payload.get("repository")
    if not isinstance(pr, dict) or not isinstance(repo, dict):
        raise Invalid("pull_request payload: 'pull_request' and 'repository' objects are required")
    action = _str(payload.get("action"), "action")
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        raise Invalid("pull_request payload: 'pull_request.number' must be a positive integer")
    repo_url = _str(repo.get("html_url"), "repository.html_url")
    full_name = _str(repo.get("full_name"), "repository.full_name")
    rid = repo_id(repo_url)
    if rid is None or urlparse(repo_url).scheme != "https" or rid[1] != full_name.lower():
        raise Invalid("pull_request payload: 'repository.html_url' and 'repository.full_name' do not agree")
    url = _str(pr.get("html_url"), "pull_request.html_url")
    if url != f"{repo_url.rstrip('/')}/pull/{number}":
        raise Invalid("pull_request payload: 'pull_request.html_url' is not this repository's pull request URL")
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    return {
        "action": action, "number": number, "url": url, "repo": rid,
        "draft": pr.get("draft") is True, "merged": pr.get("merged") is True,
        "title": _str(pr.get("title"), "pull_request.title", required=False),
        "body": _str(pr.get("body"), "pull_request.body", required=False),
        "branch": _str(head.get("ref"), "pull_request.head.ref", required=False),
        "base": _str(base.get("ref"), "pull_request.base.ref", required=False),
        "default_branch": _str(repo.get("default_branch"), "repository.default_branch", required=False),
    }


def _decide(row, target: str, url: str) -> tuple[dict | None, str]:
    """(update payload or None, reason) for one ticket."""
    if row["status"] in CLOSED_STATUSES:
        return None, f"ticket is {row['status']}: closed tickets are never reopened or changed"
    fixed_in = (row["fixed_in"] or "").strip()
    if fixed_in and fixed_in.rstrip("/") != url:
        return None, "fixed_in already names something else; left as it is"
    update = {}
    if row["status"] != target:
        update["status"] = target
    if fixed_in != url:
        update["fixed_in"] = url
    return (update or None), ("already up to date" if not update else "")


def handle_pull_request(store: Store, payload: dict, delivery: str) -> dict:
    """Apply one signed `pull_request` delivery. Returns the response body (stored for redeliveries)."""
    if not DELIVERY_RE.match(delivery or ""):
        raise Invalid("missing or malformed X-GitHub-Delivery header")
    pr = parse_pull_request(payload)
    target = None
    if pr["action"] in OPEN_ACTIONS:
        target = None if pr["draft"] else "in_review"
    elif pr["action"] == "closed" and pr["merged"] and pr["base"] and pr["base"] == pr["default_branch"]:
        target = "done"
    result: dict = {"delivery": delivery, "event": "pull_request", "action": pr["action"],
                    "pull_request": pr["url"], "target_status": target, "changed": [], "skipped": [],
                    "ignored": None, "replayed": False}
    with store.tx() as conn:
        now = store._now()
        cutoff = db.iso(datetime.fromisoformat(now.replace("Z", "+00:00")) - DELIVERY_TTL)
        conn.execute("DELETE FROM github_deliveries WHERE received_at < ?", (cutoff,))
        row = conn.execute("SELECT result FROM github_deliveries WHERE delivery_id=?", (delivery,)).fetchone()
        if row is not None:
            return {**json.loads(row["result"]), "replayed": True}
        if target is None:
            result["ignored"] = ("draft pull request" if pr["action"] in OPEN_ACTIONS else
                                 "closed without merging" if pr["action"] == "closed" and not pr["merged"] else
                                 "merged into a branch other than the repository's default branch"
                                 if pr["action"] == "closed" else
                                 f"action '{pr['action']}' changes nothing")
        else:
            _apply(store, conn, pr, target, delivery, result)
        conn.execute("INSERT INTO github_deliveries(delivery_id, event, action, result, received_at)"
                     " VALUES (?,?,?,?,?)", (delivery, "pull_request", pr["action"][:64],
                                             json.dumps(result, ensure_ascii=False), now))
    return result


def _apply(store: Store, conn, pr: dict, target: str, delivery: str, result: dict) -> None:
    projects = {r["id"]: r["key_prefix"] for r in conn.execute(
        "SELECT id, key_prefix, repo_url FROM projects WHERE repo_url IS NOT NULL")
        if repo_id(r["repo_url"]) == pr["repo"]}
    if not projects:
        result["ignored"] = "no project on this server has this repository as its repo_url"
        return
    keys = extract_keys(pr["title"], pr["body"], pr["branch"], set(projects.values()))
    if not keys:
        result["ignored"] = "no ticket key of this repository's projects in the title, body or branch"
        return
    if len(keys) > MAX_TICKETS_PER_PR:
        result["ignored"] = (f"names {len(keys)} tickets, more than {MAX_TICKETS_PER_PR}:"
                             " nothing changed (update them by hand)")
        return
    verb = "merged" if target == "done" else "opened" if pr["action"] == "opened" else pr["action"].replace("_", " ")
    for key in keys:
        row = conn.execute("SELECT key, project_id, status, fixed_in FROM tickets WHERE key=?", (key,)).fetchone()
        if row is None or row["project_id"] not in projects:
            result["skipped"].append({"key": key, "reason": "no such ticket"})
            continue
        update, reason = _decide(row, target, pr["url"])
        if update is None:
            result["skipped"].append({"key": key, "status": row["status"], "reason": reason})
            continue
        update["comment"] = f"GitHub pull request {pr['url']} {verb} (delivery {delivery})."
        ticket = store.update_ticket(key, update, ACTOR, caller=ACTOR)
        result["changed"].append({"key": key, "previous_status": row["status"], "status": ticket["status"],
                                  "fixed_in": ticket["fixed_in"]})
