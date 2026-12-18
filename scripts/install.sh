#!/usr/bin/env bash
# Install or upgrade NEON on this host (idempotent). Run from the repo root:
#   sudo ./scripts/install.sh [--public-url https://neon.example.com]
# - code       -> /opt/neon            (CLI symlinked to /usr/local/bin/neon)
# - database   -> /var/lib/neon/neon.db
# - backups    -> /var/backups/neon     (every 6h via neon-backup.timer)
# - config     -> /etc/neon/neon.env    (token generated once, never overwritten)
# - client cfg -> ~$SUDO_USER/.config/neon/config.json (per-actor token named after the user,
#                 NEON_CLIENT_TOKEN_NAME overrides; the admin token is never copied there)
# - skills     -> ~$SUDO_USER/.claude/skills/neon-*
# --public-url URL  (NEON-84) records NEON_PUBLIC_URL in /etc/neon/neon.env (https:// required unless
#                   loopback or NEON_ALLOW_INSECURE_HTTP=1), writes a ready /etc/neon/Caddyfile and
#                   prints the reverse-proxy steps. NEON itself stays on 127.0.0.1; Caddy is not installed.
# --context small|extended  (NEON-102) size of the workflows given to AI clients (Claude skills and
#                   `neon mcp`): extended = full, small = condensed for local / small-context models.
#                   Asked on a terminal when not given; stored as "context" in the client config.
#
# Client only (NEON-85), on any other machine, no sudo, no systemd, no server parts:
#   ./scripts/install.sh --client --url https://neon.example.com --token-file -   (paste the token)
#   [--token-file FILE] [--project SLUG] [--context small|extended] [--prefix ~/.local/share/neon] [--bin-dir ~/.local/bin]
# - CLI        -> ~/.local/share/neon   (symlinked to ~/.local/bin/neon)
# - client cfg -> ~/.config/neon/config.json (0600, written only after the server accepted the token)
# - skills     -> ~/.claude/skills/neon-*
set -euo pipefail

usage() { sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; }
PUBLIC_URL=""
CONTEXT=""
REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
for arg in "$@"; do
  if [[ $arg == --client ]]; then
    [[ $EUID -ne 0 ]] || echo "note: --client installs for root; run it as the user who will use neon" >&2
    command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "python >= 3.10 required" >&2; exit 1; }
    ARGS=()
    for a in "$@"; do [[ $a == --client ]] || ARGS+=("$a"); done
    PYTHONPATH="$REPO" exec python3 -m neon.client_setup "${ARGS[@]}"
  fi
done
while [[ $# -gt 0 ]]; do
  case "$1" in
    --public-url) [[ $# -ge 2 ]] || { echo "--public-url needs a URL" >&2; exit 2; }; PUBLIC_URL="$2"; shift 2 ;;
    --public-url=*) PUBLIC_URL="${1#*=}"; shift ;;
    --context) [[ $# -ge 2 ]] || { echo "--context needs small or extended" >&2; exit 2; }; CONTEXT="$2"; shift 2 ;;
    --context=*) CONTEXT="${1#*=}"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
  esac
done

command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "python >= 3.10 required" >&2; exit 1; }
if [[ -n $PUBLIC_URL ]]; then  # validate before touching anything
  PUBLIC_URL="$(PYTHONPATH="$REPO" python3 -c '
import sys
from neon.config import parse_flag, parse_public_url
try:
    print(parse_public_url(sys.argv[1], parse_flag(sys.argv[2])))
except ValueError as e:
    sys.exit(f"install.sh: {e}")' "$PUBLIC_URL" "${NEON_ALLOW_INSECURE_HTTP:-}")"
fi

case "$CONTEXT" in
  small|extended) ;;
  "") if [[ -t 0 ]]; then CONTEXT="$(PYTHONPATH="$REPO" python3 -c 'from neon.workflows import ask_context; print(ask_context())')"
      else CONTEXT=extended; fi ;;
  *) echo "--context must be small or extended" >&2; exit 2 ;;
esac

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
TARGET_USER="${SUDO_USER:-${NEON_CLIENT_USER:-root}}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
PREFIX=/opt/neon

