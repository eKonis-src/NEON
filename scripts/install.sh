#!/usr/bin/env bash
# Install or upgrade NEON on this host (idempotent). Run from the repo root:
#   sudo ./scripts/install.sh
# - code       -> /opt/neon            (CLI symlinked to /usr/local/bin/neon)
# - database   -> /var/lib/neon/neon.db
# - backups    -> /var/backups/neon     (every 6h via neon-backup.timer)
# - config     -> /etc/neon/neon.env    (token generated once, never overwritten)
# - client cfg -> ~$SUDO_USER/.config/neon/config.json
# - skills     -> ~$SUDO_USER/.claude/skills/neon-*
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
TARGET_USER="${SUDO_USER:-${NEON_CLIENT_USER:-root}}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
PREFIX=/opt/neon

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "python >= 3.10 required" >&2; exit 1; }

echo "==> user and directories"
id neon &>/dev/null || useradd --system --home-dir /var/lib/neon --shell /usr/sbin/nologin neon
install -d -o neon -g neon -m 0750 /var/lib/neon /var/backups/neon
install -d -o root -g neon -m 0750 /etc/neon

echo "==> code -> $PREFIX"
STAGE="$(mktemp -d /opt/.neon-stage.XXXX)"
cp -r "$REPO/neon" "$REPO/bin" "$REPO/skills" "$REPO/README.md" "$STAGE/"
find "$STAGE" -name '__pycache__' -prune -exec rm -rf {} +
chmod -R a+rX "$STAGE"
rm -rf "$PREFIX.old"; [[ -d $PREFIX ]] && mv "$PREFIX" "$PREFIX.old"
mv "$STAGE" "$PREFIX"
ln -sfn "$PREFIX/bin/neon" /usr/local/bin/neon

echo "==> config"
if [[ ! -f /etc/neon/neon.env ]]; then
  TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed "s|^NEON_TOKEN=.*|NEON_TOKEN=$TOKEN|" "$REPO/deploy/neon.env.example" > /etc/neon/neon.env
  echo "    generated new API token"
fi
chown root:neon /etc/neon/neon.env; chmod 0640 /etc/neon/neon.env
# runtime config, not in the repo
set -a
# shellcheck disable=SC1091
. /etc/neon/neon.env
set +a

echo "==> systemd units"
install -m 0644 "$REPO"/deploy/systemd/*.service "$REPO"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --quiet neon.service neon-backup.timer neon-health.timer
systemctl restart neon.service
systemctl start neon-backup.timer neon-health.timer

echo "==> waiting for liveness"
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:${NEON_PORT}/healthz" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:${NEON_PORT}/healthz" >/dev/null || { journalctl -u neon -n 50 --no-pager; exit 1; }

echo "==> initial backup"
systemctl start neon-backup.service

if [[ -n "$TARGET_HOME" && "$TARGET_USER" != root ]]; then
  echo "==> client config + Claude skills for $TARGET_USER"
  CFG_DIR="$TARGET_HOME/.config/neon"
  install -d -o "$TARGET_USER" -g "$TARGET_USER" -m 0700 "$CFG_DIR"
  NEON_URL="http://127.0.0.1:${NEON_PORT}" CFG="$CFG_DIR/config.json" python3 - <<'PY'
import json, os
path = os.environ["CFG"]
try:
    cfg = json.load(open(path))
except Exception:
    cfg = {}
cfg.update({"url": os.environ["NEON_URL"], "token": os.environ["NEON_TOKEN"]})
cfg.setdefault("default_project", "neon")
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
PY
  chown "$TARGET_USER:$TARGET_USER" "$CFG_DIR/config.json"; chmod 0600 "$CFG_DIR/config.json"
  install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.claude/skills"
  for s in "$REPO"/skills/*/; do
    name="$(basename "$s")"
    rm -rf "$TARGET_HOME/.claude/skills/$name"
    cp -r "$s" "$TARGET_HOME/.claude/skills/$name"
    chown -R "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.claude/skills/$name"
  done
fi

echo "==> done"
sudo -u "$TARGET_USER" /usr/local/bin/neon health || true
