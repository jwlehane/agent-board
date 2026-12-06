#!/usr/bin/env bash
# adapters/aider.sh — Harness adapter for Aider CLI (`aider`).
# Expected env: PROMPT_FILE, RUN_LOG, AIDER_MODEL (optional)
set -euo pipefail

AIDER_BIN="$(command -v aider || echo "aider")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
if [[ -n "${AIDER_MODEL:-}" ]]; then
  EXTRA_FLAGS+=(--model "$AIDER_MODEL")
fi

"$AIDER_BIN" "${EXTRA_FLAGS[@]}" --message "$PROMPT" --yes-always 2>&1 | tee -a "$RUN_LOG"
