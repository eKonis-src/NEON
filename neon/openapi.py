"""OpenAPI 3.1 description of the NEON HTTP API (NEON-82), served at GET /api/v1/openapi.json.

Paths come from the server's route table, so a route can't exist without appearing here; each
route's summary, query parameters and body come from ROUTE_DOCS below, keyed by handler name, and
building the document fails if a route has no entry (tests/test_neon82.py checks this). Body
schemas reuse the store's writable-field lists (the same ones that refuse unknown fields), so they
can't drift from what the server accepts. The full prose reference is docs/DOCUMENTATION.md.
"""
from __future__ import annotations

import inspect
import re

from . import store as s

# Path parameter descriptions, by handler argument name.
PATH_PARAMS = {
    "slug": "project slug",
    "key": "ticket key, e.g. NEON-12",
    "version": "release version (SemVer)",
    "item_id": "inbox item id",
    "name": "per-actor token name",
    "rel": "file path under the web UI folder (may contain '/')",
}

# JSON types of body fields that are not plain strings.
FIELD_TYPES = {
    "settings": {"type": "object"},
    "tags": {"type": ["array", "string"], "items": {"type": "string"}},
    "add_tags": {"type": ["array", "string"], "items": {"type": "string"}},
    "remove_tags": {"type": ["array", "string"], "items": {"type": "string"}},
    "expected_version": {"type": "integer", "minimum": 1},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "needs_review": {"type": "boolean"}, "force": {"type": "boolean"}, "reopen": {"type": "boolean"},
    "create": {"type": "boolean"}, "triage_correction": {"type": "boolean"},
    "ai_triage": {"type": "object"},
    "type": {"type": "string", "enum": list(s.TYPES)},
    "urgency": {"type": "string", "enum": list(s.URGENCIES)},
    "kind": {"type": "string", "enum": list(s.LINK_KINDS)},
}
STATUS_FIELDS = {  # `status` means a different enum per body
    "ticket": list(s.STATUSES), "release": list(s.RELEASE_STATUSES),
    "inbox": ["filed", "merged", "ignored", "pending"],
}

TICKET_FILTERS = ("status", "urgency", "type", "release", "component", "assignee", "tag", "needs_review", "q",
                  "updated_since", "sort", "limit")
EVENT_QUERY = ("since", "after_id", "limit", "watcher")


def _body(fields, required=(), status: str | None = None, desc: str = "") -> dict:
    props = {}
    for f in fields:
        if f == "status" and status:
            props[f] = {"type": "string", "enum": STATUS_FIELDS[status]}
        else:
            props[f] = FIELD_TYPES.get(f, {"type": "string"})
    schema = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    if desc:
        schema["description"] = desc
    return schema


