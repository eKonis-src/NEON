"""NEON HTTP API (stdlib only).

    python3 -m neon.server

Unauthenticated: GET /healthz, /readyz, /metrics, /version
Everything under /api/v1 requires `Authorization: Bearer $NEON_TOKEN`.
The acting user/agent is taken from the `X-Neon-Actor` header and recorded in the audit log.
"""
from __future__ import annotations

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

from . import __version__, health
from .backup import last_backup
from .config import Config
from .store import NeonError, Store
from .webhooks import WebhookDispatcher

log = logging.getLogger("neon")

SEG = r"([^/]+)"
ROUTES: list[tuple[str, re.Pattern, str]] = []


def route(method: str, pattern: str):
    def deco(fn):
        ROUTES.append((method, re.compile(f"^{pattern}$"), fn.__name__))
        return fn
    return deco


class Handler(BaseHTTPRequestHandler):
    server_version = f"neon/{__version__}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    store: Store
    cfg: Config
    webhooks: WebhookDispatcher | None = None

    # ------------------------------------------------------------- plumbing
    def log_message(self, fmt, *args):  # silence default stderr logging; we log in _dispatch
        pass

    def _send(self, status: int, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False, indent=None).encode()
        else:
            data = str(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self._status = status

    def _json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > self.cfg.max_body_bytes:
            raise NeonError(f"request body larger than {self.cfg.max_body_bytes} bytes")
        if length == 0:
            return {}
        self._body_read = True
        try:
            body = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeDecodeError):
            raise NeonError("request body is not valid JSON") from None
        if not isinstance(body, dict):
            raise NeonError("request body must be a JSON object")
        return body

    def _authorized(self) -> bool:
        if not self.cfg.token:
            return True
        header = self.headers.get("Authorization", "")
        supplied = header[7:] if header.startswith("Bearer ") else ""
        return hmac.compare_digest(supplied.encode(), self.cfg.token.encode())

    @property
    def actor(self) -> str:
        return (self.headers.get("X-Neon-Actor") or "anonymous")[:100]

    def _dispatch(self, method: str):
        start = time.monotonic()
        self._status = 500
        self._body_read = False
        url = urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            for m, pattern, name in ROUTES:
                match = pattern.match(path)
                if match and m == method:
                    if path.startswith("/api/") and not self._authorized():
                        self._send(401, {"error": "missing or invalid bearer token"})
                        return
                    getattr(self, name)(*(unquote(g) for g in match.groups()))
                    return
            allowed = any(p.match(path) for _, p, _ in ROUTES)
            self._send(405 if allowed else 404, {"error": "method not allowed" if allowed else "not found"})
        except NeonError as e:
            self._send(e.status, {"error": str(e)})
        except Exception:  # noqa: BLE001
            log.exception("unhandled error on %s %s", method, self.path)
            self._send(500, {"error": "internal server error"})
        finally:
            if int(self.headers.get("Content-Length") or 0) and not self._body_read:
                self.close_connection = True  # unread body would corrupt the keep-alive stream
            self.store.close()  # one short-lived connection per request thread
            if path not in ("/healthz",):
                log.info('%s %s %s %d %.1fms actor=%s', self.client_address[0], method, self.path,
                         self._status, (time.monotonic() - start) * 1000, self.headers.get("X-Neon-Actor", "-"))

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
        self._send(200, {"name": "neon", "version": __version__})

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

    # ------------------------------------------------------------- projects
    @route("GET", "/api/v1/projects")
    def projects_list(self):
        self._send(200, self.store.list_projects())

    @route("POST", "/api/v1/projects")
    def projects_create(self):
        self._send(201, self.store.create_project(self._json_body(), self.actor))

    @route("GET", f"/api/v1/projects/{SEG}")
    def project_get(self, slug):
        self._send(200, self.store.get_project(slug))

    @route("PATCH", f"/api/v1/projects/{SEG}")
    def project_update(self, slug):
        self._send(200, self.store.update_project(slug, self._json_body(), self.actor))

    @route("GET", f"/api/v1/projects/{SEG}/summary")
    def project_summary(self, slug):
        self._send(200, self.store.summary(slug))

    @route("GET", f"/api/v1/projects/{SEG}/events")
    def project_events(self, slug):
        q = self.query
        self._send(200, self.store.events(slug, since=q.get("since"), limit=q.get("limit")))

    @route("GET", f"/api/v1/projects/{SEG}/suggest-release")
    def project_suggest(self, slug):
        self._send(200, self.store.suggest_release(slug, self.query.get("urgency"), self.query.get("type")))

    @route("GET", f"/api/v1/projects/{SEG}/patchnotes")
    def project_patchnotes(self, slug):
        q = self.query
        fmt = q.get("format", "md")
        out = self.store.patchnotes(slug, version=q.get("version"), since=q.get("since"),
                                    include_chores=q.get("include_chores") in ("1", "true", "yes"),
                                    draft=q.get("draft") in ("1", "true", "yes"), fmt=fmt)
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
        self._send(201, self.store.create_release(slug, self._json_body(), self.actor))

    @route("PATCH", f"/api/v1/projects/{SEG}/releases/{SEG}")
    def release_update(self, slug, version):
        self._send(200, self.store.update_release(slug, version, self._json_body(), self.actor))

    @route("POST", f"/api/v1/projects/{SEG}/releases/{SEG}/ship")
    def release_ship(self, slug, version):
        self._send(200, self.store.ship_release(slug, version, self._json_body(), self.actor))

    # ------------------------------------------------------------- tickets
    @route("GET", f"/api/v1/projects/{SEG}/tickets")
    def tickets_list(self, slug):
        self._send(200, self.store.list_tickets(slug, self.query))

    @route("POST", f"/api/v1/projects/{SEG}/tickets")
    def tickets_create(self, slug):
        self._send(201, self.store.create_ticket(slug, self._json_body(), self.actor))

    @route("GET", f"/api/v1/tickets/{SEG}")
    def ticket_get(self, key):
        self._send(200, self.store.get_ticket(key))

    @route("PATCH", f"/api/v1/tickets/{SEG}")
    def ticket_update(self, key):
        self._send(200, self.store.update_ticket(key, self._json_body(), self.actor))

    @route("POST", f"/api/v1/tickets/{SEG}/comments")
    def ticket_comment(self, key):
        self._send(201, self.store.add_comment(key, self._json_body().get("body"), self.actor))

    @route("GET", f"/api/v1/tickets/{SEG}/events")
    def ticket_events(self, key):
        self._send(200, self.store.events(key=key, since=self.query.get("since"), limit=self.query.get("limit")))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    webhooks: WebhookDispatcher | None = None


def make_server(cfg: Config, store: Store | None = None, webhooks: WebhookDispatcher | None = None) -> Server:
    """Bind the server. With NEON_WEBHOOK_URLS set (or `webhooks` given) a started dispatcher is
    registered as a store listener and exposed as `server.webhooks`."""
    store = store or Store(cfg.db_path)
    if webhooks is None and cfg.webhook_urls:
        webhooks = WebhookDispatcher(cfg.webhook_urls, cfg.webhook_min_urgency, cfg.webhook_timeout)
    if webhooks is not None:
        store.add_listener(webhooks.start())
    handler = type("BoundHandler", (Handler,), {"store": store, "cfg": cfg, "webhooks": webhooks})
    server = Server((cfg.host, cfg.port), handler)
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
    if not cfg.token and cfg.host not in ("127.0.0.1", "localhost", "::1"):
        log.error("refusing to listen on %s without NEON_TOKEN set", cfg.host)
        return 2
    if not cfg.token:
        log.warning("NEON_TOKEN is not set: API is unauthenticated (localhost only)")
    store = Store(cfg.db_path)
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
