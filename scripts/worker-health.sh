#!/usr/bin/env bash
# scripts/worker-health.sh — v0.2.0 deterministic pre-claim disk gate, single-session `agy -p`
# prompt contract, HTTP 401/403 worker-card quarantine, and post-exit `incomplete_exit` handler.
#
# Zero LLM tokens are consumed by supervision checks in this script.
# Provenance: Assisted by Google Antigravity (Gemini Carbon (High)) · 2026-12-31 · Ref: GBK-b9830292

HEADLESS_SINGLE_SESSION_RULE="Headless Single-Session Rule (CRITICAL): You are running in non-interactive single-session mode (\`agy -p\`). Ending your turn terminates the process immediately with no wakeup. Never yield a turn while any background command or task is still running. Execute test suites and build gates synchronously (or poll task status within the same turn until completion), and always transition the card (\`done\`, \`review\`, or \`blocked\`) before emitting your final message."

probe_host_disk_usage() {
  local check_path="${WORKER_DISK_CHECK_PATH:-${TARGET_REPO_DIR:-${LOG_DIR:-/}}}"
  [[ -e "$check_path" ]] || check_path="/"
  DISK_FREE_MB=10240
  DISK_USED_PCT=10
  eval "$(
    WORKER_DISK_CHECK_PATH="$check_path" \
    WORKER_TEST_DISK_FREE_MB="${WORKER_TEST_DISK_FREE_MB:-}" \
    WORKER_TEST_DISK_USED_PCT="${WORKER_TEST_DISK_USED_PCT:-}" \
    WORKER_TEST_DISK_STATE_FILE="${WORKER_TEST_DISK_STATE_FILE:-}" \
    "$PYTHON_BIN" - << 'PYEOF' 2>/dev/null || true
import os, shlex
from pathlib import Path

check_p = os.environ.get("WORKER_DISK_CHECK_PATH") or "/"
ov_free = (os.environ.get("WORKER_TEST_DISK_FREE_MB") or "").strip()
ov_pct = (os.environ.get("WORKER_TEST_DISK_USED_PCT") or "").strip()
state_f = (os.environ.get("WORKER_TEST_DISK_STATE_FILE") or "").strip()
free_mb, used_pct = 10240, 10
try:
    st = os.statvfs(check_p)
    tot = st.f_blocks * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    free_mb = int(avail // (1024 * 1024))
    if tot > 0:
        used_pct = int(round(((tot - avail) * 100.0) / tot))
except OSError:
    pass
if ov_free.lstrip("-").isdigit():
    free_mb = max(0, int(ov_free))
if ov_pct.lstrip("-").isdigit():
    used_pct = max(0, min(100, int(ov_pct)))
if state_f and Path(state_f).is_file():
    parts = Path(state_f).read_text(encoding="utf-8", errors="replace").split()
    if len(parts) >= 1 and parts[0].lstrip("-").isdigit():
        free_mb = max(0, int(parts[0]))
    if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
        used_pct = max(0, min(100, int(parts[1])))
print("DISK_FREE_MB=" + shlex.quote(str(free_mb)))
print("DISK_USED_PCT=" + shlex.quote(str(used_pct)))
PYEOF
  )"
}

worker_disk_is_breached() {
  local min_mb="${MIN_FREE_DISK_MB:-500}"
  local max_pct="${MAX_DISK_USED_PCT:-90}"
  [[ "$min_mb" =~ ^[0-9]+$ ]] || min_mb=500
  [[ "$max_pct" =~ ^[0-9]+$ ]] || max_pct=90
  if (( min_mb > 0 && DISK_FREE_MB < min_mb )); then
    return 0
  fi
  if (( max_pct > 0 && max_pct < 100 && DISK_USED_PCT > max_pct )); then
    return 0
  fi
  return 1
}

