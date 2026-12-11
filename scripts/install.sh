#!/usr/bin/env bash
# Install or upgrade NEON on this host (idempotent). Run from the repo root:
#   sudo ./scripts/install.sh
# - code       -> /opt/neon            (CLI symlinked to /usr/local/bin/neon)
# - database   -> /var/lib/neon/neon.db
# - backups    -> /var/backups/neon     (every 6h via neon-backup.timer)
# - config     -> /etc/neon/neon.env    (token generated once, never overwritten)
# - client cfg -> ~$SUDO_USER/.config/neon/config.json (per-actor token named after the user,
#                 NEON_CLIENT_TOKEN_NAME overrides; the admin token is never copied there)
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
  # NEON-39: the client config (also read by the Claude skills) gets a per-actor token, never the
  # admin token. The admin token stays in /etc/neon/neon.env; use it for token management with
  #   sudo bash -c 'set -a; . /etc/neon/neon.env; neon token list'
  NEON_URL="http://127.0.0.1:${NEON_PORT}" CFG="$CFG_DIR/config.json" TARGET_USER="$TARGET_USER" \
    TOKEN_NAME="${NEON_CLIENT_TOKEN_NAME:-}" python3 - <<'PY'
import json, os, re, urllib.error, urllib.request

path, url, admin = os.environ["CFG"], os.environ["NEON_URL"], os.environ["NEON_TOKEN"]
try:
    cfg = json.load(open(path))
except Exception:
    cfg = {}
name = os.environ["TOKEN_NAME"] or re.sub(r"[^a-z0-9._-]", "-", os.environ["TARGET_USER"].lower())[:40]
if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,39}", name) or name in ("admin", "anonymous"):
    name = "client"


def admin_post(route, body):
    req = urllib.request.Request(url + route, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {admin}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def token_works(tok):
    req = urllib.request.Request(url + "/api/v1/projects", headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True
    except urllib.error.HTTPError:
        return False


current = cfg.get("token")
if current and current != admin and current.startswith("neon_") and token_works(current):
    print("    client config already holds a per-actor token; kept")
else:
    if current == admin:
        print("    replacing the admin token in the client config with a per-actor token")
    try:
        issued = admin_post("/api/v1/tokens", {"name": name})
        print(f"    created per-actor token '{name}' for the client config")
    except urllib.error.HTTPError as e:
        if e.code != 409:
            raise
        issued = admin_post(f"/api/v1/tokens/{name}/rotate", {})  # secret unknown here: issue a new one
        print(f"    token '{name}' already existed; rotated it for the client config")
    cfg["token"] = issued["token"]
cfg["url"] = url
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
