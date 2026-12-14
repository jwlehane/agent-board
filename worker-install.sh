#!/usr/bin/env bash
# worker-install.sh — One-command setup for an additional agent-board worker node.
#
# Usage:
#   bash worker-install.sh \
#     --url "https://board.example.com" \
#     --token "abt_..." \
#     --worker-id "macbook-claude" \
#     --role "backend" \
#     [--fallbacks "general"] \
#     [--harness "agy|claude|codex|aider|opencode|muse|custom"] \
#     [--repo "/path/to/repo"] \
#     [--interval "60s"] \
#     [--with-avmc] \
#     [--no-timer]
#   # Or zero-token LAN / Tailscale discovery + Board UI approval (or --join-code over HTTPS):
#   bash worker-install.sh --auto-enroll [--url "https://board.example.com"] [--join-code "JOIN-XXXX-YYYY"] [--worker-id "dev-agy"] [--role "backend"] [--harness "agy"]
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOARD_URL=""
TOKEN=""
AUTO_ENROLL=0
JOIN_CODE=""
WORKER_ID="$(hostname -s 2>/dev/null || echo "worker")"
ROLES="general"
FALLBACKS=""
HARNESS="agy"
TARGET_REPO=""
INTERVAL="60s"
INSTALL_TIMER=1
WITH_AVMC=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url) BOARD_URL="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --auto-enroll) AUTO_ENROLL=1; shift ;;
    --join-code) JOIN_CODE="$2"; AUTO_ENROLL=1; shift 2 ;;
    --worker-id) WORKER_ID="$2"; shift 2 ;;
    --role|--roles) ROLES="$2"; shift 2 ;;
    --fallbacks) FALLBACKS="$2"; shift 2 ;;
    --harness) HARNESS="$2"; shift 2 ;;
    --repo) TARGET_REPO="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --with-avmc) WITH_AVMC=1; shift ;;
    --no-timer) INSTALL_TIMER=0; shift ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

if [[ "$AUTO_ENROLL" -eq 0 && ( -z "$BOARD_URL" || -z "$TOKEN" ) ]]; then
  echo "Usage: bash worker-install.sh --url <BOARD_URL> --token <abt_...> [--worker-id NAME] [--role ROLES] [--harness agy|claude|codex|aider|opencode|muse|custom] [--with-avmc]" >&2
  echo "   or: bash worker-install.sh --auto-enroll [--url <BOARD_URL>] [--join-code JOIN-XXXX-YYYY] [--worker-id NAME] [--role ROLES] [--harness ...]" >&2
  exit 2
fi

chmod +x "$REPO_DIR/scripts/agent-board" "$REPO_DIR/scripts/agent-board-mcp" "$REPO_DIR/scripts/agent-worker.sh" "$REPO_DIR/adapters/"*.sh

CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/agent-board"
mkdir -p "$HOME/.local/bin" "$CFG_DIR"
ln -sf "$REPO_DIR/scripts/agent-board" "$HOME/.local/bin/agent-board"
ln -sf "$REPO_DIR/scripts/agent-board-mcp" "$HOME/.local/bin/agent-board-mcp"
ln -sf "$REPO_DIR/scripts/agent-worker.sh" "$HOME/.local/bin/agent-worker"

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"
CFG_FILE="$CFG_DIR/worker.json"
"$PYTHON_BIN" - "$CFG_FILE" "$BOARD_URL" "$TOKEN" "$WORKER_ID" "$ROLES" "$FALLBACKS" "$HARNESS" "$TARGET_REPO" << 'PYEOF'
import json, os, sys
path, url, tok, wid, roles, fb, harness, repo = sys.argv[1:9]
data = {
    "board_url": url.rstrip("/"),
    "token": tok,
    "worker_id": wid,
    "roles": [r.strip() for r in roles.split(",") if r.strip()] or ["general"],
    "fallbacks": [r.strip() for r in fb.split(",") if r.strip()],
    "harness": harness,
    "repo_dir": repo,
    "min_mem_mb": 512,
    "heartbeat_sec": 240,
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PYEOF
echo "✓ Wrote worker config (0600): $CFG_FILE"

if [[ "$WITH_AVMC" -eq 1 ]]; then
  AVMC_DIR="${AVMC_DIR:-$HOME/projects/agy-vm-control}"
  AVMC_REPO_URL="${AVMC_REPO_URL:-https://github.com/jwlehane/agy-vm-control.git}"
  if command -v agy-headless >/dev/null 2>&1 && command -v agy-control >/dev/null 2>&1; then
    echo "✓ agy-vm-control (avmc) is already installed on PATH."
  else
    if [[ ! -d "$AVMC_DIR" ]]; then
      if command -v git >/dev/null 2>&1; then
        mkdir -p "$(dirname "$AVMC_DIR")"
        echo "Installing agy-vm-control (avmc) into $AVMC_DIR..."
        git clone --depth 1 "$AVMC_REPO_URL" "$AVMC_DIR" || echo "⚠ Warning: failed to clone agy-vm-control from $AVMC_REPO_URL" >&2
      else
        echo "⚠ Warning: git not found; skipping --with-avmc install." >&2
      fi
    fi
    if [[ -f "$AVMC_DIR/install.sh" ]]; then
      bash "$AVMC_DIR/install.sh" || echo "⚠ Warning: agy-vm-control install.sh returned non-zero." >&2
    fi
  fi
fi

if [[ "$HARNESS" == "agy" || "$HARNESS" == "agy-headless" ]]; then
  if ! command -v agy-headless >/dev/null 2>&1 && [[ ! -x "$HOME/.local/bin/agy-headless" ]]; then
    echo "⚠ Warning: --harness ${HARNESS} selected, but 'agy-headless' was not found on PATH." >&2
    echo "  Re-run with --with-avmc (or install https://github.com/jwlehane/agy-vm-control) for zero-MCP memory isolation." >&2
  fi
fi

if [[ "$INSTALL_TIMER" -eq 1 ]] && command -v systemctl >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  cat > "$HOME/.config/systemd/user/agent-board-worker.service" << EOF
[Unit]
Description=Agent Board Pull-Worker (${WORKER_ID} / ${HARNESS})
After=network-online.target

[Service]
Type=oneshot
Environment="HOME=${HOME}"
Environment="PATH=${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
EnvironmentFile=-%h/.config/agent-board/worker.env
ExecStart=${HOME}/.local/bin/agent-worker
StandardOutput=journal
StandardError=journal
EOF

  cat > "$HOME/.config/systemd/user/agent-board-worker.timer" << EOF
[Unit]
Description=Poll Agent Board every ${INTERVAL} (${WORKER_ID})

[Timer]
OnBootSec=30s
OnUnitActiveSec=${INTERVAL}
Unit=agent-board-worker.service

[Install]
WantedBy=timers.target
EOF

  loginctl enable-linger "${USER:-$(id -un)}" 2>/dev/null || true
  systemctl --user daemon-reload || true
  systemctl --user enable --now agent-board-worker.timer || true
  echo "✓ Enabled systemd timer: agent-board-worker.timer (every ${INTERVAL})"
fi

if [[ -n "$JOIN_CODE" && -n "$BOARD_URL" ]]; then
  echo "Redeeming one-time join code against ${BOARD_URL}..."
  "$REPO_DIR/scripts/agent-board" --url "$BOARD_URL" enroll \
    --join-code "$JOIN_CODE" \
    --worker-id "$WORKER_ID" \
    --harness "$HARNESS" \
    --roles "$ROLES" \
    --fallbacks "$FALLBACKS" \
    --repo "$TARGET_REPO" \
    --config "$CFG_FILE" \
    --wait 120
elif [[ "$AUTO_ENROLL" -eq 1 && -z "$TOKEN" ]]; then
  echo "✓ Worker '${WORKER_ID}' installed in auto-enroll mode (no token pasted)."
  echo "  On its next tick (or run 'agent-worker --enroll' now), it will discover your board on localhost/LAN/Tailscale and appear under Workers → Pending Requests."
else
  echo "✓ Worker '${WORKER_ID}' configured. Test immediately with: agent-worker"
fi