worker_preclaim_disk_gate() {
  probe_host_disk_usage
  if ! worker_disk_is_breached; then
    if [[ "${HB_DEGRADED_REASON:-}" == "disk_low" ]]; then
      HB_DEGRADED_REASON=""
    fi
    return 0
  fi

  if [[ -n "${PRE_CLAIM_CLEANUP_HOOK:-}" && "${DISK_CLEANUP_RAN:-0}" != "1" ]]; then
    DISK_CLEANUP_RAN=1
    echo "[$(date -Iseconds)] Disk threshold breached (free=${DISK_FREE_MB} MiB, used=${DISK_USED_PCT}%); running pre_claim_cleanup_hook once..."
    if command -v timeout >/dev/null 2>&1; then
      ( unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN; timeout 60 bash -c "$PRE_CLAIM_CLEANUP_HOOK" ) </dev/null 200>&- || true
    else
      ( unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN; bash -c "$PRE_CLAIM_CLEANUP_HOOK" ) </dev/null 200>&- || true
    fi
    refresh_telemetry
    probe_host_disk_usage
    if ! worker_disk_is_breached; then
      HB_DEGRADED_REASON=""
      HB_DEFER_REASON=""
      send_heartbeat idle --defer-reason "" --degraded-reason "" \
        --last-action "Recovered disk via cleanup hook (${DISK_FREE_MB} MiB free, ${DISK_USED_PCT}% used)" >/dev/null || true
      return 0
    fi
  fi

  HB_DEFER_REASON="disk_low"
  HB_DEGRADED_REASON="disk_low"
  echo "[$(date -Iseconds)] Deferring claim (disk_low): free=${DISK_FREE_MB} MiB (< ${MIN_FREE_DISK_MB:-500} MiB) or used=${DISK_USED_PCT}% (> ${MAX_DISK_USED_PCT:-90}%)."
  send_heartbeat idle --defer-reason disk_low --degraded-reason disk_low \
    --last-action "Paused claims (disk_low): ${DISK_FREE_MB} MiB free, ${DISK_USED_PCT}% used" >/dev/null || true
  return 1
}

worker_quarantine_cache_file() {
  local safe_wid="${WORKER_ID//[^A-Za-z0-9_.-]/_}"
  printf '%s/.quarantine_%s.json\n' "${LOG_DIR%/}" "$safe_wid"
}

worker_record_local_quarantine() {
  local cid="$1" code="${2:-403}" reason="${3:-auth_mismatch}"
  local qfile
  qfile="$(worker_quarantine_cache_file)"
  "$PYTHON_BIN" - "$qfile" "$cid" "$WORKER_ID" "$code" "$reason" << 'PYEOF' 2>/dev/null || true
import json, sys, time
from pathlib import Path

p = Path(sys.argv[1])
cid, wid, code, reason = sys.argv[2], sys.argv[3], int(sys.argv[4] or 403), sys.argv[5][:240]
try:
    data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    if not isinstance(data, dict):
        data = {}
except Exception:
    data = {}
data[cid] = {"task_id": cid, "worker_id": wid, "http_status": code, "reason": reason, "at": int(time.time())}
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps(data, indent=2), encoding="utf-8")
PYEOF
}

worker_detect_run_auth_http_error() {
  DETECTED_AUTH_CODE="${LAST_CLI_HTTP_AUTH_ERR:-}"
  DETECTED_AUTH_REASON="${LAST_CLI_HTTP_AUTH_MSG:-}"
  if [[ -z "$DETECTED_AUTH_CODE" && -s "${RUN_LOG:-}" ]]; then
    eval "$("$PYTHON_BIN" - "$RUN_LOG" << 'PYEOF' 2>/dev/null || true
import re, shlex, sys
from pathlib import Path

try:
    lines = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()[-80:]
except OSError:
    lines = []
pat = re.compile(r"(?:Error:\s*HTTP\s*(401|403)\s*:\s*(.+)|ERROR\s*\[HTTP\s*(401|403)\][^\n]*?:\s*(.+))", re.IGNORECASE)
code, msg = "", ""
for ln in reversed(lines):
    m = pat.search(ln)
    if m:
        code = m.group(1) or m.group(3) or "403"
        msg = (m.group(2) or m.group(4) or ln).strip()[:240]
        break
if code:
    print("DETECTED_AUTH_CODE=" + shlex.quote(code))
    print("DETECTED_AUTH_REASON=" + shlex.quote(msg))
PYEOF
    )"
  fi
  [[ -n "$DETECTED_AUTH_CODE" ]]
}

worker_parse_incomplete_exit_log() {
  local log_path="${1:-}"
  IE_BG_COUNT=0
  IE_LAST_MSG=""
  [[ -s "$log_path" ]] || return 0
  eval "$("$PYTHON_BIN" - "$log_path" << 'PYEOF' 2>/dev/null || true
import re, shlex, sys
from pathlib import Path

try:
    raw = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
except OSError:
    raw = ""
lines = raw.splitlines()
bg_re = re.compile(
    r"(?:Tool is running as a background task|background task with task id|running in (?:the )?background|\[bg_task\])",
    re.IGNORECASE,
)
bg_cnt = sum(1 for ln in lines if bg_re.search(ln))
skip_re = re.compile(r"^\s*\[[0-9T:+-]+\]\s*(?:agy-adapter|claude-adapter|codex-adapter|WARN:|ERROR\b)", re.IGNORECASE)
last_msg = ""
for ln in reversed(lines):
    s = ln.strip()
    if not s or skip_re.search(s):
        continue
    last_msg = s[:360]
    break
print("IE_BG_COUNT=" + shlex.quote(str(bg_cnt)))
print("IE_LAST_MSG=" + shlex.quote(last_msg))
PYEOF
  )"
}

