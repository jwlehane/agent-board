#!/usr/bin/env bash
# adapters/claude.sh — Harness adapter for Anthropic Claude Code CLI (`claude`).
# Expected env: PROMPT_FILE, RUN_LOG, CLAUDE_SKIP_PERMISSIONS (0|1),
#               CLAUDE_MODEL / CLAUDE_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail
exec 200>&-

CLAUDE_BIN="$(command -v claude || echo "$HOME/.local/bin/claude")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${CLAUDE_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${CLAUDE_MODEL_FAST:-}" ;;
    standard) MODEL="${CLAUDE_MODEL_STANDARD:-}" ;;
    deep) MODEL="${CLAUDE_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi
if [[ "${CLAUDE_SKIP_PERMISSIONS:-0}" == "1" ]]; then
  EXTRA_FLAGS+=(--dangerously-skip-permissions)
fi

CLAUDE_TIMEOUT_SEC="${CLAUDE_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
RUN_CMD=("$CLAUDE_BIN" "${EXTRA_FLAGS[@]}" -p "$PROMPT")
if command -v timeout >/dev/null 2>&1 && [[ "$CLAUDE_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( CLAUDE_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$CLAUDE_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi
set +e
"${RUN_CMD[@]}" 2>&1 | tee -a "$RUN_LOG"
rc="${PIPESTATUS[0]}"
set -e
if [[ "$rc" -eq 124 ]]; then
  echo "[$(date -Iseconds)] claude-adapter TIMEOUT after ${CLAUDE_TIMEOUT_SEC}s (exit=124)" | tee -a "$RUN_LOG"
fi
exit "$rc"
