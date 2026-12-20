#!/usr/bin/env bash
# adapters/aider.sh — Harness adapter for Aider CLI (`aider`).
# Expected env: PROMPT_FILE, RUN_LOG, AIDER_MODEL / AIDER_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail

AIDER_BIN="$(command -v aider || echo "aider")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${AIDER_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${AIDER_MODEL_FAST:-}" ;;
    standard) MODEL="${AIDER_MODEL_STANDARD:-}" ;;
    deep) MODEL="${AIDER_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

"$AIDER_BIN" "${EXTRA_FLAGS[@]}" --message "$PROMPT" --yes-always 2>&1 | tee -a "$RUN_LOG"
