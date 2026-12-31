#!/usr/bin/env bash
# adapters/opencode.sh — Harness adapter for OpenCode CLI (`opencode`).
# Expected env: PROMPT_FILE, RUN_LOG, OPENCODE_MODEL / OPENCODE_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail
exec 200>&-

OPENCODE_BIN="$(command -v opencode || echo "opencode")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${OPENCODE_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${OPENCODE_MODEL_FAST:-}" ;;
    standard) MODEL="${OPENCODE_MODEL_STANDARD:-}" ;;
    deep) MODEL="${OPENCODE_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

OPENCODE_TIMEOUT_SEC="${OPENCODE_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
RUN_CMD=("$OPENCODE_BIN" run "${EXTRA_FLAGS[@]}" "$PROMPT")
if command -v timeout >/dev/null 2>&1 && [[ "$OPENCODE_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( OPENCODE_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$OPENCODE_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi
set +e
"${RUN_CMD[@]}" 2>&1 | tee -a "$RUN_LOG"
rc="${PIPESTATUS[0]}"
set -e
if [[ "$rc" -eq 124 ]]; then
  echo "[$(date -Iseconds)] opencode-adapter TIMEOUT after ${OPENCODE_TIMEOUT_SEC}s (exit=124)" | tee -a "$RUN_LOG"
fi
exit "$rc"
