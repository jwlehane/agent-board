#!/usr/bin/env bash
# tunnel.sh: put the board on a public HTTPS address with Cloudflare Tunnel, then
# check that address from outside, the way Claude on the web or a phone reaches it.
#
# Usage:
#   bash scripts/tunnel.sh setup --hostname board.example.com [--port 8731] [--name agent-board]
#                                [--overwrite-dns] [--no-service] [--no-start] [--no-board-update] [--no-check]
#   bash scripts/tunnel.sh run   [--name agent-board]        # run the tunnel in this terminal
#   bash scripts/tunnel.sh check [https://board.example.com] # check from outside; exits 1 if not ready
#
# setup, step by step (a step already done is skipped, so running it again is safe):
#   1. cloudflared tunnel login        (once; opens a browser to pick your Cloudflare domain)
#   2. cloudflared tunnel create NAME  (credentials saved 0600 next to the config)
#   3. cloudflared tunnel route dns NAME HOSTNAME
#   4. writes NAME.yml: HOSTNAME -> http://127.0.0.1:PORT, anything else gets a 404
#   5. installs and starts agent-board-tunnel.service (a user unit, or a system unit as root)
#   6. tells the board its public address (desk.env, or the user service) and restarts it
#   7. checks the address from outside until it passes (up to 75s while DNS settles)
#
# Needs cloudflared and a domain on Cloudflare. Files go in ~/.cloudflared, or /etc/cloudflared
# as root; --config-dir DIR puts them elsewhere. --no-start writes the units without starting
# anything; --prefix DIR stages root's files under DIR (for testing, like install-desk.sh).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="$(command -v python3 || true)"
CMD="${1:-}"
[[ $# -gt 0 ]] && shift

HOSTNAME_ARG=""
PORT="${AGENT_BOARD_PORT:-8731}"
NAME="agent-board"
OVERWRITE_DNS=0
SERVICE=1
START=1
BOARD_UPDATE=1
CHECK=1
CHECK_WAIT="${TUNNEL_CHECK_WAIT:-75}"
CONF_DIR=""
PREFIX=""
CHECK_URL=""
CHECK_ARGS=()

usage() { sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hostname) HOSTNAME_ARG="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --config-dir) CONF_DIR="${2%/}"; shift 2 ;;
    --prefix) PREFIX="${2%/}"; shift 2 ;;
    --overwrite-dns) OVERWRITE_DNS=1; shift ;;
    --no-service) SERVICE=0; shift ;;
    --no-start) START=0; shift ;;
    --no-board-update) BOARD_UPDATE=0; shift ;;
    --no-check) CHECK=0; shift ;;
    --allow-http) CHECK_ARGS+=(--allow-http); shift ;;  # check only: a plain-HTTP proxy on your network
    -h|--help) usage; exit 0 ;;
    https://*|http://*) CHECK_URL="$1"; shift ;;
    *) echo "Unknown argument: $1" >&2; echo "Run: bash scripts/tunnel.sh --help" >&2; exit 2 ;;
  esac
done

IS_ROOT=0
[[ "$(id -u)" -eq 0 ]] && IS_ROOT=1
if [[ -z "$CONF_DIR" ]]; then
  if [[ "$IS_ROOT" -eq 1 ]]; then CONF_DIR="$PREFIX/etc/cloudflared"; else CONF_DIR="$HOME/.cloudflared"; fi
