#!/usr/bin/env bash
# adapters/codex.sh — Harness adapter for OpenAI Codex CLI (`codex`).
# Expected env: PROMPT_FILE, RUN_LOG, CODEX_MODEL / CODEX_MODEL_{FAST,STANDARD,DEEP} (optional)
set -euo pipefail

CODEX_BIN="$(command -v codex || echo "codex")"
PROMPT="$(cat "$PROMPT_FILE")"

EXTRA_FLAGS=()
MODEL="${CODEX_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${CODEX_MODEL_FAST:-}" ;;
    standard) MODEL="${CODEX_MODEL_STANDARD:-}" ;;
    deep) MODEL="${CODEX_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi

"$CODEX_BIN" exec "${EXTRA_FLAGS[@]}" "$PROMPT" 2>&1 | tee -a "$RUN_LOG"
