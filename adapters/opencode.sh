#!/usr/bin/env bash
# adapters/opencode.sh — Harness adapter for OpenCode CLI (`opencode`).
# Expected env: PROMPT_FILE, RUN_LOG, OPENCODE_MODEL / OPENCODE_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail

OPENCODE_BIN="$(command -v opencode || echo "opencode")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${OPENCODE_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${OPENCODE_MODEL_FAST:-}" ;;
    standard) MODEL="${OPENCODE_MODEL_STANDARD:-}" ;;
    deep) MODEL="${OPENCODE_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

"$OPENCODE_BIN" run "${EXTRA_FLAGS[@]}" "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
