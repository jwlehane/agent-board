#!/usr/bin/env bash
# adapters/agy.sh — Harness adapter for Google Antigravity CLI (`agy` / `agy-headless`).
# Expected env: PROMPT_FILE, CARD_ID, CARD_PRIORITY, CARD_TIER, RUN_LOG,
#               AGY_SKIP_PERMISSIONS (0|1), AGY_MODEL / AGY_MODEL_{FAST,STANDARD,DEEP} (optional),
#               AGY_EFFORT (optional: auto|low|medium|high|...), AGY_ALLOW_EFFORT (0|1),
#               CARD_THINKING_LEVEL, EFFECTIVE_THINKING_LEVEL
set -euo pipefail

AGY_BIN="$(command -v agy-headless || command -v agy || echo "$HOME/.local/bin/agy")"
PROMPT="$(cat "$PROMPT_FILE")"

BASE_FLAGS=()
MODEL="${AGY_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${AGY_MODEL_FAST:-}" ;;
    standard) MODEL="${AGY_MODEL_STANDARD:-}" ;;
    deep) MODEL="${AGY_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  BASE_FLAGS+=(--model "$MODEL")
fi
if [[ "${AGY_SKIP_PERMISSIONS:-0}" == "1" ]]; then
  BASE_FLAGS+=(--dangerously-skip-permissions)
fi

EFFORT_VAL=""
if [[ "${AGY_EFFORT:-}" == "auto" ]]; then
  if [[ -n "${EFFECTIVE_THINKING_LEVEL:-}" ]]; then
    EFFORT_VAL="$EFFECTIVE_THINKING_LEVEL"
  elif [[ "${CARD_TIER:-notify}" == "gate" ]] || { [[ "${CARD_PRIORITY:-1}" =~ ^[0-9]+$ ]] && (( CARD_PRIORITY >= 3 )); }; then
    EFFORT_VAL="high"
  else
    EFFORT_VAL="medium"
  fi
elif [[ -n "${AGY_EFFORT:-}" ]]; then
  EFFORT_VAL="$AGY_EFFORT"
elif [[ -n "$MODEL" || "${AGY_ALLOW_EFFORT:-0}" == "1" ]]; then
  case "${CARD_THINKING_LEVEL:-}" in
    low|medium|high) EFFORT_VAL="$CARD_THINKING_LEVEL" ;;
  esac
fi

EXTRA_FLAGS=("${BASE_FLAGS[@]}")
if [[ -n "$EFFORT_VAL" ]]; then
  EXTRA_FLAGS+=(--effort "$EFFORT_VAL")
fi

AGY_TIMEOUT_SEC="${AGY_TIMEOUT_SEC:-1500}"
TMP_OUT="$(mktemp)"
trap 'rm -f "$TMP_OUT"' EXIT

run_agy() {
  local cmd=("$AGY_BIN" "$@" -p "$PROMPT")
  if command -v timeout >/dev/null 2>&1 && [[ "$AGY_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( AGY_TIMEOUT_SEC > 0 )); then
    cmd=(timeout --signal=TERM --kill-after=30 "$AGY_TIMEOUT_SEC" "${cmd[@]}")
  fi
  local rc=0
  "${cmd[@]}" 2>&1 | tee "$TMP_OUT"
  rc="${PIPESTATUS[0]}"
  return "$rc"
}

{
  echo "[$(date -Iseconds)] agy-adapter start card=${CARD_ID:-unknown} bin=${AGY_BIN} timeout=${AGY_TIMEOUT_SEC}s flags=${EXTRA_FLAGS[*]:-none}"
  set +e
  run_agy "${EXTRA_FLAGS[@]}"
  rc=$?
  set -e
  if [[ "$rc" -ne 0 && -n "$EFFORT_VAL" ]] && grep -qiE -- '--effort.*(not supported|unsupported|unknown)|effort is not supported|unknown (flag|option).*--effort' "$TMP_OUT"; then
    echo "[$(date -Iseconds)] agy-adapter WARN: --effort '${EFFORT_VAL}' rejected (exit=${rc}); retrying without --effort"
    set +e
    run_agy "${BASE_FLAGS[@]}"
    rc=$?
    set -e
  fi
  if [[ "$rc" -eq 124 ]]; then
    echo "[$(date -Iseconds)] agy-adapter TIMEOUT after ${AGY_TIMEOUT_SEC}s (exit=124)"
  fi
  echo "[$(date -Iseconds)] agy-adapter exit=${rc}"
  exit "$rc"
} 2>&1 | tee -a "$RUN_LOG"
