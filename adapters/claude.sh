#!/usr/bin/env bash
# adapters/claude.sh — Harness adapter for Anthropic Claude Code CLI (`claude`).
# Expected env: PROMPT_FILE, RUN_LOG, CLAUDE_SKIP_PERMISSIONS (0|1),
#               CLAUDE_MODEL / CLAUDE_MODEL_{FAST,STANDARD,DEEP} (optional),
#               CLAUDE_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (optional, default 1500, 0=off)
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "claude"

CLAUDE_BIN="$(command -v claude || echo "$HOME/.local/bin/claude")"
if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "claude" "$CLAUDE_BIN"; exit $?; fi
adapter_preflight_auth "claude" "$CLAUDE_BIN" || exit $?
adapter_prepare_session "claude" "$CLAUDE_BIN"
trap 'adapter_cleanup_session' EXIT

EXTRA_FLAGS=("${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}")
MODEL="${CLAUDE_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${CLAUDE_MODEL_FAST:-}" ;;
    standard) MODEL="${CLAUDE_MODEL_STANDARD:-}" ;;
    deep) MODEL="${CLAUDE_MODEL_DEEP:-}" ;;
  esac
fi
if [[ -n "$MODEL" ]]; then
  EXTRA_FLAGS+=(--model "$MODEL")
fi
if [[ "${CLAUDE_SKIP_PERMISSIONS:-0}" == "1" ]]; then
  EXTRA_FLAGS+=(--dangerously-skip-permissions)
fi

run_adapter_cmd "claude" "$CLAUDE_BIN" "${EXTRA_FLAGS[*]:-none}" "$ADAPTER_EFF_TIMEOUT_SEC" -- \
  "$CLAUDE_BIN" "${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"}" -p "$PROMPT"