echo "==> user and directories"
id neon &>/dev/null || useradd --system --home-dir /var/lib/neon --shell /usr/sbin/nologin neon
install -d -o neon -g neon -m 0750 /var/lib/neon /var/backups/neon
install -d -o root -g neon -m 0750 /etc/neon

echo "==> code -> $PREFIX"
STAGE="$(mktemp -d /opt/.neon-stage.XXXX)"
cp -r "$REPO/neon" "$REPO/bin" "$REPO/skills" "$REPO/README.md" "$REPO/docs" "$STAGE/"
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
if [[ -n $PUBLIC_URL ]]; then
  python3 - /etc/neon/neon.env "$PUBLIC_URL" <<'PY'
import re, sys
path, url = sys.argv[1:]
out, done = [], False
for line in open(path).read().splitlines():
    if re.match(r"#?\s*NEON_PUBLIC_URL=", line):
        if not done:
            out.append(f"NEON_PUBLIC_URL={url}")
            done = True
        continue
    out.append(line)
if not done:
    out.append(f"NEON_PUBLIC_URL={url}")
open(path, "w").write("\n".join(out) + "\n")
PY
  echo "    NEON_PUBLIC_URL=$PUBLIC_URL"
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
  echo "==> client config + Claude skills for $TARGET_USER ($CONTEXT context)"
  CFG_DIR="$TARGET_HOME/.config/neon"
  install -d -o "$TARGET_USER" -g "$TARGET_USER" -m 0700 "$CFG_DIR"
  # NEON-39: the client config (also read by the Claude skills) gets a per-actor token, never the
  # admin token. The admin token stays in /etc/neon/neon.env; use it for token management with
  #   sudo bash -c 'set -a; . /etc/neon/neon.env; neon token list'
  NEON_URL="http://127.0.0.1:${NEON_PORT}" CFG="$CFG_DIR/config.json" TARGET_USER="$TARGET_USER" \
    TOKEN_NAME="${NEON_CLIENT_TOKEN_NAME:-}" CONTEXT="$CONTEXT" python3 - <<'PY'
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
cfg["context"] = os.environ["CONTEXT"]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
PY
  chown "$TARGET_USER:$TARGET_USER" "$CFG_DIR/config.json"; chmod 0600 "$CFG_DIR/config.json"
  install -d -o "$TARGET_USER" -g "$TARGET_USER" "$TARGET_HOME/.claude/skills"
  PYTHONPATH="$REPO" python3 -m neon.workflows install-skills "$TARGET_HOME/.claude/skills" --context "$CONTEXT" >/dev/null
  for s in "$REPO"/skills/*/; do
    chown -R "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/.claude/skills/$(basename "$s")"
  done
fi

if [[ -n ${NEON_PUBLIC_URL:-} ]]; then
  SITE="${NEON_PUBLIC_URL#*://}"
  echo "==> remote access via $NEON_PUBLIC_URL"
  if [[ $NEON_PUBLIC_URL == https://* ]]; then
    sed "s|^neon\.example\.com {|$SITE {|" "$REPO/deploy/caddy/Caddyfile" > /etc/neon/Caddyfile
    chmod 0644 /etc/neon/Caddyfile
    cat <<EOF
    NEON listens on 127.0.0.1:${NEON_PORT} only. Put a TLS reverse proxy in front (not installed here):
      1. DNS: point ${SITE%%:*} at this server and open ports 80 and 443
      2. install Caddy (https://caddyserver.com/docs/install), e.g. sudo apt install caddy
      3. sudo install -m 0644 /etc/neon/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy
      4. check from another machine: curl -fsS $NEON_PUBLIC_URL/healthz
    Tailscale instead of Caddy: sudo tailscale serve --bg ${NEON_PORT}
    (then use https://<machine>.<tailnet>.ts.net as --public-url). Details: docs/DOCUMENTATION.md "Remote access".
EOF
  fi
fi

echo "==> done"
echo "    web UI: ${NEON_PUBLIC_URL:-http://127.0.0.1:${NEON_PORT}}/  (neon ui prints a signed-in link)"
sudo -u "$TARGET_USER" /usr/local/bin/neon health || true
