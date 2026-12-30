#!/usr/bin/env bash
# scripts/adapter-timeout.sh — Shared bounded-execution timeout helper for adapters/*.sh.
# Safe to source under `set -euo pipefail`.
#
# Resolves per-adapter timeout precedence:
#   <ADAPTER_UPPER>_TIMEOUT_SEC -> ADAPTER_TIMEOUT_SEC -> 1500 (0 disables timeout)
# Kill-after grace period:
#   ADAPTER_KILL_AFTER_SEC -> 30 (must be a positive integer; 0 is rejected because
#   GNU timeout treats --kill-after=0 as "never send SIGKILL").
#
# Exit contract:
#   - Normal timeout (SIGTERM): exit 124 with TIMEOUT log line
#   - Escalated timeout (SIGKILL after timeout + kill-after): normalized 137 -> 124
#   - Early SIGKILL/OOM (elapsed < timeout + kill-after): preserved as 137
#   - Other exit codes: passed through unchanged

ADAPTER_DEFAULT_TIMEOUT_SEC=1500
ADAPTER_DEFAULT_KILL_AFTER_SEC=30

find_timeout_bin() {
  command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || true
}

resolve_adapter_timeout() {
  local adapter_name="$1"
  local upper_name var_name raw_adapter raw_global raw_kill warn_parts=()
  upper_name="$(printf '%s' "$adapter_name" | tr '[:lower:]-' '[:upper:]_')"
  var_name="${upper_name}_TIMEOUT_SEC"
  raw_adapter="${!var_name:-}"
  raw_global="${ADAPTER_TIMEOUT_SEC:-}"
  raw_kill="${ADAPTER_KILL_AFTER_SEC:-}"

  ADAPTER_EFF_TIMEOUT_SEC="$ADAPTER_DEFAULT_TIMEOUT_SEC"
  if [[ -n "$raw_adapter" ]]; then
    if [[ "$raw_adapter" =~ ^[0-9]+$ ]]; then
      ADAPTER_EFF_TIMEOUT_SEC=$((10#$raw_adapter))
    else
      warn_parts+=("invalid ${var_name}='${raw_adapter}'; using default ${ADAPTER_DEFAULT_TIMEOUT_SEC}s")
    fi
  elif [[ -n "$raw_global" ]]; then
    if [[ "$raw_global" =~ ^[0-9]+$ ]]; then
      ADAPTER_EFF_TIMEOUT_SEC=$((10#$raw_global))
    else
      warn_parts+=("invalid ADAPTER_TIMEOUT_SEC='${raw_global}'; using default ${ADAPTER_DEFAULT_TIMEOUT_SEC}s")
    fi
  fi

  ADAPTER_EFF_KILL_AFTER_SEC="$ADAPTER_DEFAULT_KILL_AFTER_SEC"
  if [[ -n "$raw_kill" ]]; then
    if [[ "$raw_kill" =~ ^[0-9]+$ ]] && (( 10#$raw_kill > 0 )); then
      ADAPTER_EFF_KILL_AFTER_SEC=$((10#$raw_kill))
    else
      warn_parts+=("invalid ADAPTER_KILL_AFTER_SEC='${raw_kill}' (must be >0); using default ${ADAPTER_DEFAULT_KILL_AFTER_SEC}s")
    fi
  fi

  ADAPTER_TIMEOUT_WARN=""
  if (( ${#warn_parts[@]} > 0 )); then
    local IFS='; '
    ADAPTER_TIMEOUT_WARN="${warn_parts[*]}"
  fi
}

adapter_timeout_label() {
  local timeout_sec="$1"
  if (( timeout_sec == 0 )); then
    printf 'off'
  elif [[ -z "$(find_timeout_bin)" ]]; then
    printf 'disabled(no-timeout-bin)'
  else
    printf '%ss' "$timeout_sec"
  fi
}

run_with_adapter_timeout() {
  local adapter_name="$1"
  local timeout_sec="$2"
  shift 2
  if [[ "${1:-}" == "--" ]]; then
    shift
  fi

  local kill_after="${ADAPTER_EFF_KILL_AFTER_SEC:-$ADAPTER_DEFAULT_KILL_AFTER_SEC}"
  local tbin=""
  local cmd=()
  if (( timeout_sec > 0 )); then
    tbin="$(find_timeout_bin)"
    if [[ -n "$tbin" ]]; then
      # Short flags (-s/-k) work across GNU timeout, gtimeout, macOS/BSD timeout, and BusyBox.
      # Never pass --foreground so timeout creates a process group and cleans up bash -c children.
      cmd=("$tbin" -s TERM -k "$kill_after" "$timeout_sec" "$@")
    else
      echo "[$(date -Iseconds)] ${adapter_name}-adapter WARN: timeout/gtimeout not found; running without timeout"
      cmd=("$@")
    fi
  else
    cmd=("$@")
  fi

  local start_s="$SECONDS" rc=0
  { "${cmd[@]}" 2>&3 3>&-; } 3>&2 2>/dev/null || rc=$?
  local elapsed=$(( SECONDS - start_s ))

  if (( timeout_sec > 0 )) && [[ -n "$tbin" ]]; then
    if [[ "$rc" -eq 137 ]] && (( elapsed >= timeout_sec + kill_after )); then
      echo "[$(date -Iseconds)] ${adapter_name}-adapter TIMEOUT after ${timeout_sec}s (SIGKILL after ${kill_after}s grace, exit=124)"
      rc=124
    elif [[ "$rc" -eq 124 ]]; then
      echo "[$(date -Iseconds)] ${adapter_name}-adapter TIMEOUT after ${timeout_sec}s (exit=124)"
    fi
  fi
  return "$rc"
}

_run_adapter_cmd_inner() {
  local adapter_name="$1" bin_label="$2" flags_label="$3" timeout_sec="$4"
  shift 4
  if [[ "${1:-}" == "--" ]]; then
    shift
  fi
  [[ -n "${ADAPTER_TIMEOUT_WARN:-}" ]] && echo "[$(date -Iseconds)] ${adapter_name}-adapter WARN: ${ADAPTER_TIMEOUT_WARN}"
  echo "[$(date -Iseconds)] ${adapter_name}-adapter start card=${CARD_ID:-unknown} bin=${bin_label} timeout=$(adapter_timeout_label "$timeout_sec") flags=${flags_label}"
  local rc=0
  run_with_adapter_timeout "$adapter_name" "$timeout_sec" -- "$@" || rc=$?
  echo "[$(date -Iseconds)] ${adapter_name}-adapter exit=${rc}"
  return "$rc"
}

run_adapter_cmd() {
  local adapter_name="$1" bin_label="$2" flags_label="$3" timeout_sec="$4"
  shift 4
  if [[ "${1:-}" == "--" ]]; then
    shift
  fi
  local rc=0 had_e=0
  case "$-" in *e*) had_e=1 ;; esac
  set +e
  if [[ -n "${RUN_LOG:-}" ]]; then
    _run_adapter_cmd_inner "$adapter_name" "$bin_label" "$flags_label" "$timeout_sec" -- "$@" 2>&1 | tee -a "$RUN_LOG"
    rc="${PIPESTATUS[0]}"
  else
    _run_adapter_cmd_inner "$adapter_name" "$bin_label" "$flags_label" "$timeout_sec" -- "$@" 2>&1
    rc=$?
  fi
  (( had_e )) && set -e
  return "$rc"
}
