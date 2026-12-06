#!/usr/bin/env bash
# uninstall.sh — Cleanly remove agent-board systemd units and CLI symlinks.
# Preserves board.db and tokens.json unless --purge-data is passed.
set -euo pipefail

PURGE=0
for arg in "$@"; do
  [[ "$arg" == "--purge-data" ]] && PURGE=1
done

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user disable --now agent-board.service 2>/dev/null || true
  systemctl --user disable --now agent-board-worker.timer 2>/dev/null || true
  systemctl --user stop agent-board-worker.service 2>/dev/null || true
fi

rm -f "$HOME/.config/systemd/user/agent-board.service" \
      "$HOME/.config/systemd/user/agent-board-worker.service" \
      "$HOME/.config/systemd/user/agent-board-worker.timer" \
      "$HOME/.local/bin/agent-board" \
      "$HOME/.local/bin/agent-board-mcp" \
      "$HOME/.local/bin/agent-worker"

if command -v systemctl >/dev/null 2>&1; then
  systemctl --user daemon-reload 2>/dev/null || true
fi

if [[ "$PURGE" -eq 1 ]]; then
  rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/agent-board" \
         "${XDG_CONFIG_HOME:-$HOME/.config}/agent-board" \
         "${XDG_STATE_HOME:-$HOME/.local/state}/agent-board"
  echo "✓ Purged agent-board data, config, and logs."
else
  echo "✓ Uninstalled agent-board units and CLI shims (data/tokens preserved; pass --purge-data to remove)."
fi
