"""NEON HTTP API (stdlib only).

    python3 -m neon.server

Unauthenticated: GET /healthz, /readyz, /version, /api/v1/openapi.json (NEON-82), and /metrics
unless NEON_METRICS_TOKEN is set (then /metrics needs `Authorization: Bearer` with that token or
NEON_TOKEN). The web UI's static files (GET / and /ui/*, from NEON_WEB_DIR) are open too: they hold
no data, and the page itself calls /api/v1 with a token the user enters.
POST /hooks/github (NEON-37) is the only write without a bearer token: it is off (404) unless
NEON_GITHUB_WEBHOOK_SECRET is set, and every delivery must be signed with that secret.
Everything else under /api/v1 requires `Authorization: Bearer <token>`: the admin token ($NEON_TOKEN)
or an active per-actor token (see /api/v1/tokens, admin only). The actor recorded in the audit
log is derived from the token (its name, or `admin`); an `X-Neon-Actor` header that differs is
kept only as an annotation: "alice (via claude)". Without NEON_TOKEN (localhost dev) the header,
or "anonymous", is recorded as before.
Every error body is {"error": "<text>", "code": "<code>"}, code one of store.ERROR_CODES (NEON-82).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__, github, health, openapi
from . import store as store_mod
from .backup import last_backup
from .config import Config, host_name, is_loopback_host
from .store import (
    DEFAULT_CALIBRATION_MIN_SAMPLES,
    DEFAULT_CALIBRATION_TARGET,
    DEFAULT_PRECEDENTS,
    TOKEN_PREFIX,
    Invalid,
    NeonError,
    StaleVersion,
    Store,
)
from .webhooks import WebhookDispatcher

log = logging.getLogger("neon")

SEG = r"([^/]+)"
ROUTES: list[tuple[str, re.Pattern, str]] = []


def route(method: str, pattern: str):
    def deco(fn):
        ROUTES.append((method, re.compile(f"^{pattern}$"), fn.__name__))
        return fn
    return deco


STATIC_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
    ".ico": "image/x-icon", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}
# The UI renders untrusted ticket text: scripts only from this origin, no framing, API on same origin.
STATIC_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:;"
              " font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self';"
              " frame-ancestors 'none'")


class Forbidden(NeonError):
    status = 403
    code = "forbidden"


class PreconditionFailed(NeonError):
    status = 412
    code = "precondition_failed"


class UnsupportedMediaType(NeonError):
    status = 415
    code = "unsupported_media_type"


class MisdirectedRequest(NeonError):
    status = 421
    code = "host_not_allowed"


# /api/v1 paths served without a bearer token: the API description holds no data (NEON-82).
PUBLIC_API_PATHS = ("/api/v1/openapi.json",)
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
SURROGATE_RE = re.compile("[\ud800-\udfff]")
CONTROL_RE = re.compile("[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]")  # C0 controls and DEL, not \t \n \r


def clean_json(value, where: str = "body"):
    """Validate every string in a parsed JSON body (NEON-64): a lone UTF-16 surrogate ("\\ud800",
    which can't be stored as UTF-8) or a NUL byte → 400; other control characters (except tab,
    newline, carriage return) are stripped, so they never reach stored text."""
    if isinstance(value, str):
        if SURROGATE_RE.search(value):
            raise NeonError(f"invalid unicode in {where}: lone UTF-16 surrogate")
        if "\x00" in value:
            raise NeonError(f"invalid character in {where}: NUL byte")
        return CONTROL_RE.sub("", value)
    if isinstance(value, list):
        return [clean_json(v, where) for v in value]
    if isinstance(value, dict):
        return {clean_json(k, "a field name"): clean_json(v, f"'{k}'" if isinstance(k, str) else where)
                for k, v in value.items()}
    return value


ETAG_RE = re.compile(r'^(?:W/)?"?(\d+)"?$')


def etag(ticket: dict) -> str:
    """A ticket's ETag is its integer `version` (NEON-59), quoted: "7"."""
    return f'"{ticket["version"]}"'


