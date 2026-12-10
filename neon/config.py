"""Runtime configuration, read from environment variables (see deploy/neon.env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass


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

    @classmethod
    def from_env(cls, env=os.environ) -> "Config":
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
        )
