#!/usr/bin/env bash
# adapters/aider.sh — Harness adapter for Aider CLI (`aider`).
# Expected env: PROMPT_FILE, RUN_LOG, AIDER_MODEL / AIDER_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail
exec 200>&-

AIDER_BIN="$(command -v aider || echo "aider")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${AIDER_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${AIDER_MODEL_FAST:-}" ;;
    standard) MODEL="${AIDER_MODEL_STANDARD:-}" ;;
    deep) MODEL="${AIDER_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

AIDER_TIMEOUT_SEC="${AIDER_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
RUN_CMD=("$AIDER_BIN" "${EXTRA_FLAGS[@]}" --message "$PROMPT" --yes-always)
if command -v timeout >/dev/null 2>&1 && [[ "$AIDER_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( AIDER_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$AIDER_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi
set +e
"${RUN_CMD[@]}" 2>&1 | tee -a "$RUN_LOG"
rc="${PIPESTATUS[0]}"
set -e
if [[ "$rc" -eq 124 ]]; then
  echo "[$(date -Iseconds)] aider-adapter TIMEOUT after ${AIDER_TIMEOUT_SEC}s (exit=124)" | tee -a "$RUN_LOG"
fi
exit "$rc"