class Handler(BaseHTTPRequestHandler):
    server_version = f"neon/{__version__}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Headers and body go out as two writes: with Nagle + delayed ACK every keep-alive response
    # stalled ~40 ms (NEON-46). TCP_NODELAY sends both at once.
    disable_nagle_algorithm = True
    store: Store
    cfg: Config
    webhooks: WebhookDispatcher | None = None

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt, *args):  # silence default stderr logging; we log in _dispatch
        pass

    def _send(self, status: int, body, content_type="application/json; charset=utf-8",
              headers: dict | None = None):
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False, indent=None).encode()
        else:
            data = str(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self._status = status

    def _error(self, status: int, code: str, message: str, headers: dict | None = None):
        """An error response: `error` (human text) plus `code`, one of store.ERROR_CODES (NEON-82)."""
        self._send(status, {"error": message, "code": code}, headers=headers)

    def _content_length(self) -> int:
        """Declared body length. Negative or non-integer values are rejected (NEON-38, NEON-50):
        rfile.read(-1) would read to EOF and bypass max_body_bytes."""
        raw = (self.headers.get("Content-Length") or "0").strip()
        if not (raw.isascii() and raw.isdigit()):  # rejects "-1", "+5", "1e3", "abc", "²"
            raise NeonError("invalid Content-Length header", code="invalid_content_length")
        return int(raw)

    def _reject_framing(self) -> bool:
        """Bodies are framed by Content-Length only (NEON-65). Transfer-Encoding (chunked or other)
        or several Content-Length headers would leave body bytes to be parsed as the next request
        on a keep-alive connection (request smuggling behind a proxy): answer and close."""
        te = self.headers.get_all("Transfer-Encoding")
        if te:
            chunked = any("chunked" in v.lower() for v in te)
            self._error(411 if chunked else 501, "unsupported_transfer_encoding",
                        "Transfer-Encoding is not supported; send the body with Content-Length",
                        headers={"Connection": "close"})
        elif len(self.headers.get_all("Content-Length") or []) > 1:
            self._error(400, "invalid_content_length", "multiple Content-Length headers",
                        headers={"Connection": "close"})
        else:
            return False
        self.close_connection = True
        return True

    def _json_body(self) -> dict:
        length = self._content_length()
        if length > self.cfg.max_body_bytes:
            raise NeonError(f"request body larger than {self.cfg.max_body_bytes} bytes", code="body_too_large")
        if length == 0:
            return {}
        self._body_read = True
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise NeonError("request body is not valid JSON", code="invalid_json") from None
        if not isinstance(body, dict):
            raise NeonError("request body must be a JSON object", code="invalid_json")
        return clean_json(body)

    def _bearer(self) -> str:
        header = self.headers.get("Authorization", "")
        return header[7:] if header.startswith("Bearer ") else ""

    def _authorized(self) -> bool:
        """Sets self._identity to 'admin' or the per-actor token name; False if unauthorised."""
        if not self.cfg.token:
            return True
        supplied = self._bearer()
        if hmac.compare_digest(supplied.encode(), self.cfg.token.encode()):
            self._identity, self._is_admin = "admin", True
            return True
        if supplied.startswith(TOKEN_PREFIX):
            self._identity = self.store.authenticate_token(supplied)
        return self._identity is not None

    def _check_browser_safety(self, method: str):
        """CSRF / DNS-rebinding guards (NEON-43).
        Host allow-list (loopback names + NEON_ALLOWED_HOSTS + the host of NEON_PUBLIC_URL, "*" = any)
        → 421: always without NEON_TOKEN; with a token only once NEON_ALLOWED_HOSTS or NEON_PUBLIC_URL
        is set (opt-in, so deployments behind a proxy that forwards a public Host keep working).
        Without NEON_TOKEN a browser page could also
        write through "simple" cross-site requests, so there a foreign Origin → 403 and a write body
        that isn't application/json → 415. With a token those can't happen: browsers never attach
        the bearer token to cross-site requests."""
        allowed = self.cfg.allowed_hosts
        if self.cfg.public_host:  # the host of NEON_PUBLIC_URL is always accepted (NEON-84)
            allowed = (*allowed, self.cfg.public_host)
        if "*" not in allowed and (allowed or not self.cfg.token):
            raw = self.headers.get("Host")
            name = host_name(raw) if raw is not None else None
            if raw is not None and (name is None or (name not in LOOPBACK_HOSTS and name not in allowed)):
                raise MisdirectedRequest(f"host {raw[:100]!r} is not allowed (add it to NEON_ALLOWED_HOSTS)")
        if self.cfg.token:
            return
        origin = self.headers.get("Origin")
        if origin is not None:
            o = urlparse(origin.strip())
            if o.scheme not in ("http", "https") or o.netloc.lower() != (self.headers.get("Host") or "").lower():
                raise Forbidden(f"cross-origin request refused (Origin {origin[:100]!r})")
        if method != "GET" and (self.headers.get("Content-Type") is not None or self._content_length() > 0):
            if self.headers.get_content_type() != "application/json":
                raise UnsupportedMediaType("request body must be sent as Content-Type: application/json")

    def _require_admin(self):
        if self.cfg.token and not self._is_admin:
            raise Forbidden("token management requires the admin token (NEON_TOKEN)")

    def _metrics_authorized(self) -> bool:
        """/metrics is open unless NEON_METRICS_TOKEN is set; then it or NEON_TOKEN is required."""
        if not self.cfg.metrics_token:
            return True
        supplied = self._bearer().encode()
        ok = hmac.compare_digest(supplied, self.cfg.metrics_token.encode())
        if self.cfg.token:
            ok = hmac.compare_digest(supplied, self.cfg.token.encode()) or ok
        return ok

    @property
    def actor(self) -> str:
        claimed = self.headers.get("X-Neon-Actor")
        if self._identity is None:  # auth disabled (no NEON_TOKEN): trust the header as before
            return (claimed or "anonymous")[:100]
        if claimed and claimed != self._identity:
            return f"{self._identity} (via {claimed})"[:100]
        return self._identity

    @property
    def caller(self) -> str:
        """The caller's own name as an assignee: the per-actor token's name; with the admin token or
        no auth, X-Neon-Actor (else `admin` / `anonymous`). Default claim assignee and `me`."""
        if self._identity not in (None, "admin"):
            return self._identity
        claimed = (self.headers.get("X-Neon-Actor") or "").strip()[:200]
        return claimed or self._identity or "anonymous"

    def _filters(self) -> dict:
        """The query string as ticket filters, with `assignee=me` resolved to the caller (NEON-94)."""
        q = dict(self.query)
        if q.get("assignee"):
            q["assignee"] = ",".join(self.caller if v.strip() == "me" else v.strip()
                                     for v in q["assignee"].split(","))
        return q

    def _create(self, status: int, fn, *args, body: dict):
        """Answer a POST that creates something. With an `Idempotency-Key` header (NEON-62) the write
        runs at most once per key and caller within 24h: a retry gets the first response again (same
        status, `Idempotent-Replayed: true`) and creates nothing; the same key with another request
        is 422. The key is scoped to the authenticated identity (token name or admin), else to
        X-Neon-Actor."""
        key = self.headers.get("Idempotency-Key")
        if key is None:
            self._send(status, fn(*args))
            return
        scope = self._identity or (self.headers.get("X-Neon-Actor") or "anonymous")[:100]
        fingerprint = hashlib.sha256(json.dumps(
            {"method": self.command, "path": urlparse(self.path).path.rstrip("/"), "body": body},
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        result, status, replayed = self.store.idempotent(scope, key.strip(), fingerprint, status,
                                                         lambda: fn(*args))
        self._send(status, result, headers={"Idempotent-Replayed": "true" if replayed else "false"})

    def _dispatch(self, method: str):
        start = time.monotonic()
        self._status = 500
        self._body_read = False
        self._identity: str | None = None
        self._is_admin = False
        url = urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if self._reject_framing():
                return
            self._check_browser_safety(method)
            if any("\x00" in k or "\x00" in v for k, v in self.query.items()) or "\x00" in unquote(path):
                raise NeonError("invalid character in URL: NUL byte")  # NEON-64
            for m, pattern, name in ROUTES:
                match = pattern.match(path)
                if match and m == method:
                    if path.startswith("/api/") and not self._authorized() and path not in PUBLIC_API_PATHS:
                        self._error(401, "unauthorized", "missing or invalid bearer token")
                        return
                    if path.startswith("/api/") and store_mod.is_reserved_actor(self.headers.get("X-Neon-Actor")):
                        raise Forbidden("X-Neon-Actor names a reserved integration actor"
                                        f" ({', '.join(store_mod.RESERVED_ACTORS)}); use your own name")
                    if path == "/metrics" and not self._metrics_authorized():
                        self._error(401, "unauthorized", "missing or invalid bearer token")
                        return
                    getattr(self, name)(*(unquote(g) for g in match.groups()))
                    return
            allowed = any(p.match(path) for _, p, _ in ROUTES)
            if allowed:
                self._error(405, "method_not_allowed", "method not allowed")
            else:
                self._error(404, "not_found", "not found")
        except NeonError as e:
            self._send(e.status, {"error": str(e), "code": e.code, **e.details})
        except TimeoutError:  # client stalled mid-body for NEON_REQUEST_TIMEOUT (NEON-42)
            self.close_connection = True
            try:
                self._error(408, "request_timeout", "request timeout", headers={"Connection": "close"})
            except OSError:
                self._status = 408
        except Exception:  # noqa: BLE001
            log.exception("unhandled error on %s %s", method, self.path)
            self._error(500, "internal_error", "internal server error")
        finally:
            if self.headers.get("Content-Length", "0").strip() not in ("", "0") and not self._body_read:
                self.close_connection = True  # unread (or unparseable) body would corrupt the keep-alive stream
            self.store.close()  # one short-lived connection per request thread
            if path not in ("/healthz",):
                actor = self.actor if self._identity else self.headers.get("X-Neon-Actor", "-")
                log.info('%s %s %s %d %.1fms actor=%s', self.client_address[0], method, self.path,
                         self._status, (time.monotonic() - start) * 1000, actor)

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # ------------------------------------------------------------- ops endpoints
    @route("GET", "/healthz")
    def healthz(self):
        self._send(200, {"status": "ok", "version": __version__})

    @route("GET", "/readyz")
    def readyz(self):
        result = health.readiness(self.store, self.cfg)
        self._send(503 if result["status"] == "fail" else 200, result)

    @route("GET", "/version")
    def version(self):
        body = {"name": "neon", "version": __version__}
        if self.cfg.public_url:
            body["public_url"] = self.cfg.public_url
        self._send(200, body)

    @route("GET", "/metrics")
    def metrics(self):
        m = self.store.metrics()
        lines = [
            "# HELP neon_up 1 if the NEON server is running.", "# TYPE neon_up gauge", "neon_up 1",
            "# TYPE neon_uptime_seconds gauge", f"neon_uptime_seconds {int(time.time() - health.STARTED)}",
            "# TYPE neon_projects gauge", f"neon_projects {m['projects']}",
            "# TYPE neon_events_total counter", f"neon_events_total {m['events']}",
            "# HELP neon_tickets Ticket count by project, status and urgency.", "# TYPE neon_tickets gauge",
        ]
        for t in m["tickets"]:
            lines.append(f'neon_tickets{{project="{t["project"]}",status="{t["status"]}",'
                         f'urgency="{t["urgency"]}"}} {t["n"]}')
        try:
            lines += ["# TYPE neon_db_size_bytes gauge", f"neon_db_size_bytes {os.path.getsize(self.cfg.db_path)}"]
        except OSError:
            pass
        if self.webhooks is not None:
            w = self.webhooks.stats()
            lines += ["# HELP neon_webhooks_total Outbound webhook deliveries by result.",
                      "# TYPE neon_webhooks_total counter"]
            lines += [f'neon_webhooks_total{{result="{k}"}} {w[k]}' for k in ("delivered", "failed", "dropped")]
            lines += ["# TYPE neon_webhooks_queued gauge", f"neon_webhooks_queued {w['queued']}"]
        last = last_backup(self.cfg.backup_dir)
        if last:
            from datetime import datetime, timezone
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(last["created_at"])).total_seconds()
            lines += ["# TYPE neon_backup_age_seconds gauge", f"neon_backup_age_seconds {int(age)}"]
        self._send(200, "\n".join(lines) + "\n", "text/plain; version=0.0.4")

    # ------------------------------------------------------------- GitHub webhook (NEON-37)
    @route("POST", "/hooks/github")
    def github_hook(self):
        """GitHub `pull_request` deliveries. No bearer token (GitHub can't send one): instead the route
        is off without NEON_GITHUB_WEBHOOK_SECRET and the raw body's X-Hub-Signature-256 is verified
        before anything is parsed. The body is never logged."""
        secret = self.cfg.github_webhook_secret
        if not secret:
            raise store_mod.NotFound("not found")
        length = self._content_length()
        if length > self.cfg.max_body_bytes:
            raise NeonError(f"request body larger than {self.cfg.max_body_bytes} bytes", code="body_too_large")
        self._body_read = True
        raw = self.rfile.read(length) if length else b""
        if not github.verify_signature(secret, raw, self.headers.get("X-Hub-Signature-256")):
            log.warning("github webhook: missing or invalid X-Hub-Signature-256 from %s", self.client_address[0])
            self._error(401, "invalid_signature", "missing or invalid X-Hub-Signature-256")
            return
        event = (self.headers.get("X-GitHub-Event") or "").strip()
        delivery = (self.headers.get("X-GitHub-Delivery") or "").strip()
        if not github.EVENT_RE.match(event) or not github.DELIVERY_RE.match(delivery):
            raise NeonError("missing or malformed X-GitHub-Event / X-GitHub-Delivery header")
        if event != "pull_request":  # ping (sent when the hook is created) and anything else: acknowledge only
            self._send(200, {"delivery": delivery, "event": event, "ignored": None if event == "ping" else
                             "only pull_request events are handled"})
            return
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise NeonError("request body is not valid JSON (set the webhook's content type to"
                            " application/json)", code="invalid_json") from None
        if not isinstance(payload, dict):
            raise NeonError("request body must be a JSON object", code="invalid_json")
        result = github.handle_pull_request(self.store, clean_json(payload), delivery)
        changed = ",".join(c["key"] for c in result["changed"]) or "nothing"
        log.info("github webhook %s: pull_request %s, changed %s%s", delivery, result["action"], changed,
                 " (replayed)" if result["replayed"] else "")
        self._send(200, result)

    # ------------------------------------------------------------- web UI (static files)
    def _send_static(self, rel: str):
        root = self.cfg.web_dir
        if not root:
            raise store_mod.NotFound("web UI disabled (NEON_WEB_DIR=off)")
        root = os.path.realpath(root)
        full = os.path.realpath(os.path.join(root, rel))
        ext = os.path.splitext(full)[1].lower()
        if (os.path.commonpath([root, full]) != root or ext not in STATIC_TYPES
                or not os.path.isfile(full) or "/." in "/" + rel):
            raise store_mod.NotFound(f"not found: /{rel}")
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", STATIC_TYPES[ext])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")  # revalidate: edits to the UI show up on reload
        self.send_header("Content-Security-Policy", STATIC_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self._status = 200

    @route("GET", "/")
    def web_index(self):
        self._send_static("index.html")

    @route("GET", "/ui/(.+)")
    def web_file(self, rel):
        self._send_static(rel)

    # ------------------------------------------------------------- meta
    @route("GET", "/api/v1/openapi.json")
    def openapi_doc(self):
        """OpenAPI 3.1 description of every route and of the error codes (NEON-82). No token needed."""
        self._send(200, openapi.build(ROUTES, Handler, __version__, self.cfg.public_url))

    @route("GET", "/api/v1/meta")
    def meta(self):
        """Enumerations clients need to build forms and filters, so they never hard-code them."""
        self._send(200, {
            "version": __version__,
            "types": list(store_mod.TYPES), "urgencies": list(store_mod.URGENCIES),
            "urgency_labels": store_mod.URGENCY_LABELS, "statuses": list(store_mod.STATUSES),
            "active_statuses": list(store_mod.ACTIVE_STATUSES), "closed_statuses": list(store_mod.CLOSED_STATUSES),
            "release_statuses": list(store_mod.RELEASE_STATUSES), "link_kinds": list(store_mod.LINK_KINDS),
            "sort_keys": list(store_mod.SORT_KEYS), "attention_kinds": list(store_mod.ATTENTION_KINDS),
            "project_settings": {k: {"default": d, "description": doc}
                                 for k, (d, _norm, doc) in store_mod.SETTINGS.items()},
            "identity": self._identity or "anonymous", "is_admin": bool(self._is_admin or not self.cfg.token),
        })

    @route("GET", "/api/v1/me")
    def me(self):
        """Who the server thinks the caller is (NEON-92): `neon whoami`, a client-setup check."""
        auth = "none" if not self.cfg.token else "admin" if self._is_admin else "token"
        self._send(200, {
            "actor": self.actor, "name": self.caller, "token_name": self._identity if auth == "token" else None,
            "auth": auth, "is_admin": auth != "token", "server_version": __version__,
        })

    # ------------------------------------------------------------- projects
    @route("GET", "/api/v1/projects")
    def projects_list(self):
        self._send(200, self.store.list_projects())

    @route("POST", "/api/v1/projects")
    def projects_create(self):
        body = self._json_body()
        self._create(201, self.store.create_project, body, self.actor, body=body)

    @route("GET", f"/api/v1/projects/{SEG}")
    def project_get(self, slug):
        self._send(200, self.store.get_project(slug))

    @route("PATCH", f"/api/v1/projects/{SEG}")
    def project_update(self, slug):
        self._send(200, self.store.update_project(slug, self._json_body(), self.actor))

    @route("GET", f"/api/v1/projects/{SEG}/summary")
    def project_summary(self, slug):
        self._send(200, self.store.summary(slug, stale_days=self.query.get("stale_days")))

    @route("GET", f"/api/v1/projects/{SEG}/events")
    def project_events(self, slug):
        q = self.query
        self._send(200, self.store.events(slug, since=q.get("since"), after_id=q.get("after_id"),
                                          limit=q.get("limit"), watcher=self._watcher_query()))

    @route("GET", f"/api/v1/projects/{SEG}/suggest-release")
    def project_suggest(self, slug):
        q = self.query
        self._send(200, self.store.suggest_release(
            slug, q.get("urgency"), q.get("type"),
            include_prereleases=q.get("include_prereleases") in ("1", "true", "yes")))

    @route("GET", f"/api/v1/projects/{SEG}/patchnotes")
    def project_patchnotes(self, slug):
        q = self.query
        fmt = q.get("format", "md")
        out = self.store.patchnotes(slug, version=q.get("version"), since=q.get("since"),
                                    include_chores=q.get("include_chores") in ("1", "true", "yes"),
                                    draft=q.get("draft") in ("1", "true", "yes"),
                                    with_resolution=q.get("with_resolution") in ("1", "true", "yes"),
                                    by_reporter=q.get("by_reporter") in ("1", "true", "yes"),
                                    fmt=fmt)
        if fmt == "json":
            self._send(200, out)
        else:
            self._send(200, out, "text/markdown; charset=utf-8")

    # ------------------------------------------------------------- releases
    @route("GET", f"/api/v1/projects/{SEG}/releases")
    def releases_list(self, slug):
        self._send(200, self.store.list_releases(slug, self.query.get("status")))

    @route("POST", f"/api/v1/projects/{SEG}/releases")
    def releases_create(self, slug):
        body = self._json_body()
        self._create(201, self.store.create_release, slug, body, self.actor, body=body)

    @route("PATCH", f"/api/v1/projects/{SEG}/releases/{SEG}")
    def release_update(self, slug, version):
        self._send(200, self.store.update_release(slug, version, self._json_body(), self.actor))

    @route("POST", f"/api/v1/projects/{SEG}/releases/{SEG}/ship")
    def release_ship(self, slug, version):
        self._send(200, self.store.ship_release(slug, version, self._json_body(), self.actor))

    # ------------------------------------------------------------- tickets
    @route("GET", f"/api/v1/projects/{SEG}/tickets")
    def tickets_list(self, slug):
        self._send(200, self.store.list_tickets(slug, self._filters()))

    @route("GET", f"/api/v1/projects/{SEG}/stats")
    def tickets_stats(self, slug):
        self._send(200, self.store.ticket_stats(slug, self._filters()))

    @route("GET", f"/api/v1/projects/{SEG}/triage/stats")
    def triage_stats(self, slug):
        self._send(200, self.store.triage_stats(slug, since=self.query.get("since")))

    @route("GET", f"/api/v1/projects/{SEG}/triage/calibrate")
    def triage_calibrate(self, slug):
        def num(key, cast, default):
            raw = self.query.get(key)
            if raw in (None, ""):
                return default
            try:
                return cast(raw)
            except ValueError:
                raise Invalid(f"'{key}' must be a number (got {raw!r})") from None
        self._send(200, self.store.triage_calibrate(
            slug, since=self.query.get("since"), target=num("target", float, DEFAULT_CALIBRATION_TARGET),
            min_samples=num("min_samples", int, DEFAULT_CALIBRATION_MIN_SAMPLES),
            conservative=self.query.get("conservative") in ("1", "true")))

    @route("GET", f"/api/v1/projects/{SEG}/triage/precedents")
    def triage_precedents(self, slug):
        raw = self.query.get("limit")
        try:
            limit = DEFAULT_PRECEDENTS if raw in (None, "") else int(raw)
        except ValueError:
            raise Invalid(f"'limit' must be an integer (got {raw!r})") from None
        self._send(200, self.store.triage_precedents(slug, limit=limit))

    @route("GET", f"/api/v1/projects/{SEG}/changes")
    def project_changes(self, slug):
        self._send(200, self.store.changes(slug, release=self.query.get("release")))

    @route("POST", f"/api/v1/projects/{SEG}/tickets")
    def tickets_create(self, slug):
        body = self._json_body()
        self._create(201, lambda: self.store.create_ticket(slug, body, self.actor, caller=self.caller), body=body)

    @route("GET", f"/api/v1/projects/{SEG}/tickets/similar")
    def tickets_similar(self, slug):
        q = self.query
        self._send(200, self.store.similar_tickets(slug, q.get("text"), status=q.get("status"), limit=q.get("limit")))

    def _if_match(self) -> set[int] | None:
        """Versions named by If-Match; None when absent or `*` (any current ticket matches)."""
        raw = (self.headers.get("If-Match") or "").strip()
        if not raw or raw == "*":
            return None
        versions = set()
        for tag in raw.split(","):
            m = ETAG_RE.match(tag.strip())
            if not m:
                raise PreconditionFailed(f"If-Match {tag.strip()!r} is not a NEON ticket ETag"
                                         " (use the ETag header or the ticket's version, e.g. \"7\")")
            versions.add(int(m.group(1)))
        return versions

    def _conditional(self, fn, key, *args, **kw):
        """Run a ticket write with If-Match; a stale If-Match is 412, a stale expected_version 409."""
        if_match = self._if_match()
        try:
            ticket = fn(key, *args, if_match=if_match, **kw)
        except StaleVersion as e:
            if if_match is None:
                raise
            raise PreconditionFailed(str(e), code="stale_version") from None
        self._send(200, ticket, headers={"ETag": etag(ticket)})

    @route("GET", "/api/v1/tickets")
    def tickets_list_all(self):
        """Tickets across every project (NEON-94): the project list filters, plus `project` (slugs)."""
        self._send(200, self.store.list_tickets(None, self._filters()))

    @route("GET", "/api/v1/events")
    def events_all(self):
        q = self.query
        self._send(200, self.store.events(since=q.get("since"), after_id=q.get("after_id"), limit=q.get("limit"),
                                          watcher=self._watcher_query()))

    @route("GET", f"/api/v1/tickets/{SEG}")
    def ticket_get(self, key):
        ticket = self.store.get_ticket(key)
        self._send(200, ticket, headers={"ETag": etag(ticket)})

    @route("GET", f"/api/v1/tickets/{SEG}/brief")
    def ticket_brief(self, key):
        fmt = self.query.get("format", "md")
        out = self.store.ticket_brief(key, completion_status=self.query.get("completion_status"), fmt=fmt)
        if fmt == "json":
            self._send(200, out)
        else:
            self._send(200, out, "text/markdown; charset=utf-8")

    @route("PATCH", f"/api/v1/tickets/{SEG}")
    def ticket_update(self, key):
        self._conditional(self.store.update_ticket, key, self._json_body(), self.actor, caller=self.caller)

    @route("POST", f"/api/v1/tickets/{SEG}/claim")
    def ticket_claim(self, key):
        body = self._json_body()
        if not body.get("assignee"):  # default: the per-actor token's name, else X-Neon-Actor
            body["assignee"] = self.caller
        self._conditional(self.store.claim_ticket, key, body, self.actor, caller=self.caller)

    @route("POST", f"/api/v1/tickets/{SEG}/unclaim")
    def ticket_unclaim(self, key):
        self._conditional(self.store.unclaim_ticket, key, self._json_body(), self.actor, caller=self.caller)

    @route("POST", f"/api/v1/tickets/{SEG}/comments")
    def ticket_comment(self, key):
        body = self._json_body()
        store_mod.check_fields(body, store_mod.COMMENT_FIELDS, ("body",))
        self._create(201, self.store.add_comment, key, body["body"], self.actor, body=body)

    @route("POST", f"/api/v1/tickets/{SEG}/watch")
    def ticket_watch(self, key):
        """Start watching (NEON-96); `watcher` defaults to the caller, `me` means the caller."""
        self._send(200, self.store.watch_ticket(key, self._me_watcher(self._json_body()), self.actor,
                                                caller=self.caller))

    @route("POST", f"/api/v1/tickets/{SEG}/unwatch")
    def ticket_unwatch(self, key):
        self._send(200, self.store.unwatch_ticket(key, self._me_watcher(self._json_body()), self.actor,
                                                  caller=self.caller))

    def _me_watcher(self, body: dict) -> dict:
        if isinstance(body.get("watcher"), str) and body["watcher"].strip() == "me":
            body["watcher"] = self.caller
        return body

    def _watcher_query(self) -> str | None:
        """`watcher=me|NAME` on the events routes (NEON-96): events on tickets that identity watches."""
        w = (self.query.get("watcher") or "").strip()
        return None if not w else self.caller if w == "me" else w

    @route("POST", f"/api/v1/tickets/{SEG}/links")
    def ticket_link(self, key):
        body = self._json_body()
        self._create(201, self.store.add_link, key, body, self.actor, body=body)

    @route("POST", f"/api/v1/tickets/{SEG}/links/remove")
    def ticket_unlink(self, key):
        self._send(200, self.store.remove_link(key, self._json_body(), self.actor))

    @route("POST", f"/api/v1/tickets/{SEG}/reports")
    def ticket_report(self, key):
        body = self._json_body()
        self._create(201, self.store.add_report, key, body, self.actor, body=body)

    @route("GET", f"/api/v1/tickets/{SEG}/events")
    def ticket_events(self, key):
        q = self.query
        self._send(200, self.store.events(key=key, since=q.get("since"), after_id=q.get("after_id"),
                                          limit=q.get("limit")))

    # ------------------------------------------------------------- feedback inbox (NEON-30)
    @route("POST", f"/api/v1/projects/{SEG}/inbox")
    def inbox_add(self, slug):
        item, created = self.store.add_inbox_item(slug, self._json_body(), self.actor)
        self._send(201 if created else 200, {**item, "created": created})

    @route("GET", f"/api/v1/projects/{SEG}/inbox")
    def inbox_list(self, slug):
        q = self.query
        self._send(200, self.store.list_inbox(slug, status=q.get("status"), limit=q.get("limit"),
                                              sort=q.get("sort"), after_id=q.get("after_id")))

    @route("GET", f"/api/v1/projects/{SEG}/inbox/counts")
    def inbox_counts(self, slug):
        self._send(200, self.store.inbox_counts(slug))

    @route("GET", f"/api/v1/projects/{SEG}/inbox/{SEG}")
    def inbox_get(self, slug, item_id):
        self._send(200, self.store.get_inbox_item(slug, item_id))

    @route("POST", f"/api/v1/projects/{SEG}/inbox/{SEG}/resolve")
    def inbox_resolve(self, slug, item_id):
        self._send(200, self.store.resolve_inbox_item(slug, item_id, self._json_body(), self.actor))

    # ------------------------------------------------------------- api tokens (admin only)
    @route("GET", "/api/v1/tokens")
    def tokens_list(self):
        self._require_admin()
        self._send(200, self.store.list_tokens())

    @route("POST", "/api/v1/tokens")
    def tokens_create(self):
        self._require_admin()
        self._send(201, self.store.create_token(self._json_body(), self.actor))

    @route("POST", f"/api/v1/tokens/{SEG}/revoke")
    def token_revoke(self, name):
        self._require_admin()
        store_mod.check_fields(self._json_body(), ())  # NEON-66: no fields; anything sent is a mistake
        self._send(200, self.store.revoke_token(name, self.actor))

    @route("POST", f"/api/v1/tokens/{SEG}/rotate")
    def token_rotate(self, name):
        self._require_admin()
        store_mod.check_fields(self._json_body(), ())
        self._send(200, self.store.rotate_token(name, self.actor))


class Server(ThreadingHTTPServer):
    """One thread per connection, at most `max_connections` at a time (NEON-42). Connections over
    the cap get an immediate 503 and are closed, so the accept loop never blocks; together with
    Handler.timeout (NEON_REQUEST_TIMEOUT) idle or half-sent requests can't pin threads forever."""
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    webhooks: WebhookDispatcher | None = None
    _BUSY_BODY = b'{"error": "too many connections", "code": "server_busy"}\n'
    BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
            b"Content-Length: %d\r\nRetry-After: 1\r\nConnection: close\r\n\r\n%s" % (len(_BUSY_BODY), _BUSY_BODY))

    def __init__(self, address, handler, max_connections: int = 64):
        self.max_connections = max_connections
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            log.warning("connection limit (%d) reached, rejecting %s", self.max_connections, client_address[0])
            try:
                request.settimeout(1)
                request.sendall(self.BUSY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_server(cfg: Config, store: Store | None = None, webhooks: WebhookDispatcher | None = None) -> Server:
    """Bind the server. With NEON_WEBHOOK_URLS, _WATCH_URLS or _SHIPPED_URLS set (or `webhooks` given) a
    started dispatcher is registered as a store listener and exposed as `server.webhooks`."""
    store = store or Store(cfg.db_path)
    if webhooks is None and (cfg.webhook_urls or cfg.webhook_watch_urls or cfg.webhook_shipped_urls):
        webhooks = WebhookDispatcher(cfg.webhook_urls, cfg.webhook_min_urgency, cfg.webhook_timeout,
                                     watch_urls=cfg.webhook_watch_urls,
                                     shipped_urls=cfg.webhook_shipped_urls)
    if webhooks is not None:
        store.add_listener(webhooks.start())
    handler = type("BoundHandler", (Handler,), {"store": store, "cfg": cfg, "webhooks": webhooks,
                                                "timeout": cfg.request_timeout})
    server = Server((cfg.host, cfg.port), handler, cfg.max_connections)
    server.webhooks = webhooks
    return server


# ----------------------------------------------------------------- systemd integration
def sd_notify(message: str) -> bool:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(message.encode())
        return True
    except OSError:
        return False


def _watchdog(store: Store, cfg: Config, stop: threading.Event):
    """Ping systemd's watchdog only while the DB answers; a wedged process gets restarted."""
    usec = int(os.environ.get("WATCHDOG_USEC", "0"))
    if not usec:
        return
    interval = usec / 1_000_000 / 2
    while not stop.wait(interval):
        if health.readiness(store, cfg)["checks"]["database"]["status"] == "ok":
            sd_notify("WATCHDOG=1")
        else:
            log.error("watchdog: database check failing, withholding ping")


def main() -> int:
    logging.basicConfig(level=os.environ.get("NEON_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout)
    try:
        cfg = Config.from_env()
    except ValueError as e:
        log.error("invalid configuration: %s", e)
        return 2
    refusal = cfg.bind_error()
    if refusal:
        log.error("%s", refusal)
        return 2
    if not is_loopback_host(cfg.host):
        log.warning("NEON_ALLOW_INSECURE_HTTP is set: serving plain HTTP on %s", cfg.host or "0.0.0.0")
    if not cfg.token:
        log.warning("NEON_TOKEN is not set: API is unauthenticated (localhost only)")
    store = Store(cfg.db_path)
    for name in store.reserved_tokens():  # NEON-37: tokens created before their name was reserved
        log.warning("per-actor token %r has a reserved name: it writes under an integration's actor name;"
                    " revoke it (neon token revoke %s) and create one with another name", name, name)
    httpd = make_server(cfg, store)
    stop = threading.Event()

    def shutdown(signum, _frame):
        log.info("signal %s received, shutting down", signum)
        sd_notify("STOPPING=1")
        stop.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    threading.Thread(target=_watchdog, args=(store, cfg, stop), daemon=True, name="watchdog").start()
    log.info("neon %s listening on http://%s:%d db=%s", __version__, cfg.host, httpd.server_address[1], cfg.db_path)
    if cfg.public_url:
        log.info("public URL %s (web UI %s/)", cfg.public_url, cfg.public_url)
    if httpd.webhooks:
        log.info("webhooks enabled: %d URL(s), min urgency %s", len(cfg.webhook_urls), cfg.webhook_min_urgency)
    sd_notify("READY=1")
    httpd.serve_forever(poll_interval=0.5)
    httpd.server_close()
    if httpd.webhooks:
        httpd.webhooks.stop(timeout=cfg.webhook_timeout)
    log.info("bye")
    return 0


if __name__ == "__main__":
    sys.exit(main())