worker_handle_post_exit() {
  POST_EXIT_HANDLED=0
  POST_EXIT_ABORT_DRAIN=0
  local still_held=0
  if [[ "$CLAIM_KIND" == "review" ]]; then
    if [[ "$FINAL_STATUS" == "review" && "$(printf '%s' "$FINAL_REVIEWER" | tr '[:upper:]' '[:lower:]')" == "$(printf '%s' "$WORKER_ID" | tr '[:upper:]' '[:lower:]')" ]]; then
      still_held=1
    fi
  elif [[ "$FINAL_STATUS" == "running" ]] || { [[ -z "$FINAL_STATUS" ]] && worker_detect_run_auth_http_error; }; then
    still_held=1
  fi
  (( still_held == 1 )) || return 0

  # Spec 2: HTTP 401/403 during card execution -> quarantine (card_id, worker_id), never retry blindly
  if worker_detect_run_auth_http_error; then
    echo "[$(date -Iseconds)] Quarantining (${CARD_ID}, ${WORKER_ID}) after HTTP ${DETECTED_AUTH_CODE} auth/scope mismatch: ${DETECTED_AUTH_REASON}" >&2
    worker_record_local_quarantine "$CARD_ID" "$DETECTED_AUTH_CODE" "$DETECTED_AUTH_REASON"
    run_board_cli_action quarantine "$CARD_ID" --worker-id "$WORKER_ID" \
      --http-status "$DETECTED_AUTH_CODE" ${RUN_ID:+--run-id "$RUN_ID"} \
      --reason "${DETECTED_AUTH_REASON:-HTTP ${DETECTED_AUTH_CODE} auth mismatch}" || true
    FINAL_STATUS="blocked (auth_mismatch)"
    HB_DEGRADED_REASON="auth_mismatch"
    POST_EXIT_HANDLED=1
    [[ "$DETECTED_AUTH_CODE" == "401" ]] && POST_EXIT_ABORT_DRAIN=1
    return 0
  fi

  # Spec 1: Premature headless exit (exit=0 while card is still running) -> record incomplete_exit with 2-retry cap
  if [[ "$CLAIM_KIND" != "review" && "$FINAL_STATUS" == "running" && "$ADAPTER_EXIT" -eq 0 ]]; then
    worker_parse_incomplete_exit_log "$RUN_LOG"
    local ie_tail ie_out ie_status=""
    ie_tail="$(extract_redacted_log_tail "$RUN_LOG")"
    ie_out="$(run_board_cli_json --json incomplete-exit "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} \
      --worker-id "$WORKER_ID" --harness "$WORKER_HARNESS" \
      --bg-task-count "$IE_BG_COUNT" --last-message "$IE_LAST_MSG" \
      --exit-code "$ADAPTER_EXIT" --max-auto-retries "${WORKER_MAX_AUTO_RETRIES:-2}" \
      ${ie_tail:+--log-tail "$ie_tail"})"
    ie_status="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("status",""))' <<< "$ie_out" 2>/dev/null || echo "")"
    if [[ -n "$ie_status" ]]; then
      echo "[$(date -Iseconds)] Post-run verification: ${CARD_ID} exited 0 without transition (bg_tasks=${IE_BG_COUNT}) -> ${ie_status}."
      FINAL_STATUS="$ie_status (incomplete_exit)"
      POST_EXIT_HANDLED=1
      return 0
    fi
    if worker_detect_run_auth_http_error; then
      worker_record_local_quarantine "$CARD_ID" "$DETECTED_AUTH_CODE" "$DETECTED_AUTH_REASON"
      run_board_cli_action quarantine "$CARD_ID" --worker-id "$WORKER_ID" \
        --http-status "$DETECTED_AUTH_CODE" ${RUN_ID:+--run-id "$RUN_ID"} \
        --reason "${DETECTED_AUTH_REASON:-HTTP ${DETECTED_AUTH_CODE} auth mismatch}" || true
      FINAL_STATUS="blocked (auth_mismatch)"
      POST_EXIT_HANDLED=1
      [[ "$DETECTED_AUTH_CODE" == "401" ]] && POST_EXIT_ABORT_DRAIN=1
      return 0
    fi
  fi
}
