#!/usr/bin/env bash
# adapters/codex.sh — Harness adapter for OpenAI Codex CLI (`codex`).
# Expected env: PROMPT_FILE, RUN_LOG, CODEX_MODEL / CODEX_MODEL_{FAST,STANDARD,DEEP} (optional),
#               CODEX_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off)
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "codex"

CODEX_BIN="$(command -v codex || echo "codex")"
if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "codex" "$CODEX_BIN"; exit $?; fi
adapter_preflight_auth "codex" "$CODEX_BIN" || exit $?
adapter_prepare_session "codex" "$CODEX_BIN"
trap 'adapter_cleanup_session' EXIT

EXTRA_FLAGS=("${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}")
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

run_adapter_cmd "codex" "$CODEX_BIN" "${EXTRA_FLAGS[*]:-none}" "$ADAPTER_EFF_TIMEOUT_SEC" -- \
  "$CODEX_BIN" exec "${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"}" "$PROMPT"
