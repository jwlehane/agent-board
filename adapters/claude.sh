#!/usr/bin/env bash
# adapters/claude.sh — Harness adapter for Anthropic Claude Code CLI (`claude`).
# Expected env: PROMPT_FILE, RUN_LOG, CLAUDE_SKIP_PERMISSIONS (0|1)
set -euo pipefail

CLAUDE_BIN="$(command -v claude || echo "$HOME/.local/bin/claude")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
if [[ "${CLAUDE_SKIP_PERMISSIONS:-0}" == "1" ]]; then
  EXTRA_FLAGS+=(--dangerously-skip-permissions)
fi

"$CLAUDE_BIN" "${EXTRA_FLAGS[@]}" -p "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
