#!/usr/bin/env bash
# scripts/worker-auth-telemetry.sh — Telemetry, defer_reason, loud HTTP 403 CLI wrappers,
# S9 redacted log_tail extraction, and throttled exit-78 pre-claim auth gate for agent-worker.sh.
#
# Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [design/plan],
# Gemini Helium (High) [build] | 2026-12-30T22:14:00Z | Ref: GBK-df56ba25

get_mem_avail_mb() {
  awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo "2048"
}

collect_host_telemetry() {
  REPO_DIR="$REPO_DIR" "$PYTHON_BIN" - << 'PYEOF'
import json, os, re, shutil
from pathlib import Path
from urllib.request import urlopen

meta = {"supports_install_v1": True}
meta["cgroup_version"] = 2 if Path("/sys/fs/cgroup/cgroup.controllers").is_file() else 1
try:
    init_py = Path(os.environ.get("REPO_DIR", ".")).joinpath("board/__init__.py")
    mv = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_py.read_text(encoding="utf-8"))
    if mv:
        meta["worker_version"] = mv.group(1)
except OSError:
    pass

swap_mb = 0
try:
    for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("SwapTotal:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                swap_mb = int(parts[1]) // 1024
            break
except OSError:
    pass
meta["swap_total_mb"] = swap_mb

disk_p = os.environ.get("WORKER_DISK_CHECK_PATH") or os.environ.get("TARGET_REPO_DIR") or os.environ.get("REPO_DIR") or "/"
try:
    st_d = os.statvfs(disk_p if os.path.exists(disk_p) else "/")
    d_tot, d_av = st_d.f_blocks * st_d.f_frsize, st_d.f_bavail * st_d.f_frsize
    meta["disk_free_mb"] = int(d_av // (1024 * 1024))
    meta["disk_used_pct"] = int(round(((d_tot - d_av) * 100.0) / d_tot)) if d_tot > 0 else 0
except OSError:
    pass
if (os.environ.get("WORKER_TEST_DISK_FREE_MB") or "").strip().lstrip("-").isdigit():
    meta["disk_free_mb"] = max(0, int(os.environ["WORKER_TEST_DISK_FREE_MB"]))
if (os.environ.get("WORKER_TEST_DISK_USED_PCT") or "").strip().lstrip("-").isdigit():
    meta["disk_used_pct"] = max(0, min(100, int(os.environ["WORKER_TEST_DISK_USED_PCT"])))
st_file = (os.environ.get("WORKER_TEST_DISK_STATE_FILE") or "").strip()
if st_file and Path(st_file).is_file():
    pts = Path(st_file).read_text(encoding="utf-8", errors="replace").split()
    if len(pts) >= 1 and pts[0].lstrip("-").isdigit():
        meta["disk_free_mb"] = max(0, int(pts[0]))
    if len(pts) >= 2 and pts[1].lstrip("-").isdigit():
        meta["disk_used_pct"] = max(0, min(100, int(pts[1])))

heap_mb = None
node_opts = os.environ.get("NODE_OPTIONS", "")
m = re.search(r"--max-old-space-size=(\d+)", node_opts)
if m:
    heap_mb = int(m.group(1))
elif (os.environ.get("AGY_HEAP_CAP_MB") or "").isdigit():
    heap_mb = int(os.environ["AGY_HEAP_CAP_MB"])

agy_bin = ""
if shutil.which("agy-headless"):
    agy_bin = "agy-headless"
elif shutil.which("agy"):
    agy_bin = "agy"
if agy_bin:
    meta["agy_bin"] = agy_bin

defer_reason = ""
avmc_url = os.environ.get("AVMC_STATUS_URL", "http://127.0.0.1:8765/api/status").strip()
enforce = os.environ.get("AVMC_ADMISSION_ENFORCE", "1") != "0"
if avmc_url and avmc_url.lower() not in ("0", "off", "false", "none"):
    try:
        with urlopen(avmc_url, timeout=1) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    prof = data.get("system_profile") or {}
                    rec = prof.get("recommended") or {}
                    eff = prof.get("effective") or {}
                    if rec.get("tier"):
                        meta["avmc_tier"] = str(rec["tier"])
                    if heap_mb is None and isinstance(eff.get("heap_cap_mb"), int):
                        heap_mb = eff["heap_cap_mb"]
                    iss_sum = data.get("issues_summary") or {}
                    if isinstance(iss_sum.get("open_count"), int):
                        meta["avmc_open_issues"] = iss_sum["open_count"]
                    if enforce:
                        for iss in data.get("issues") or []:
                            if (
                                isinstance(iss, dict)
                                and iss.get("status") == "open"
                                and iss.get("severity") == "danger"
                                and iss.get("fingerprint") in ("live:ram_pressure", "live:disk_pressure")
                            ):
                                defer_reason = str(iss.get("title") or iss.get("fingerprint"))
                                break
    except Exception:
        pass

if heap_mb is not None:
    meta["node_heap_cap_mb"] = heap_mb

print(json.dumps({"meta": meta, "defer_reason": defer_reason}))
PYEOF
}

refresh_telemetry() {
  MEM_MB="$(get_mem_avail_mb)"
  TELEMETRY_JSON="$(collect_host_telemetry 2>/dev/null || echo '{"meta":{},"defer_reason":""}')"
  WORKER_META_JSON="{}"
  AVMC_DEFER_REASON=""
  eval "$("$PYTHON_BIN" -c 'import json,shlex,sys
d=json.loads(sys.stdin.read() or "{}")
print("WORKER_META_JSON=" + shlex.quote(json.dumps(d.get("meta") or {})))
print("AVMC_DEFER_REASON=" + shlex.quote(str(d.get("defer_reason") or "")))' <<< "$TELEMETRY_JSON" 2>/dev/null || true)"
  HB_DEFER_REASON=""
  if [[ -z "${PRE_CLAIM_CLEANUP_HOOK:-}" ]] && declare -F probe_host_disk_usage >/dev/null 2>&1; then
    probe_host_disk_usage
    if worker_disk_is_breached; then
      HB_DEGRADED_REASON="disk_low"
      HB_DEFER_REASON="disk_low"
    elif [[ "${HB_DEGRADED_REASON:-}" == "disk_low" ]]; then
      HB_DEGRADED_REASON=""
    fi
  fi
  if (( MEM_MB < MIN_MEM_MB )); then
    HB_DEFER_REASON="low_mem"
  elif [[ -n "$AVMC_DEFER_REASON" ]]; then
    HB_DEFER_REASON="avmc_pressure"
  fi
}

_redact_cli_err() {
  local raw="$1"
  "$PYTHON_BIN" - "$raw" << 'PYEOF' 2>/dev/null || printf '%s' "${raw:0:300}"
import re, sys
s = (sys.argv[1] or "").strip()
s = re.sub(r"\b(?:ab[tior]_[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{10,})\b", "[REDACTED]", s)
s = re.sub(r"(\bBearer\s+)[^\s'\"]+", r"\1[REDACTED]", s, flags=re.IGNORECASE)
s = re.sub(r"((?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)=)[^\s'\"]+", r"\1[REDACTED]", s, flags=re.IGNORECASE)
s = re.sub(r"\s+", " ", s)
print(s[:400])
PYEOF
}

_log_cli_failure() {
  local rc="$1" err_file="$2"
  shift 2
  local cmd_label="${1:-cli}"
  shift || true
  if [[ "$cmd_label" == "--json" || "$cmd_label" == "--url" ]]; then
    cmd_label="${*:-cli}"
    cmd_label="${cmd_label%% *}"
  fi
  local err_text=""
  [[ -f "$err_file" ]] && err_text="$(cat "$err_file" 2>/dev/null || true)"
  [[ -z "$err_text" ]] && return 0
  local clean_err
  clean_err="$(_redact_cli_err "$err_text")"
  local line=""
  if printf '%s' "$err_text" | grep -qiE 'HTTP 401|\b401\b.*unauthorized'; then
    LAST_CLI_HTTP_AUTH_ERR="401"
    LAST_CLI_HTTP_AUTH_MSG="$clean_err"
    line="[$(date -Iseconds)] ERROR [HTTP 401] agent-board ${cmd_label} rejected (worker=${WORKER_ID:-unknown}): ${clean_err}"
    echo "$line" >&2
    [[ -n "${RUN_LOG:-}" ]] && { echo "$line" >> "$RUN_LOG" 2>/dev/null || true; }
  elif printf '%s' "$err_text" | grep -qiE 'HTTP 403|\b403\b.*forbidden|not authorized'; then
    LAST_CLI_HTTP_AUTH_ERR="403"
    LAST_CLI_HTTP_AUTH_MSG="$clean_err"
    line="[$(date -Iseconds)] ERROR [HTTP 403] agent-board ${cmd_label} rejected (worker=${WORKER_ID:-unknown}): ${clean_err}"
    echo "$line" >&2
    if [[ -n "${RUN_LOG:-}" ]]; then
      echo "$line" >> "$RUN_LOG" 2>/dev/null || true
    fi
  elif [[ "$rc" -ne 0 ]]; then
    line="[$(date -Iseconds)] WARN [exit=${rc}] agent-board ${cmd_label} failed (worker=${WORKER_ID:-unknown}): ${clean_err}"
    echo "$line" >&2
  fi
}

run_board_cli() {
  if [[ -n "${WORKER_BOARD_TOKEN:-}" ]]; then
    AGENT_BOARD_TOKEN="$WORKER_BOARD_TOKEN" "$REAL_BOARD_CLI" "$@"
  else
    "$REAL_BOARD_CLI" "$@"
  fi
}

run_board_cli_json() {
  local err_file out rc=0
  err_file="$(mktemp 2>/dev/null || echo "")"
  if [[ -n "$err_file" ]]; then
    out="$(run_board_cli "$@" 2>"$err_file")" || rc=$?
    if [[ "$rc" -ne 0 || -s "$err_file" ]]; then
      _log_cli_failure "$rc" "$err_file" "$@"
    fi
    rm -f "$err_file"
  else
    out="$(run_board_cli "$@")" || rc=$?
  fi
  if [[ "$rc" -ne 0 || -z "$out" ]]; then
    echo "{}"
    return 0
  fi
  printf '%s\n' "$out"
}

run_board_cli_action() {
  local err_file rc=0
  err_file="$(mktemp 2>/dev/null || echo "")"
  if [[ -n "$err_file" ]]; then
    run_board_cli "$@" >/dev/null 2>"$err_file" || rc=$?
    if [[ "$rc" -ne 0 || -s "$err_file" ]]; then
      _log_cli_failure "$rc" "$err_file" "$@"
    fi
    rm -f "$err_file"
  else
    run_board_cli "$@" >/dev/null || rc=$?
  fi
  return "$rc"
}

extract_redacted_log_tail() {
  local log_path="${1:-}"
  [[ -s "$log_path" ]] || return 0
  "$PYTHON_BIN" - "$log_path" << 'PYEOF' 2>/dev/null || true
import re, sys
from pathlib import Path
try:
    lines = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
except OSError:
    lines = []
text = "\n".join(lines).strip()
if not text:
    sys.exit(0)
def _strip_q(m):
    base, q = m.group("base"), m.group("query")
    nxt = m.string[m.end():m.end() + 1]
    punct = ""
    if nxt != "#":
        while q and q[-1] in ".,;:!":
            punct = q[-1] + punct
            q = q[:-1]
    return base + punct
text = re.sub(r"(?P<base>https?://[^\s<>\"'()\[\]?#]+)\?(?P<query>[^\s<>\"'()\[\]#]*)", _strip_q, text, flags=re.IGNORECASE)
text = re.sub(r"\b(?:ab[tior]_[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{10,})\b", "[REDACTED]", text)
text = re.sub(r"(?<![A-Za-z0-9])JOIN-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}(?![A-Za-z0-9])", "JOIN-***", text, flags=re.IGNORECASE)
text = re.sub(r"(\bBearer\s+)[^\s'\"]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
text = re.sub(r"((?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)=)[^\s'\"]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
text = re.sub(r"(--[A-Za-z0-9_-]*(?:token|api-key|secret|password)(?:=|\s+))[^\s'\"]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
print(text[-1500:])
PYEOF
}

resolve_worker_adapter() {
  local adapter_name="$WORKER_HARNESS"
  if [[ "$adapter_name" == "agy-headless" ]]; then
    adapter_name="agy"
  fi
  ADAPTER="$REPO_DIR/adapters/${adapter_name}.sh"
  if [[ ! -x "$ADAPTER" && -n "${HB_HARNESS_ADAPTER:-}" && -x "$REPO_DIR/adapters/${HB_HARNESS_ADAPTER}.sh" ]]; then
    ADAPTER="$REPO_DIR/adapters/${HB_HARNESS_ADAPTER}.sh"
  fi
  if [[ ! -x "$ADAPTER" ]]; then
    ADAPTER="$REPO_DIR/adapters/custom.sh"
  fi
}

worker_auth_recheck_file() {
  local safe_wid="${WORKER_ID//[^A-Za-z0-9_.-]/_}"
  printf '%s/.auth_recheck_%s.ts\n' "${LOG_DIR%/}" "$safe_wid"
}

worker_record_auth_check_ts() {
  local f
  f="$(worker_auth_recheck_file)"
  mkdir -p "$LOG_DIR" 2>/dev/null || true
  printf '%s\n' "$(date +%s)" > "$f" 2>/dev/null || true
}

worker_preclaim_auth_gate() {
  [[ "${ADAPTER_AUTH_CHECK:-1}" == "0" ]] && return 0
  local interval="${WORKER_AUTH_RECHECK_INTERVAL_SEC:-900}"
  if ! [[ "$interval" =~ ^[0-9]+$ ]]; then interval=900; fi
  local ts_file now last_ts=0 elapsed=0 rc=0
  ts_file="$(worker_auth_recheck_file)"
  now="$(date +%s)"
  if [[ -f "$ts_file" ]]; then
    last_ts="$(cat "$ts_file" 2>/dev/null || echo 0)"
    [[ "$last_ts" =~ ^[0-9]+$ ]] || last_ts=0
  fi
  elapsed=$(( now - last_ts ))

  if [[ "${SERVER_AUTH_STATE:-ok}" == "needs_signin" ]]; then
    if [[ "${AUTH_RECHECK_REQUESTED:-0}" != "1" ]] && { (( elapsed < interval )) || (( ${AUTH_RECHECK_RETRY_AFTER:-0} > 0 )); }; then
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' auth_state=needs_signin; recheck throttled (elapsed=${elapsed}s, retry_after=${AUTH_RECHECK_RETRY_AFTER:-0}s). Skipping claim."
      return 78
    fi
    worker_record_auth_check_ts
    ( unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN; bash "$ADAPTER" --auth-check ) || rc=$?
    if [[ "$rc" -eq 0 ]]; then
      local rc_out new_state=""
      rc_out="$(send_heartbeat idle --auth-state ok --last-action "Local auth recheck passed")"
      new_state="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("auth_state",""))' <<< "$rc_out" 2>/dev/null || echo "")"
      if [[ "$new_state" == "ok" ]]; then
        SERVER_AUTH_STATE="ok"
        AUTH_RECHECK_REQUESTED="0"
        AUTH_RECHECK_RETRY_AFTER="0"
        return 0
      fi
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' local auth check passed but server kept auth_state=${new_state:-needs_signin} (throttled)."
      return 78
    fi
    echo "[$(date -Iseconds)] Worker '${WORKER_ID}' local auth recheck failed (exit=78); sign-in still required." >&2
    send_heartbeat idle --auth-state needs_signin --last-action "Local auth recheck failed (exit=78); sign-in required" >/dev/null || true
    return 78
  fi

  ( unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN; bash "$ADAPTER" --auth-check ) || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    worker_record_auth_check_ts
    echo "[$(date -Iseconds)] Worker '${WORKER_ID}' pre-claim auth check failed (exit=78, harness=${WORKER_HARNESS}); marking needs_signin without claiming." >&2
    send_heartbeat idle --auth-state needs_signin --last-action "Pre-claim auth check failed (exit=78); sign-in required" >/dev/null || true
    SERVER_AUTH_STATE="needs_signin"
    return 78
  fi
  return 0
}
