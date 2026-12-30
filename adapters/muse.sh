#!/usr/bin/env bash
# adapters/muse.sh — Harness adapter for Muse CLI/agent workers.
# Set MUSE_CMD to override invocation (defaults to `muse -p <prompt>`).
# Timeout: MUSE_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off).
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
resolve_adapter_timeout "muse"

if [[ -n "${MUSE_CMD:-}" ]]; then
  run_adapter_cmd "muse" "MUSE_CMD" "none" "$ADAPTER_EFF_TIMEOUT_SEC" -- bash -c "$MUSE_CMD"
else
  PROMPT="$(cat "$PROMPT_FILE")"
  MUSE_BIN="$(command -v muse || echo "muse")"
  run_adapter_cmd "muse" "$MUSE_BIN" "none" "$ADAPTER_EFF_TIMEOUT_SEC" -- "$MUSE_BIN" -p "$PROMPT"
fi
