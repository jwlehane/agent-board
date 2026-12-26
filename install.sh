#!/usr/bin/env bash
# install.sh — Install the core agent-board HTTP/MCP/Web UI server as a systemd --user service.
#
# Usage:
#   bash install.sh [--host 127.0.0.1] [--port 8731] [--public-url https://board.example.com]
#
# For a client's server, use the desk profile instead: the board runs as its own
# system user with loopback admin off, hardened system units, and a nightly backup
# plus weekly restore drill (see scripts/install-desk.sh):
#   sudo bash install.sh --profile desk [--public-url https://board.example.com]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PROFILE=""
PASS_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --profile=*) PROFILE="${1#--profile=}"; shift ;;
    *) PASS_ARGS+=("$1"); shift ;;
  esac
done
case "$PROFILE" in
  "" | personal) ;;
  desk) exec bash "$REPO_DIR/scripts/install-desk.sh" ${PASS_ARGS[@]+"${PASS_ARGS[@]}"} ;;
  *) echo "Unknown profile '$PROFILE' (use: personal, desk)" >&2; exit 2 ;;
esac
set -- ${PASS_ARGS[@]+"${PASS_ARGS[@]}"}
HOST="${AGENT_BOARD_HOST:-127.0.0.1}"
PORT="${AGENT_BOARD_PORT:-8731}"
PUBLIC_URL="${AGENT_BOARD_PUBLIC_URL:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --public-url) PUBLIC_URL="$2"; shift 2 ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"

chmod +x "$REPO_DIR/scripts/agent-board" \
         "$REPO_DIR/scripts/agent-board-mcp" \
         "$REPO_DIR/scripts/agent-worker.sh" \
         "$REPO_DIR/adapters/"*.sh \
         "$REPO_DIR/worker-install.sh" \
         "$REPO_DIR/update.sh" \
         "$REPO_DIR/uninstall.sh"

DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/agent-board"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/agent-board"
mkdir -p "$HOME/.local/bin" "$HOME/.config/systemd/user" "$DATA_DIR" "$CFG_DIR"

ln -sf "$REPO_DIR/scripts/agent-board" "$HOME/.local/bin/agent-board"
ln -sf "$REPO_DIR/scripts/agent-board-mcp" "$HOME/.local/bin/agent-board-mcp"
ln -sf "$REPO_DIR/scripts/agent-worker.sh" "$HOME/.local/bin/agent-worker"

# Mint an initial admin token if tokens.json does not exist yet
TOKENS_FILE="$CFG_DIR/tokens.json"
ADMIN_TOKEN_FILE="$CFG_DIR/admin.token"
if [[ ! -f "$TOKENS_FILE" ]]; then
  ADMIN_TOK="$(PYTHONPATH="$REPO_DIR" "$PYTHON_BIN" -m board.tokens issue --roles admin --harness cli --label initial-admin --admin --path "$TOKENS_FILE")"
  printf '%s\n' "$ADMIN_TOK" > "$ADMIN_TOKEN_FILE"
  chmod 600 "$ADMIN_TOKEN_FILE"
  echo "✓ Minted initial admin token (saved 0600 to $ADMIN_TOKEN_FILE)"
  echo "  This admin token manages the board but cannot approve gate cards."

  # Approvals need a human approver token. The installer prints a one-time link
  # instead of the token: opening it creates the token in your browser. Only the
  # link's hash is stored, so an agent that can read the config dir still cannot
  # approve its own work, and a link left in scrollback stops working once used.
  if [[ -t 0 && -t 1 ]]; then
    read -r -p "Create your approver link now? [Y/n] " MINT_HUMAN || MINT_HUMAN=""
    if [[ ! "$MINT_HUMAN" =~ ^[Nn] ]]; then
      if INVITE_CODE="$(PYTHONPATH="$REPO_DIR" "$PYTHON_BIN" -m board.tokens invite --label owner --path "$TOKENS_FILE")"; then
        echo ""
        echo "  Open this link in your browser once the board is running (works once, expires in 24 hours):"
        echo "    http://${HOST}:${PORT}/#invite=${INVITE_CODE}"
        echo ""
      else
        echo "  Skipped. Create one later with: agent-board token invite"
      fi
    else
      echo "  To approve gate cards later, run in a terminal: agent-board token invite"
    fi
  else
    echo "  To approve gate cards, run in a terminal: agent-board token invite"
  fi
fi

cat > "$HOME/.config/systemd/user/agent-board.service" << EOF
[Unit]
Description=Agent Board — Multi-Agent Kanban, Worker Monitor & MCP Server (${HOST}:${PORT})
After=network.target

[Service]
Type=simple
WorkingDirectory=${REPO_DIR}
Environment="HOME=${HOME}"
Environment="PYTHONPATH=${REPO_DIR}"
Environment="AGENT_BOARD_HOST=${HOST}"
Environment="AGENT_BOARD_PORT=${PORT}"
Environment="AGENT_BOARD_DB=${DATA_DIR}/board.db"
Environment="AGENT_BOARD_TOKENS=${TOKENS_FILE}"
Environment="AGENT_BOARD_PUBLIC_URL=${PUBLIC_URL}"
Environment="AGENT_BOARD_LOCAL_ADMIN=1"
ExecStart=${PYTHON_BIN} -m board.server
Restart=on-failure
RestartSec=3s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF

if command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "${USER:-$(id -un)}" 2>/dev/null || true
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload || true
  systemctl --user enable --now agent-board.service || true
  systemctl --user restart agent-board.service || true
fi

echo "✓ Agent Board installed and running at http://${HOST}:${PORT}"
echo "  Open the Web UI to view the Kanban board, add workers, and configure DNS/MCP."
echo "  CLI: agent-board list | agent-board add \"My first task\" --role general"
