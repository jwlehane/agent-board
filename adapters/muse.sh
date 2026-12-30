#!/usr/bin/env bash
# adapters/muse.sh — Harness adapter for Muse CLI/agent workers.
# Set MUSE_CMD to override invocation (defaults to `muse -p <prompt>`).
# Timeout: MUSE_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off).
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "muse"

if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "muse" "$(command -v muse || echo muse)"; exit $?; fi
if [[ -n "${MUSE_CMD:-}" ]]; then
  adapter_preflight_auth "muse" "" || exit $?
  adapter_prepare_session "muse" ""
  trap 'adapter_cleanup_session' EXIT
  run_adapter_cmd "muse" "MUSE_CMD" "none" "$ADAPTER_EFF_TIMEOUT_SEC" -- bash -c "$MUSE_CMD"
else
  MUSE_BIN="$(command -v muse || echo "muse")"
  adapter_preflight_auth "muse" "$MUSE_BIN" || exit $?
  adapter_prepare_session "muse" "$MUSE_BIN"
  trap 'adapter_cleanup_session' EXIT
  run_adapter_cmd "muse" "$MUSE_BIN" "${ADAPTER_SESSION_FLAGS[*]:-none}" "$ADAPTER_EFF_TIMEOUT_SEC" -- \
    "$MUSE_BIN" "${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}" -p "$PROMPT"
fi
