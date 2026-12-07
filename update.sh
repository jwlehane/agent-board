#!/usr/bin/env bash
# update.sh — Safely update agent-board, back up SQLite, run schema migrations, and restart active services.
#
# Usage:
#   bash update.sh [--force]
#
# Provenance:
# - Assistant Involvement: Created with Google Antigravity Assistant
# - Timestamp: 2026-12-06T19:30:00Z
# - Origin Host: workstation
# - Conversation ID: cd041b02-28d5-4ef1-8984-958155fb0fb4
set -euo pipefail

FORCE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    -h|--help)
      echo "Usage: bash update.sh [--force]"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

if [[ "$FORCE" -ne 1 ]] && [[ -n "$(git status --porcelain)" ]]; then
  echo "Error: working tree has uncommitted changes. Commit/stash them or re-run with --force." >&2
  exit 1
fi

DB_PATH="${AGENT_BOARD_DB:-${XDG_DATA_HOME:-$HOME/.local/share}/agent-board/board.db}"
if [[ -f "$DB_PATH" ]]; then
  TS="$(date -u +%Y%m%dT%H%M%SZ)"
  BACKUP_PATH="${DB_PATH}.bak-pre-update-${TS}"
  cp -p "$DB_PATH" "$BACKUP_PATH"
  echo "✓ Backed up database to ${BACKUP_PATH}"
fi

echo "→ Pulling latest changes from origin/main..."
git pull --ff-only origin main

echo "→ Applying pending SQLite schema migrations..."
"$REPO_DIR/scripts/agent-board" migrate

if command -v systemctl >/dev/null 2>&1; then
  if systemctl --user is-active --quiet agent-board.service 2>/dev/null; then
    systemctl --user restart agent-board.service
    echo "✓ Restarted agent-board.service"
  fi
  if systemctl --user is-active --quiet agent-board-worker.timer 2>/dev/null; then
    systemctl --user restart agent-board-worker.timer
    echo "✓ Restarted agent-board-worker.timer"
  fi
fi

echo "→ Running health diagnostics..."
"$REPO_DIR/scripts/agent-board" doctor