fi
if [[ ! "$NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$ ]]; then
  echo "Invalid --name '$NAME' (letters, digits, - and _)." >&2; exit 2
fi
if [[ ! "$PORT" =~ ^[0-9]{1,5}$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "Invalid --port '$PORT'." >&2; exit 2
fi
CONFIG="$CONF_DIR/$NAME.yml"
CRED_FILE="$CONF_DIR/$NAME.json"

need_python() { [[ -n "$PYTHON_BIN" ]] || { echo "python3 is required." >&2; exit 2; }; }

board_cli() { PYTHONPATH="$REPO_DIR${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON_BIN" -m board.cli "$@"; }

need_cloudflared() {
  if ! command -v cloudflared >/dev/null 2>&1; then
    cat >&2 <<'EOF'
cloudflared is not installed. Install it, then run this again:
  Debian/Ubuntu: curl -fsSL -o /tmp/cloudflared.deb \
                   https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb \
                 && sudo dpkg -i /tmp/cloudflared.deb
  macOS:         brew install cloudflared
  Others:        https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/
EOF
    exit 2
  fi
}

# Print the id of the live tunnel called $NAME, or nothing.
tunnel_id() {
  { cloudflared tunnel list --output json 2>/dev/null || true; } | "$PYTHON_BIN" -c '
import json, sys
name = sys.argv[1]
try:
    data = json.load(sys.stdin) or []
except ValueError:
    data = []
for t in data:
    deleted = t.get("deleted_at") or ""
    if t.get("name") == name and (not deleted or deleted.startswith("0001-")):
        print(t.get("id", ""))
        break
' "$NAME"
}

# Check the address until it passes or CHECK_WAIT seconds go by.
run_check() {
  local url="$1" deadline=$(( $(date +%s) + CHECK_WAIT )) out=""
  while :; do
    if out="$(board_cli public-check "$url" ${CHECK_ARGS[@]+"${CHECK_ARGS[@]}"} 2>&1)"; then
      echo "$out"; return 0
    fi
    if [[ $(date +%s) -ge $deadline ]]; then
      echo "$out"; return 1
    fi
    sleep 5
  done
}

case "$CMD" in
  check)
    need_python
    URL="${CHECK_URL:-${AGENT_BOARD_PUBLIC_URL:-}}"
    if [[ -z "$URL" && -n "$HOSTNAME_ARG" ]]; then URL="https://$HOSTNAME_ARG"; fi
    if [[ -z "$URL" ]]; then echo "Give the address: bash scripts/tunnel.sh check https://board.example.com" >&2; exit 2; fi
    board_cli public-check "$URL" ${CHECK_ARGS[@]+"${CHECK_ARGS[@]}"}
    exit $?
    ;;
  run)
    need_cloudflared
    [[ -f "$CONFIG" ]] || { echo "No tunnel config at $CONFIG. Run: bash scripts/tunnel.sh setup --hostname ..." >&2; exit 2; }
    exec cloudflared --no-autoupdate --config "$CONFIG" tunnel run
    ;;
  setup) ;;
  ""|-h|--help) usage; exit 0 ;;
  *) echo "Unknown command '$CMD'. Run: bash scripts/tunnel.sh --help" >&2; exit 2 ;;
esac

