#!/usr/bin/env bash
# adapters/opencode.sh — Harness adapter for OpenCode CLI (`opencode`).
# Expected env: PROMPT_FILE, RUN_LOG, OPENCODE_MODEL / OPENCODE_MODEL_{FAST,STANDARD,DEEP} (optional),
#               OPENCODE_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off)
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "opencode"

OPENCODE_BIN="$(command -v opencode || echo "opencode")"
if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "opencode" "$OPENCODE_BIN"; exit $?; fi
adapter_preflight_auth "opencode" "$OPENCODE_BIN" || exit $?
adapter_prepare_session "opencode" "$OPENCODE_BIN"
trap 'adapter_cleanup_session' EXIT

EXTRA_FLAGS=("${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}")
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

run_adapter_cmd "opencode" "$OPENCODE_BIN" "${EXTRA_FLAGS[*]:-none}" "$ADAPTER_EFF_TIMEOUT_SEC" -- \
  "$OPENCODE_BIN" run "${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"}" "$PROMPT"
