#!/usr/bin/env bash
# adapters/agy.sh — Harness adapter for Google Antigravity CLI (`agy` / `agy-headless`).
# Env: PROMPT_FILE, CARD_ID, CARD_PRIORITY, CARD_TIER, RUN_LOG, AGY_SKIP_PERMISSIONS (0|1),
#      AGY_MODEL / AGY_MODEL_{FAST,STANDARD,DEEP}, AGY_EFFORT, AGY_ALLOW_EFFORT (0|1),
#      AGY_SERVER_MODE (auto|isolated|shared), AGY_TIMEOUT_SEC / ADAPTER_TIMEOUT_SEC (default 1500, 0=off),
#      CARD_THINKING_LEVEL, EFFECTIVE_THINKING_LEVEL
set -euo pipefail

ADAPTER_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
source "$ADAPTER_DIR/../scripts/adapter-timeout.sh"
source "$ADAPTER_DIR/../scripts/adapter-auth.sh"
source "$ADAPTER_DIR/../scripts/adapter-session.sh"
resolve_adapter_timeout "agy"
AGY_TIMEOUT_SEC="$ADAPTER_EFF_TIMEOUT_SEC"

AGY_BIN="$(command -v agy-headless || command -v agy || echo "$HOME/.local/bin/agy")"
if [[ "${1:-}" == "--auth-check" ]]; then adapter_check_auth "agy" "$AGY_BIN"; exit $?; fi
adapter_preflight_auth "agy" "$AGY_BIN" || exit $?
adapter_prepare_session "agy" "$AGY_BIN"
if [[ "${PROMPT:-}" != *"non-interactive single-session mode"* ]]; then
  AGY_SS_RULE="Headless Single-Session Rule (CRITICAL): You are running in non-interactive single-session mode (agy -p). Ending your turn terminates the process immediately with no wakeup. Never yield a turn while any background command or task is still running. Execute test suites and build gates synchronously (or poll task status within the same turn until completion), and always transition the card (done, review, or blocked) before emitting your final message."
  if [[ "${PROMPT:-}" == *$'\n'* ]]; then PROMPT="${PROMPT}"$'\n\n'"${AGY_SS_RULE}"; else PROMPT="${PROMPT:+${PROMPT} }[${AGY_SS_RULE}]"; fi
fi

BASE_FLAGS=()
MODEL="${AGY_MODEL:-}"
if [[ -z "$MODEL" ]]; then
  case "${EFFECTIVE_MODEL_TIER:-}" in
    fast) MODEL="${AGY_MODEL_FAST:-}" ;;
    standard) MODEL="${AGY_MODEL_STANDARD:-}" ;;
    deep) MODEL="${AGY_MODEL_DEEP:-}" ;;
  esac
fi
[[ -n "$MODEL" ]] && BASE_FLAGS+=(--model "$MODEL")
[[ "${AGY_SKIP_PERMISSIONS:-0}" == "1" ]] && BASE_FLAGS+=(--dangerously-skip-permissions)

SERVER_FLAG="" SERVER_MODE="${AGY_SERVER_MODE:-auto}" SERVER_WARN=""
case "$SERVER_MODE" in
  ""|auto) ;;
  isolated) SERVER_FLAG="--no-server" ;;
  shared) SERVER_FLAG="--server" ;;
  *) SERVER_WARN="unknown AGY_SERVER_MODE '${SERVER_MODE}'; treating as auto"; SERVER_MODE="auto" ;;
esac

EFFORT_VAL=""
if [[ "${AGY_EFFORT:-}" == "auto" ]]; then
  if [[ -n "${EFFECTIVE_THINKING_LEVEL:-}" ]]; then
    EFFORT_VAL="$EFFECTIVE_THINKING_LEVEL"
  elif [[ "${CARD_TIER:-notify}" == "gate" ]] || { [[ "${CARD_PRIORITY:-1}" =~ ^[0-9]+$ ]] && (( CARD_PRIORITY >= 3 )); }; then
    EFFORT_VAL="high"
  else
    EFFORT_VAL="medium"
  fi
