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

AGY_TIMEOUT_SEC="${AGY_TIMEOUT_SEC:-1500}"
RUN_CMD=("$AGY_BIN" "${EXTRA_FLAGS[@]}" -p "$PROMPT")
if command -v timeout >/dev/null 2>&1 && [[ "$AGY_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( AGY_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$AGY_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi

{
  echo "[$(date -Iseconds)] agy-adapter start card=${CARD_ID:-unknown} bin=${AGY_BIN} timeout=${AGY_TIMEOUT_SEC}s flags=${EXTRA_FLAGS[*]:-none}"
  set +e
  "${RUN_CMD[@]}" 2>&1
  rc=$?
  set -e
  if [[ "$rc" -eq 124 ]]; then
    echo "[$(date -Iseconds)] agy-adapter TIMEOUT after ${AGY_TIMEOUT_SEC}s (exit=124)"
  fi
  echo "[$(date -Iseconds)] agy-adapter exit=${rc}"
  exit "$rc"
} 2>&1 | tee -a "$RUN_LOG"
