"""Runtime configuration, read from environment variables (see deploy/neon.env.example)."""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from urllib.parse import urlparse

WEBHOOK_URGENCIES = ("P0", "P1", "P2", "P3")
DEFAULT_WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


def parse_web_dir(raw: str | None) -> str | None:
    """NEON_WEB_DIR: directory of the web UI (default: the bundled neon/web); 'off' disables it."""
    if raw is None or raw.strip() == "":
        return DEFAULT_WEB_DIR
    if raw.strip().lower() in ("off", "0", "false", "no"):
        return None
    return os.path.abspath(raw.strip())


TRUTHY = ("1", "true", "yes", "on")


def is_loopback_host(host: str | None) -> bool:
    """localhost, *.localhost, 127.0.0.0/8 and ::1. An empty host (bind all interfaces) is not loopback."""
    host = (host or "").strip().strip("[]").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_flag(raw: str | None) -> bool:
    return (raw or "").strip().lower() in TRUTHY


def parse_public_url(raw: str | None, allow_insecure_http: bool = False) -> str | None:
    """NEON-84: NEON_PUBLIC_URL, the address people and agents use to reach this server, e.g.
    https://neon.example.com (a reverse proxy with TLS, or Tailscale HTTPS). Used for printed links.
    https is required unless the host is loopback (an SSH tunnel) or NEON_ALLOW_INSECURE_HTTP is set.
    Returned without a trailing slash."""
    url = (raw or "").strip()
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"NEON_PUBLIC_URL: not an http(s) URL: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("NEON_PUBLIC_URL must not contain credentials")
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(f"NEON_PUBLIC_URL must be scheme://host[:port] only, NEON is served at / (got {url!r})")
    try:
        parsed.port  # noqa: B018 - raises on a bad port
    except ValueError:
        raise ValueError(f"NEON_PUBLIC_URL: bad port in {url!r}") from None
    if parsed.scheme == "http" and not is_loopback_host(parsed.hostname) and not allow_insecure_http:
        raise ValueError(f"NEON_PUBLIC_URL must use https:// (got {url!r}): tokens would travel in clear text."
                         " Put NEON behind a TLS reverse proxy or Tailscale HTTPS, or set"
                         " NEON_ALLOW_INSECURE_HTTP=1 to force it")
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def parse_webhook_urls(raw: str | None) -> tuple[str, ...]:
    """Comma-separated list of http(s) URLs; empty means webhooks are disabled."""
    urls = []
    for part in (raw or "").split(","):
        url = part.strip()
        if not url:
            continue
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"NEON_WEBHOOK_URLS: not an http(s) URL: {url!r}")
        urls.append(url)
    return tuple(urls)


def parse_webhook_min_urgency(raw: str | None) -> str:
    value = (raw or "P1").strip().upper()
    if value not in WEBHOOK_URGENCIES:
        raise ValueError(f"NEON_WEBHOOK_MIN_URGENCY must be one of {', '.join(WEBHOOK_URGENCIES)} (got {raw!r})")
    return value


def parse_webhook_timeout(raw: str | None) -> float:
    try:
        value = float(raw or "5")
    except ValueError:
        raise ValueError(f"NEON_WEBHOOK_TIMEOUT must be a number of seconds (got {raw!r})") from None
    if value <= 0:
        raise ValueError("NEON_WEBHOOK_TIMEOUT must be positive")
    return value


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    db_path: str
    token: str | None
    backup_dir: str
    backup_max_age_hours: float
    min_free_mb: int
    max_body_bytes: int
    metrics_token: str | None = None  # if set, GET /metrics needs it (or NEON_TOKEN)
    webhook_urls: tuple[str, ...] = ()
    webhook_min_urgency: str = "P1"
    webhook_timeout: float = 5.0
    web_dir: str | None = DEFAULT_WEB_DIR  # web UI served at / (None: disabled)
    public_url: str | None = None  # NEON_PUBLIC_URL: https://host the outside world uses (printed links)
    allow_insecure_http: bool = False  # NEON_ALLOW_INSECURE_HTTP: permit plain HTTP off loopback

    @property
    def public_host(self) -> str | None:
        """Host name of NEON_PUBLIC_URL (lowercase, no port). A Host header allow-list (NEON-43,
        NEON_ALLOWED_HOSTS) should always accept it."""
        return urlparse(self.public_url).hostname if self.public_url else None

    def bind_error(self) -> str | None:
        """Why the server must not start on this bind address, or None. Plain HTTP on a non-loopback
        interface would put bearer tokens on the wire unencrypted."""
        if is_loopback_host(self.host):
            return None
        if not self.token:
            return f"refusing to listen on {self.host or '0.0.0.0'} without NEON_TOKEN set"
        if not self.allow_insecure_http:
            return (f"refusing to listen on {self.host or '0.0.0.0'} over plain HTTP: keep NEON_HOST=127.0.0.1 and"
                    " put a TLS reverse proxy (deploy/caddy/Caddyfile) or Tailscale HTTPS in front, or set"
                    " NEON_ALLOW_INSECURE_HTTP=1 if something else encrypts the traffic")
        return None

    @classmethod
    def from_env(cls, env=os.environ, *, webhooks: bool = True) -> "Config":
        """webhooks=False skips (and never fails on) the server-only NEON_WEBHOOK_* and NEON_PUBLIC_URL
        settings: used by the backup job, which must keep running even if they have a typo."""
        insecure = parse_flag(env.get("NEON_ALLOW_INSECURE_HTTP"))
        return cls(
            host=env.get("NEON_HOST", "127.0.0.1"),
            port=int(env.get("NEON_PORT", "6366")),
            db_path=env.get("NEON_DB", os.path.abspath("data/neon.db")),
            token=env.get("NEON_TOKEN") or None,
            backup_dir=env.get("NEON_BACKUP_DIR", os.path.abspath("data/backups")),
            backup_max_age_hours=float(env.get("NEON_BACKUP_MAX_AGE_HOURS", "13")),
            min_free_mb=int(env.get("NEON_MIN_FREE_MB", "200")),
            max_body_bytes=int(env.get("NEON_MAX_BODY_BYTES", str(1024 * 1024))),
            metrics_token=env.get("NEON_METRICS_TOKEN") or None,
            webhook_urls=parse_webhook_urls(env.get("NEON_WEBHOOK_URLS")) if webhooks else (),
            webhook_min_urgency=parse_webhook_min_urgency(env.get("NEON_WEBHOOK_MIN_URGENCY")) if webhooks else "P1",
            webhook_timeout=parse_webhook_timeout(env.get("NEON_WEBHOOK_TIMEOUT")) if webhooks else 5.0,
            web_dir=parse_web_dir(env.get("NEON_WEB_DIR")),
            public_url=parse_public_url(env.get("NEON_PUBLIC_URL"), insecure) if webhooks else None,
            allow_insecure_http=insecure,
        )
