#!/usr/bin/env bash
# adapters/codex.sh — Harness adapter for OpenAI Codex CLI (`codex`).
# Expected env: PROMPT_FILE, RUN_LOG, CODEX_MODEL / CODEX_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail
exec 200>&-

CODEX_BIN="$(command -v codex || echo "codex")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${CODEX_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${CODEX_MODEL_FAST:-}" ;;
    standard) MODEL="${CODEX_MODEL_STANDARD:-}" ;;
    deep) MODEL="${CODEX_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

CODEX_TIMEOUT_SEC="${CODEX_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
RUN_CMD=("$CODEX_BIN" exec "${EXTRA_FLAGS[@]}" "$PROMPT")
if command -v timeout >/dev/null 2>&1 && [[ "$CODEX_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( CODEX_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$CODEX_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi
set +e
"${RUN_CMD[@]}" 2>&1 | tee -a "$RUN_LOG"
rc="${PIPESTATUS[0]}"
set -e
if [[ "$rc" -eq 124 ]]; then
  echo "[$(date -Iseconds)] codex-adapter TIMEOUT after ${CODEX_TIMEOUT_SEC}s (exit=124)" | tee -a "$RUN_LOG"
fi
exit "$rc"
