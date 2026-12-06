#!/usr/bin/env bash
# adapters/opencode.sh — Harness adapter for OpenCode CLI (`opencode`).
# Expected env: PROMPT_FILE, RUN_LOG
set -euo pipefail

OPENCODE_BIN="$(command -v opencode || echo "opencode")"
PROMPT="$(cat "$PROMPT_FILE")"

"$OPENCODE_BIN" run "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
