#!/usr/bin/env bash
# adapters/muse.sh — Harness adapter for Muse CLI/agent workers.
# Set MUSE_CMD to override invocation (defaults to `muse -p <prompt>`).
set -euo pipefail

PROMPT="$(cat "$PROMPT_FILE")"
if [[ -n "${MUSE_CMD:-}" ]]; then
  bash -c "$MUSE_CMD" 2>&1 | tee -a "$RUN_LOG"
else
  MUSE_BIN="$(command -v muse || echo "muse")"
  "$MUSE_BIN" -p "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
fi
