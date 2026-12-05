#!/usr/bin/env bash
# adapters/gemini.sh — Harness adapter for Google Gemini CLI (`gemini`).
# Expected env: PROMPT_FILE, RUN_LOG
set -euo pipefail

GEMINI_BIN="$(command -v gemini || echo "gemini")"
PROMPT="$(cat "$PROMPT_FILE")"

"$GEMINI_BIN" -p "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
