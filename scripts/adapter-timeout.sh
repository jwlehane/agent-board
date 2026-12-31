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
# Uses an inline Python 3 stdlib process-group supervisor (`start_new_session=True`,
# `os.killpg`) when available so SIGTERM/SIGKILL reliably reach the entire process
# group including backgrounded `bash -c` children and SIGTERM-ignoring grandchildren
# across platforms (including Ubuntu 26.04 uutils `timeout`). Falls back to
# `timeout`/`gtimeout` if Python 3 is unavailable.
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

find_python_bin() {
  if [[ -n "${PYTHON_BIN:-}" && -x "${PYTHON_BIN}" ]]; then
    printf '%s\n' "${PYTHON_BIN}"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  elif [[ -x /usr/bin/python3 ]]; then
    printf '%s\n' "/usr/bin/python3"
  fi
}

_ADAPTER_TIMEOUT_PY='
import datetime, os, signal, subprocess, sys, time

class _Interrupted(BaseException):
    def __init__(self, signum):
        self.signum = signum

def ts():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")

def pgrp_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False

def finish_pgrp(pgid, proc, kill_after):
    deadline = time.monotonic() + kill_after
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        if proc.poll() is None:
            try:
                proc.wait(timeout=min(rem, 0.05))
            except subprocess.TimeoutExpired:
                pass
        else:
            if not pgrp_alive(pgid):
                return False
            time.sleep(min(rem, 0.02))
    if proc.poll() is None or pgrp_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        kill_deadline = time.monotonic() + 2.0
        while pgrp_alive(pgid) and time.monotonic() < kill_deadline:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        return True
    return False

def send_term(pgid, proc):
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    if proc.poll() is None:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass

def main():
    adapter = sys.argv[1]
    timeout_sec = int(sys.argv[2])
    kill_after = int(sys.argv[3])
    cmd = sys.argv[4:]
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    proc = None
    def _on_sig(signum, _frame):
        raise _Interrupted(signum)
    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    try:
        try:
            proc = subprocess.Popen(cmd, start_new_session=True)
        except FileNotFoundError as exc:
            print(f"{adapter}-adapter: {exc}", file=sys.stderr, flush=True)
            sys.exit(127)
        except OSError as exc:
            print(f"{adapter}-adapter: {exc}", file=sys.stderr, flush=True)
            sys.exit(126)
        pgid = proc.pid
        rc = proc.wait(timeout=timeout_sec)
        sys.exit(128 + (-rc) if rc < 0 else rc)
    except subprocess.TimeoutExpired:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        send_term(pgid, proc)
        escalated = finish_pgrp(pgid, proc, kill_after)
        if escalated:
            print(f"[{ts()}] {adapter}-adapter TIMEOUT after {timeout_sec}s (SIGKILL after {kill_after}s grace, exit=124)", flush=True)
        else:
            print(f"[{ts()}] {adapter}-adapter TIMEOUT after {timeout_sec}s (exit=124)", flush=True)
        sys.exit(124)
    except _Interrupted as exc:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if proc is not None:
            send_term(proc.pid, proc)
            finish_pgrp(proc.pid, proc, kill_after)
        sys.exit(128 + exc.signum)

main()
'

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
  elif [[ -z "$(find_python_bin)" && -z "$(find_timeout_bin)" ]]; then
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
  local pybin="" tbin="" rc=0
  if (( timeout_sec > 0 )); then
    pybin="$(find_python_bin)"
    if [[ -n "$pybin" ]]; then
      "$pybin" -I -c "$_ADAPTER_TIMEOUT_PY" "$adapter_name" "$timeout_sec" "$kill_after" -- "$@" || rc=$?
      return "$rc"
    fi
    tbin="$(find_timeout_bin)"
    if [[ -n "$tbin" ]]; then
      # Fallback when Python 3 is unavailable. Short flags (-s/-k) work across GNU/BSD/BusyBox timeout.
      local start_s="$SECONDS"
      { "$tbin" -s TERM -k "$kill_after" "$timeout_sec" "$@" 2>&3 3>&-; } 3>&2 2>/dev/null || rc=$?
      local elapsed=$(( SECONDS - start_s ))
      if [[ "$rc" -eq 137 ]] && (( elapsed >= timeout_sec + kill_after )); then
        echo "[$(date -Iseconds)] ${adapter_name}-adapter TIMEOUT after ${timeout_sec}s (SIGKILL after ${kill_after}s grace, exit=124)"
        rc=124
      elif [[ "$rc" -eq 124 ]]; then
        echo "[$(date -Iseconds)] ${adapter_name}-adapter TIMEOUT after ${timeout_sec}s (exit=124)"
      fi
      return "$rc"
    fi
    echo "[$(date -Iseconds)] ${adapter_name}-adapter WARN: python3 and timeout/gtimeout not found; running without timeout"
  fi

  "$@" || rc=$?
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
