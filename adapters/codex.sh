#!/usr/bin/env bash
# adapters/codex.sh — Harness adapter for OpenAI Codex CLI (`codex`).
# Expected env: PROMPT_FILE, RUN_LOG
set -euo pipefail

CODEX_BIN="$(command -v codex || echo "codex")"
PROMPT="$(cat "$PROMPT_FILE")"

"$CODEX_BIN" exec "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