# handler name -> {summary, query?, body?, auth?, content?, idempotent?}
# auth: "bearer" (default for /api/v1), "none", "metrics" (open unless NEON_METRICS_TOKEN), "github"
ROUTE_DOCS: dict[str, dict] = {
    "healthz": {"summary": "Liveness: the process is up", "auth": "none"},
    "readyz": {"summary": "Readiness: database, schema, disk space, backup age (fail → 503)", "auth": "none"},
    "version": {"summary": "Server name, version and public URL", "auth": "none"},
    "metrics": {"summary": "Prometheus metrics", "auth": "metrics", "content": "text/plain"},
    "github_hook": {"summary": "GitHub pull_request webhook (signed with NEON_GITHUB_WEBHOOK_SECRET)",
                    "auth": "github", "body": {"type": "object"}},
    "web_index": {"summary": "Web UI page", "auth": "none", "content": "text/html"},
    "web_file": {"summary": "Web UI static file", "auth": "none", "content": "*/*"},
    "openapi_doc": {"summary": "This OpenAPI document", "auth": "none"},
    "meta": {"summary": "Enumerations (types, urgencies, statuses, ...), project settings, caller identity"},
    "me": {"summary": "Who the server thinks the caller is"},
    "projects_list": {"summary": "List projects"},
    "projects_create": {"summary": "Create a project", "idempotent": True,
                        "body": _body(s.PROJECT_CREATE_FIELDS, ("slug",))},
    "project_get": {"summary": "Get a project (brief, state, version, effective settings)"},
    "project_update": {"summary": "Update a project", "body": _body(s.PROJECT_UPDATE_FIELDS)},
    "project_summary": {"summary": "Project dashboard with attention items", "query": ("stale_days",)},
    "project_events": {"summary": "Project activity feed (oldest first; after_id pages forward)",
                       "query": EVENT_QUERY},
    "project_suggest": {"summary": "Suggest a target release", "query": ("urgency", "type", "include_prereleases")},
    "project_patchnotes": {"summary": "Patch notes (Markdown, or JSON with format=json)",
                           "query": ("version", "since", "format", "include_chores", "draft", "with_resolution",
                                     "by_reporter"), "content": "text/markdown"},
    "releases_list": {"summary": "List releases", "query": ("status",)},
    "releases_create": {"summary": "Create a release", "idempotent": True,
                        "body": _body(s.RELEASE_CREATE_FIELDS, ("version",), status="release")},
    "release_update": {"summary": "Update a release", "body": _body(s.RELEASE_UPDATE_FIELDS, status="release")},
    "release_ship": {"summary": "Ship a release (the only way to mark it released)",
                     "body": _body(s.RELEASE_SHIP_FIELDS)},
    "tickets_list": {"summary": "List / search a project's tickets", "query": TICKET_FILTERS},
    "tickets_stats": {"summary": "Ticket counts by type, urgency, status, release, component",
                      "query": TICKET_FILTERS[:-2]},
    "triage_stats": {"summary": "AI triage accuracy", "query": ("since",)},
    "triage_calibrate": {"summary": "Suggested triage_policy thresholds",
                         "query": ("since", "target", "min_samples", "conservative")},
    "triage_precedents": {"summary": "Recent human triage corrections, as examples", "query": ("limit",)},
    "project_changes": {"summary": "Code changes recorded in tickets' fixed_in", "query": ("release",)},
    "tickets_create": {"summary": "Create a ticket", "idempotent": True,
                       "body": _body(s.TICKET_CREATE_FIELDS, ("title", "type", "urgency"), status="ticket")},
    "tickets_similar": {"summary": "Tickets most similar to free text (dedupe)", "query": ("text", "status", "limit")},
    "tickets_list_all": {"summary": "List / search tickets across all projects",
                         "query": TICKET_FILTERS + ("project",)},
    "events_all": {"summary": "Activity feed across all projects", "query": EVENT_QUERY},
    "ticket_get": {"summary": "Get a ticket (ETag = its version)"},
    "ticket_brief": {"summary": "Agent task brief (Markdown, or JSON with format=json)",
                     "query": ("format", "completion_status"), "content": "text/markdown"},
    "ticket_update": {"summary": "Update a ticket (honours If-Match → 412, expected_version → 409)",
                      "body": _body(s.TICKET_UPDATE_FIELDS, status="ticket"), "if_match": True},
    "ticket_claim": {"summary": "Atomically claim an open ticket (409 claim_conflict if held)",
                     "body": _body(s.CLAIM_FIELDS), "if_match": True},
    "ticket_unclaim": {"summary": "Release a claim", "body": _body(s.UNCLAIM_FIELDS), "if_match": True},
    "ticket_comment": {"summary": "Comment on a ticket", "idempotent": True,
                       "body": _body(s.COMMENT_FIELDS, ("body",))},
    "ticket_watch": {"summary": "Start watching a ticket", "body": _body(s.WATCH_FIELDS)},
    "ticket_unwatch": {"summary": "Stop watching a ticket", "body": _body(s.UNWATCH_FIELDS)},
    "ticket_link": {"summary": "Link two tickets", "idempotent": True, "body": _body(s.LINK_FIELDS, ("to", "kind"))},
    "ticket_unlink": {"summary": "Remove a link", "body": _body(s.LINK_FIELDS, ("to", "kind"))},
    "ticket_report": {"summary": "Add another report of the same issue", "idempotent": True,
                      "body": _body(s.REPORT_FIELDS, ("feedback",))},
    "ticket_events": {"summary": "A ticket's history", "query": ("since", "after_id", "limit")},
    "inbox_add": {"summary": "Queue raw feedback (idempotent on external_id)",
                  "body": _body(s.INBOX_ADD_FIELDS, ("text",))},
    "inbox_list": {"summary": "List inbox items", "query": ("status", "sort", "limit", "after_id")},
    "inbox_counts": {"summary": "Inbox items per status"},
    "inbox_get": {"summary": "Get an inbox item"},
    "inbox_resolve": {"summary": "Resolve (filed / merged / ignored) or reopen an inbox item",
                      "body": _body(s.INBOX_RESOLVE_FIELDS, ("status",), status="inbox")},
    "tokens_list": {"summary": "List per-actor tokens (admin only)"},
    "tokens_create": {"summary": "Create a per-actor token (admin only; the secret is shown once)",
                      "body": _body(s.TOKEN_CREATE_FIELDS, ("name",))},
    "token_revoke": {"summary": "Revoke a token (admin only)", "body": _body(())},
    "token_rotate": {"summary": "Issue a new secret for a token (admin only)", "body": _body(())},
}