# ---- setup ----
HOSTNAME_ARG="${HOSTNAME_ARG,,}"
if [[ ! "$HOSTNAME_ARG" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]; then
  echo "Give the public hostname: --hostname board.example.com (a name on a domain you have on Cloudflare)." >&2
  exit 2
fi
URL="https://$HOSTNAME_ARG"
need_python
need_cloudflared
mkdir -p "$CONF_DIR"
chmod 0700 "$CONF_DIR" 2>/dev/null || true

# 1. Log in once. cloudflared keeps the login cert in ~/.cloudflared whatever --config-dir says.
if [[ -n "${TUNNEL_ORIGIN_CERT:-}" && -f "${TUNNEL_ORIGIN_CERT}" ]] || [[ -f "$HOME/.cloudflared/cert.pem" ]]; then
  echo "✓ Already logged in to Cloudflare"
else
  echo "Opening the Cloudflare login. Pick the domain that $HOSTNAME_ARG is on."
  cloudflared tunnel login
fi

# 2. Create the tunnel, or reuse it.
TID="$(tunnel_id)"
if [[ -n "$TID" ]]; then
  if [[ ! -f "$CRED_FILE" ]]; then
    echo "A tunnel named '$NAME' already exists, but its credentials are not at $CRED_FILE." >&2
    echo "Use another --name, or delete the old one first: cloudflared tunnel delete $NAME" >&2
    exit 1
  fi
  echo "✓ Tunnel '$NAME' exists ($TID)"
else
  cloudflared tunnel create --credentials-file "$CRED_FILE" "$NAME"
  TID="$(tunnel_id)"
  [[ -n "$TID" ]] || { echo "Created the tunnel, but 'cloudflared tunnel list' does not show it." >&2; exit 1; }
  echo "✓ Created tunnel '$NAME' ($TID)"
fi
chmod 0600 "$CRED_FILE" 2>/dev/null || true

# 3. Point the hostname at the tunnel.
ROUTE_ARGS=(tunnel route dns)
[[ "$OVERWRITE_DNS" -eq 1 ]] && ROUTE_ARGS+=(--overwrite-dns)
if ROUTE_OUT="$(cloudflared "${ROUTE_ARGS[@]}" "$NAME" "$HOSTNAME_ARG" 2>&1)"; then
  echo "✓ DNS: $HOSTNAME_ARG -> tunnel '$NAME'"
else
  echo "$ROUTE_OUT" >&2
  if [[ "$ROUTE_OUT" == *"already exists"* ]]; then
    echo "$HOSTNAME_ARG already has a DNS record. To point it at this tunnel instead, run again with --overwrite-dns." >&2
  fi
  exit 1
fi

# 4. Config: only this hostname reaches the board; anything else gets a 404.
TMP_CONF="$(mktemp "$CONF_DIR/.$NAME.yml.XXXXXX")"
cat > "$TMP_CONF" <<EOF
# Written by agent-board scripts/tunnel.sh. Run setup again to change it.
tunnel: $TID
credentials-file: $CRED_FILE
ingress:
  - hostname: $HOSTNAME_ARG
    service: http://127.0.0.1:$PORT
  - service: http_status:404
EOF
chmod 0600 "$TMP_CONF"
mv "$TMP_CONF" "$CONFIG"
echo "✓ Wrote $CONFIG"

HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then HAVE_SYSTEMD=1; fi
if [[ "$IS_ROOT" -eq 1 ]]; then SCTL=(systemctl); else SCTL=(systemctl --user); fi

# 5. Keep the tunnel running.
if [[ "$SERVICE" -eq 1 ]]; then
  if [[ "$IS_ROOT" -eq 1 ]]; then
    UNIT_DIR="$PREFIX/etc/systemd/system"; WANTED="multi-user.target"
  else
    UNIT_DIR="$HOME/.config/systemd/user"; WANTED="default.target"
  fi
  mkdir -p "$UNIT_DIR"
  CF_BIN="$(command -v cloudflared)"
  cat > "$UNIT_DIR/agent-board-tunnel.service" <<EOF
[Unit]
Description=Cloudflare Tunnel for agent-board ($HOSTNAME_ARG)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$CF_BIN --no-autoupdate --config $CONFIG tunnel run
Restart=on-failure
RestartSec=5s
NoNewPrivileges=true

[Install]
WantedBy=$WANTED
EOF
  echo "✓ Wrote $UNIT_DIR/agent-board-tunnel.service"
  if [[ "$START" -eq 1 && "$HAVE_SYSTEMD" -eq 1 ]]; then
    "${SCTL[@]}" daemon-reload
    "${SCTL[@]}" enable --now agent-board-tunnel.service
    "${SCTL[@]}" restart agent-board-tunnel.service
    echo "✓ Started agent-board-tunnel.service"
  elif [[ "$START" -eq 1 ]]; then
    echo "! systemd is not running here. Start the tunnel yourself: bash scripts/tunnel.sh run --name $NAME"
  fi
fi

# 6. The board must know its public address, or OAuth clients are sent to the wrong place.
if [[ "$BOARD_UPDATE" -eq 1 ]]; then
  DESK_ENV="$PREFIX/etc/agent-board/desk.env"
  USER_UNIT="$HOME/.config/systemd/user/agent-board.service"
  UPDATED=""
  if [[ "$IS_ROOT" -eq 1 && -f "$DESK_ENV" ]]; then
    if grep -q '^AGENT_BOARD_PUBLIC_URL=' "$DESK_ENV"; then
      sed -i "s#^AGENT_BOARD_PUBLIC_URL=.*#AGENT_BOARD_PUBLIC_URL=$URL#" "$DESK_ENV"
    else
      echo "AGENT_BOARD_PUBLIC_URL=$URL" >> "$DESK_ENV"
    fi
    UPDATED="$DESK_ENV"
  elif [[ -f "$USER_UNIT" ]] && grep -q '^Environment="AGENT_BOARD_PUBLIC_URL=' "$USER_UNIT"; then
    sed -i "s#^Environment=\"AGENT_BOARD_PUBLIC_URL=.*\"#Environment=\"AGENT_BOARD_PUBLIC_URL=$URL\"#" "$USER_UNIT"
    UPDATED="$USER_UNIT"
  fi
  if [[ -n "$UPDATED" ]]; then
    echo "✓ The board's public address is now $URL (in $UPDATED)"
    if [[ "$START" -eq 1 && "$HAVE_SYSTEMD" -eq 1 ]]; then
      "${SCTL[@]}" daemon-reload
      "${SCTL[@]}" restart agent-board.service || echo "! Could not restart agent-board.service; restart the board yourself." >&2
      echo "✓ Restarted agent-board.service"
    else
      echo "! Restart the board so it picks up the new address."
    fi
  else
    echo "! Start the board with --public-url $URL (or AGENT_BOARD_PUBLIC_URL=$URL) so OAuth clients find it."
  fi
fi

# 7. Check from outside.
if [[ "$CHECK" -eq 1 ]]; then
  echo ""
  echo "Checking $URL from outside (up to ${CHECK_WAIT}s while DNS and the tunnel settle)..."
  if run_check "$URL"; then
    echo ""
    echo "Done. Connect hosted assistants to $URL/mcp"
  else
    echo ""
    echo "The tunnel is set up, but the check has not passed yet. Try again in a minute: bash scripts/tunnel.sh check $URL" >&2
    exit 1
  fi
else
  echo ""
  echo "Check it from outside once the tunnel runs: bash scripts/tunnel.sh check $URL"
fi
