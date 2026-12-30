#!/usr/bin/env bash
# adapters/custom.sh — Generic harness adapter for any CLI agent or script.
# Set CUSTOM_AGENT_CMD in worker.json or env (receives PROMPT_FILE and CARD_ID in env).
# Timeout: CUSTOM_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off).
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "custom"

if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "custom" ""; exit $?; fi
adapter_preflight_auth "custom" "" || exit $?
if [[ -z "${CUSTOM_AGENT_CMD:-}" ]]; then
  echo "ERROR: CUSTOM_AGENT_CMD is not set for custom harness." >&2
  exit 2
fi
adapter_prepare_session "custom" ""
trap 'adapter_cleanup_session' EXIT

run_adapter_cmd "custom" "CUSTOM_AGENT_CMD" "none" "$ADAPTER_EFF_TIMEOUT_SEC" -- bash -c "$CUSTOM_AGENT_CMD"
