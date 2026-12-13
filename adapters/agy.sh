#!/usr/bin/env bash
# adapters/agy.sh — Harness adapter for Google Antigravity CLI (`agy` / `agy-headless`).
# Expected env: PROMPT_FILE, CARD_ID, CARD_PRIORITY, CARD_TIER, RUN_LOG,
#               AGY_SKIP_PERMISSIONS (0|1), AGY_MODEL (optional), AGY_EFFORT (optional: auto|none|low|medium|high|...)
set -euo pipefail

AGY_BIN="$(command -v agy-headless || command -v agy || echo "$HOME/.local/bin/agy")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
if [[ -n "${AGY_MODEL:-}" ]]; then
  EXTRA_FLAGS+=(--model "$AGY_MODEL")
fi
if [[ "${AGY_EFFORT:-}" == "auto" ]]; then
  EFFORT="medium"
  if [[ "${CARD_TIER:-notify}" == "gate" || "${CARD_PRIORITY:-1}" -ge 3 ]]; then
    EFFORT="high"
  fi
  EXTRA_FLAGS+=(--effort "$EFFORT")
elif [[ -n "${AGY_EFFORT:-}" ]]; then
  EXTRA_FLAGS+=(--effort "$AGY_EFFORT")
fi
if [[ "${AGY_SKIP_PERMISSIONS:-0}" == "1" ]]; then
  EXTRA_FLAGS+=(--dangerously-skip-permissions)
fi

{
  echo "[$(date -Iseconds)] agy-adapter start card=${CARD_ID:-unknown} bin=${AGY_BIN} flags=${EXTRA_FLAGS[*]:-none}"
  set +e
  "$AGY_BIN" "${EXTRA_FLAGS[@]}" -p "$PROMPT" 2>&1
  rc=$?
  set -e
  echo "[$(date -Iseconds)] agy-adapter exit=${rc}"
  exit "$rc"
} 2>&1 | tee -a "$RUN_LOG"
