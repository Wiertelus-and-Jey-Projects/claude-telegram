#!/usr/bin/env bash
# Install claude-telegram as a systemd service that starts after the local Telegram Bot API server.
#   ./setup.sh              install / update (idempotent)
#   ./setup.sh --uninstall  remove the service
# Env overrides: SERVICE (unit name), BOT_API_COMPOSE (compose file of the telegram-bot-api container)
set -euo pipefail

SERVICE="${SERVICE:-claude-telegram}"
BOT_API_COMPOSE="${BOT_API_COMPOSE:-/path/to/telegram-bot-api/compose.yaml}"
DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
RUN_USER="$(id -un)"
UNIT="/etc/systemd/system/$SERVICE.service"
cd "$DIR"

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == "--uninstall" ]]; then
  sudo systemctl disable --now "$SERVICE" 2>/dev/null || true
  sudo rm -f "$UNIT" && sudo systemctl daemon-reload
  say "Removed $SERVICE (config.toml and data/ kept)"; exit 0
fi

[[ $EUID -eq 0 ]] && die "Run as the user the bot should run as (it uses that user's Claude Code login), not root."

# --- dependencies ---------------------------------------------------------
command -v uv >/dev/null     || die "uv is missing (pacman -S uv)"
command -v claude >/dev/null || die "Claude Code is missing (claude must be on PATH)"
[[ -f "$HOME/.claude/.credentials.json" ]] || warn "No Claude Code login found - run 'claude' once and log in."

# --- config (the only place the token lives) ------------------------------
if [[ ! -f config.toml ]]; then
  say "Creating config.toml"
  read -rsp "Bot token from @BotFather: " TOKEN; echo
  [[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || die "That doesn't look like a bot token"
  read -rp "Your Telegram user id (owner): " OWNER
  [[ "$OWNER" =~ ^[0-9]+$ ]] || die "User id must be a number"
  umask 077
  TOKEN="$TOKEN" OWNER="$OWNER" python3 - <<'EOF'
import os, re
s = open("config.example.toml").read()
s = s.replace('token = ""', 'token = "%s"' % os.environ["TOKEN"], 1)
s = re.sub(r"^owners = \[\]", "owners = [%s]" % os.environ["OWNER"], s, count=1, flags=re.M)
open("config.toml", "w").write(s)
EOF
  umask 022
fi
chmod 600 config.toml
API_URL="$(python3 -c 'import tomllib;print(tomllib.load(open("config.toml","rb")).get("telegram",{}).get("api_url","http://localhost:8081"))')"

# --- python env -------------------------------------------------------------
say "Installing Python environment (uv sync)"
uv sync --quiet --no-dev

# --- local Bot API server ---------------------------------------------------
if [[ "$API_URL" != *api.telegram.org* ]]; then
  if ! .venv/bin/python -m ctg --wait-api 2 2>/dev/null; then
    if [[ -f "$BOT_API_COMPOSE" ]]; then
      say "Bot API not reachable, starting it from $BOT_API_COMPOSE"
      docker compose -f "$BOT_API_COMPOSE" up -d telegram-bot-api
    fi
    .venv/bin/python -m ctg --wait-api 60 || die "Telegram Bot API at $API_URL is not reachable"
  fi
  say "Bot API at $API_URL is up"
  # A bot must log out of the cloud Bot API once before a local server reliably gets its updates.
  if [[ ! -f data/.cloud-logged-out ]]; then
    mkdir -p data
    if python3 - <<'EOF'
import json, tomllib, urllib.request, urllib.error
t = tomllib.load(open("config.toml", "rb"))["telegram"]["token"]
try:
    r = json.load(urllib.request.urlopen(f"https://api.telegram.org/bot{t}/logOut", timeout=15))
except urllib.error.HTTPError as e:
    r = json.load(e)
ok = r.get("ok") or "Logged out" in r.get("description", "")
print("cloud logOut:", "ok" if ok else r.get("description"))
raise SystemExit(0 if ok else 1)
EOF
    then touch data/.cloud-logged-out; fi
  fi
fi

# --- systemd unit: ordered after docker + the API being reachable
say "Installing $UNIT (needs sudo)"
sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=Claude Code Telegram bridge
After=network-online.target docker.service
Wants=network-online.target docker.service

[Service]
User=$RUN_USER
Group=$(id -gn)
WorkingDirectory=$DIR
Environment=HOME=$HOME
Environment=PATH=$(dirname "$(command -v claude)"):/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
# wait until the telegram-bot-api container answers
ExecStartPre=$DIR/.venv/bin/python -m ctg --wait-api 180
ExecStart=$DIR/.venv/bin/python -m ctg
Restart=always
RestartSec=15s
KillMode=mixed
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
# a manually started instance would fight the service over getUpdates
pkill -u "$RUN_USER" -f "$DIR/.venv/bin/python -m ctg$" 2>/dev/null || true
sudo systemctl enable "$SERVICE" >/dev/null 2>&1
sudo systemctl restart "$SERVICE"
sleep 3
systemctl --no-pager --lines=15 status "$SERVICE" || true
say "Done. Logs: journalctl -u $SERVICE -f"
