#!/usr/bin/env bash
# adapters/grok.sh — Harness adapter for Grok CLI (`grok`).
# Expected env: PROMPT_FILE, CARD_ID, CARD_PRIORITY, CARD_TIER, RUN_LOG,
#               GROK_SKIP_PERMISSIONS (0|1), GROK_MODEL / GROK_MODEL_{FAST,STANDARD,DEEP} (optional),
#               GROK_EFFORT (optional: auto|low|medium|high|...), CARD_THINKING_LEVEL, EFFECTIVE_THINKING_LEVEL,
#               GROK_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off)
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "grok"

GROK_BIN="$(command -v grok || echo "$HOME/.local/bin/grok")"
if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "grok" "$GROK_BIN"; exit $?; fi
adapter_preflight_auth "grok" "$GROK_BIN" || exit $?
adapter_prepare_session "grok" "$GROK_BIN"
trap 'adapter_cleanup_session' EXIT

EXTRA_FLAGS=("${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}")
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

run_adapter_cmd "grok" "$GROK_BIN" "${EXTRA_FLAGS[*]:-none}" "$ADAPTER_EFF_TIMEOUT_SEC" -- \
  "$GROK_BIN" "${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"}" -p "$PROMPT"
