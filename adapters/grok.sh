#!/usr/bin/env bash
# adapters/grok.sh — Harness adapter for Grok CLI (`grok`).
# Expected env: PROMPT_FILE, CARD_ID, CARD_PRIORITY, CARD_TIER, RUN_LOG,
#               GROK_SKIP_PERMISSIONS (0|1), GROK_MODEL / GROK_MODEL_{FAST,STANDARD,DEEP} (optional),
#               GROK_EFFORT (optional: auto|low|medium|high|...), CARD_THINKING_LEVEL, EFFECTIVE_THINKING_LEVEL
set -euo pipefail; exec 200>&-

GROK_BIN="$(command -v grok || echo "$HOME/.local/bin/grok")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${GROK_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${GROK_MODEL_FAST:-}" ;;
    standard) MODEL="${GROK_MODEL_STANDARD:-}" ;;
    deep) MODEL="${GROK_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

EFFORT_FLAG="${GROK_EFFORT_FLAG:---effort}"
if [[ "${GROK_EFFORT:-}" == "auto" ]]; then
  if [[ -n "${EFFECTIVE_THINKING_LEVEL:-}" ]]; then
    EFFORT="$EFFECTIVE_THINKING_LEVEL"
  elif [[ "${CARD_TIER:-notify}" == "gate" ]] || { [[ "${CARD_PRIORITY:-1}" =~ ^[0-9]+$ ]] && (( CARD_PRIORITY >= 3 )); }; then
    EFFORT="high"
  else
    EFFORT="medium"
  fi
  EXTRA_FLAGS+=("$EFFORT_FLAG" "$EFFORT")
elif [[ -n "${GROK_EFFORT:-}" ]]; then
  EXTRA_FLAGS+=("$EFFORT_FLAG" "$GROK_EFFORT")
else
  case "${CARD_THINKING_LEVEL:-}" in
    low|medium|high) EXTRA_FLAGS+=("$EFFORT_FLAG" "$CARD_THINKING_LEVEL") ;;
  esac
fi

if [[ "${GROK_SKIP_PERMISSIONS:-0}" == "1" ]]; then
  EXTRA_FLAGS+=("${GROK_AUTO_FLAG:---full-auto}")
fi

GROK_TIMEOUT_SEC="${GROK_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
RUN_CMD=("$GROK_BIN" "${EXTRA_FLAGS[@]}" -p "$PROMPT")
if command -v timeout >/dev/null 2>&1 && [[ "$GROK_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( GROK_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$GROK_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi

{
  echo "[$(date -Iseconds)] grok-adapter start card=${CARD_ID:-unknown} bin=${GROK_BIN} timeout=${GROK_TIMEOUT_SEC}s flags=${EXTRA_FLAGS[*]:-none}"
  set +e
  "${RUN_CMD[@]}" 2>&1
  rc=$?
  set -e
  if [[ "$rc" -eq 124 ]]; then
    echo "[$(date -Iseconds)] grok-adapter TIMEOUT after ${GROK_TIMEOUT_SEC}s (exit=124)"
  fi
  echo "[$(date -Iseconds)] grok-adapter exit=${rc}"
  exit "$rc"
} 2>&1 | tee -a "$RUN_LOG"