_GROUP = re.compile(r"\((?:\[\^/\]\+|\.\+)\)")


def openapi_path(pattern: str, params: list[str]) -> str:
    """'^/api/v1/tickets/([^/]+)$' + ['key'] -> '/api/v1/tickets/{key}'."""
    names = iter(params)
    return _GROUP.sub(lambda _m: "{" + next(names) + "}", pattern.strip("^$"))


def _operation(method: str, path: str, name: str, params: list[str]) -> dict:
    doc = ROUTE_DOCS.get(name)
    if doc is None:
        raise KeyError(f"route {method} {path} (handler {name}) has no entry in neon.openapi.ROUTE_DOCS")
    op: dict = {"operationId": name, "summary": doc["summary"],
                "tags": [path.split("/")[3] if path.startswith("/api/v1/") else "ops"]}
    parameters = [{"name": p, "in": "path", "required": True, "description": PATH_PARAMS[p],
                   "schema": {"type": "string"}} for p in params]
    parameters += [{"name": q, "in": "query", "required": False, "schema": {"type": "string"}}
                   for q in doc.get("query", ())]
    if path.startswith("/api/"):
        parameters.append({"name": "X-Neon-Actor", "in": "header", "required": False, "schema": {"type": "string"},
                           "description": "the agent acting for the token's owner, recorded as '<name> (via X)'"})
    if doc.get("idempotent"):
        parameters.append({"name": "Idempotency-Key", "in": "header", "required": False,
                           "schema": {"type": "string", "minLength": 1, "maxLength": 255},
                           "description": "replays the first response for 24h instead of writing twice"})
    if doc.get("if_match"):
        parameters.append({"name": "If-Match", "in": "header", "required": False, "schema": {"type": "string"},
                           "description": 'ticket ETag ("<version>"); stale → 412 stale_version'})
    if parameters:
        op["parameters"] = parameters
    if "body" in doc:
        op["requestBody"] = {"required": method != "PATCH" and bool(doc["body"].get("required")),
                             "content": {"application/json": {"schema": doc["body"]}}}
    content = doc.get("content", "application/json")
    ok_content = {content: {"schema": {"type": "string"}}} if content != "application/json" else {}
    if content != "application/json" and name in ("project_patchnotes", "ticket_brief"):
        ok_content["application/json"] = {"schema": {}}  # format=json
    if not ok_content:
        ok_content = {"application/json": {"schema": {}}}
    ok = "201" if doc.get("idempotent") or name in ("tokens_create",) else "200"
    op["responses"] = {ok: {"description": "success", "content": ok_content},
                       "default": {"$ref": "#/components/responses/Error"}}
    auth = doc.get("auth", "bearer" if path.startswith("/api/") else "none")
    op["security"] = {"bearer": [{"bearer": []}], "metrics": [{}, {"bearer": []}]}.get(auth, [])
    return op


def build(routes, handler_cls, version: str, public_url: str | None = None) -> dict:
    """The OpenAPI document for `routes` (server.ROUTES), handlers looked up on `handler_cls`."""
    paths: dict[str, dict] = {}
    for method, pattern, name in routes:
        params = list(inspect.signature(getattr(handler_cls, name)).parameters)[1:]
        path = openapi_path(pattern.pattern, params)
        paths.setdefault(path, {})[method.lower()] = _operation(method, path, name, params)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "NEON ticket service", "version": version,
            "description": "Errors are JSON {\"error\": \"<text>\", \"code\": \"<code>\"}: branch on `code` (stable),"
                           " show `error` (may change). Unknown or missing body fields are refused (400"
                           " invalid_fields). Full reference: docs/DOCUMENTATION.md in the NEON repository.",
        },
        "servers": [{"url": public_url or "/"}],
        "security": [{"bearer": []}],
        "paths": paths,
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer",
                                           "description": "NEON_TOKEN (admin) or a per-actor token (neon_...)"}},
            "schemas": {"Error": {
                "type": "object", "required": ["error", "code"],
                "properties": {
                    "error": {"type": "string", "description": "human-readable message; wording may change"},
                    "code": {"type": "string", "enum": list(s.ERROR_CODES),
                             "description": "stable machine-readable code; new codes may be added"},
                    "unknown_fields": {"type": "array", "items": {"type": "string"}},
                    "missing_fields": {"type": "array", "items": {"type": "string"}},
                    "field_hints": {"type": "object", "additionalProperties": {"type": "string"}},
                    "allowed_fields": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": True,
            }},
            "responses": {"Error": {
                "description": "error; see `code`",
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}},
        },
        "x-error-codes": dict(s.ERROR_CODES),
    }
