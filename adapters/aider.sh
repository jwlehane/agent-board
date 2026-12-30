#!/usr/bin/env bash
# adapters/aider.sh — Harness adapter for Aider CLI (`aider`).
# Expected env: PROMPT_FILE, RUN_LOG, AIDER_MODEL / AIDER_MODEL_{FAST,STANDARD,DEEP} (optional),
#               AIDER_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off)
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "aider"

AIDER_BIN="$(command -v aider || echo "aider")"
if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "aider" "$AIDER_BIN"; exit $?; fi
adapter_preflight_auth "aider" "$AIDER_BIN" || exit $?
adapter_prepare_session "aider" "$AIDER_BIN"
trap 'adapter_cleanup_session' EXIT

EXTRA_FLAGS=("${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}")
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

run_adapter_cmd "aider" "$AIDER_BIN" "${EXTRA_FLAGS[*]:-none}" "$ADAPTER_EFF_TIMEOUT_SEC" -- \
  "$AIDER_BIN" "${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"}" --message "$PROMPT" --yes-always