elif [[ -n "${AGY_EFFORT:-}" ]]; then
  EFFORT_VAL="$AGY_EFFORT"
elif [[ -n "$MODEL" || "${AGY_ALLOW_EFFORT:-0}" == "1" ]]; then
  case "${CARD_THINKING_LEVEL:-}" in
    low|medium|high) EFFORT_VAL="$CARD_THINKING_LEVEL" ;;
  esac
fi

build_flags() {
  local use_srv="$1" use_eff="$2"
  RUN_FLAGS=("${BASE_FLAGS[@]}" "${ADAPTER_SESSION_FLAGS[@]+"${ADAPTER_SESSION_FLAGS[@]}"}")
  if [[ "$use_srv" == "1" && -n "$SERVER_FLAG" ]]; then RUN_FLAGS+=("$SERVER_FLAG"); fi
  if [[ "$use_eff" == "1" && -n "$EFFORT_VAL" ]]; then RUN_FLAGS+=(--effort "$EFFORT_VAL"); fi
}

TMP_OUT="$(mktemp)"
trap 'rm -f "$TMP_OUT"; adapter_cleanup_session' EXIT

run_agy() {
  local rc=0 had_e=0
  case "$-" in *e*) had_e=1 ;; esac
  set +e
  run_with_adapter_timeout "agy" "$AGY_TIMEOUT_SEC" -- "$AGY_BIN" "$@" -p "$PROMPT" 2>&1 | tee "$TMP_OUT"
  rc="${PIPESTATUS[0]}"
  (( had_e )) && set -e
  return "$rc"
}

run_agy_main() {
  [[ -n "$SERVER_WARN" ]] && echo "[$(date -Iseconds)] agy-adapter WARN: ${SERVER_WARN}"
  [[ -n "$ADAPTER_TIMEOUT_WARN" ]] && echo "[$(date -Iseconds)] agy-adapter WARN: ${ADAPTER_TIMEOUT_WARN}"
  local use_srv=1 use_eff=1 rc=0
  [[ -z "$SERVER_FLAG" ]] && use_srv=0
  [[ -z "$EFFORT_VAL" ]] && use_eff=0
  build_flags "$use_srv" "$use_eff"
  echo "[$(date -Iseconds)] agy-adapter start card=${CARD_ID:-unknown} bin=${AGY_BIN} timeout=$(adapter_timeout_label "$AGY_TIMEOUT_SEC") server_mode=${SERVER_MODE} flags=${RUN_FLAGS[*]:-none}"
  run_agy "${RUN_FLAGS[@]}" || rc=$?
  for _attempt in 1 2; do
    case "$rc" in 0|78|124|137|143) break ;; esac
    if [[ "$use_srv" == "1" ]] && grep -qiE -- '--(no-)?server.*(not supported|unsupported|unknown|incompatible|cannot be used)|unknown (flag|option).*--(no-)?server' "$TMP_OUT"; then
      echo "[$(date -Iseconds)] agy-adapter WARN: ${SERVER_FLAG} rejected (exit=${rc}); retrying without ${SERVER_FLAG}"
      use_srv=0
    elif [[ "$use_eff" == "1" ]] && grep -qiE -- '--effort.*(not supported|unsupported|unknown)|effort is not supported|unknown (flag|option).*--effort' "$TMP_OUT"; then
      echo "[$(date -Iseconds)] agy-adapter WARN: --effort '${EFFORT_VAL}' rejected (exit=${rc}); retrying without --effort"
      use_eff=0
    else
      break
    fi
    build_flags "$use_srv" "$use_eff"
    rc=0
    run_agy "${RUN_FLAGS[@]}" || rc=$?
  done
  echo "[$(date -Iseconds)] agy-adapter exit=${rc}"
  return "$rc"
}

RC=0
set +e
if [[ -n "${RUN_LOG:-}" ]]; then run_agy_main 2>&1 | tee -a "$RUN_LOG"; RC="${PIPESTATUS[0]}"; else run_agy_main 2>&1; RC=$?; fi
set -e
exit "$RC"
