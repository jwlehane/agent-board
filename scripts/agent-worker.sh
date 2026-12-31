#!/usr/bin/env bash
# scripts/agent-worker.sh — Vendor-agnostic, fault-tolerant pull-worker for agent-board.
#
# Enforces:
#   1. Single-instance concurrency lock (flock) per worker ID
#   2. Worker heartbeat to the board (reports status, RAM, uptime; pulls remote pause/role updates)
#   3. Pre-claim MemAvailable safety floor (defers claiming on low-RAM VMs)
#   4. Atomic claim (`agent-board next --json`)
#   5. Background task-lease heartbeat loop during execution
#   6. Pluggable harness adapter (`adapters/<harness>.sh`: agy, claude, codex, aider, opencode, muse, custom)
#   7. Dead-man's switch: marks any card left in 'running' state as 'blocked --kind transient',
#      and gives back a pair-card review the agent left without a verdict
#
# Pair-tier cards: with PAIR_REVIEWS=1 (the default) this worker also reviews pair
# cards another agent built. It gets a reviewer prompt and closes with
# `agent-board review --approve|--changes|--release`. Set PAIR_REVIEWS=0 to only build.
#
# Provenance:
# - Assistant Involvement: Created with Google Antigravity Assistant
# - Timestamp: 2026-12-05T19:00:00Z
# - Origin Host: workstation
# - Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
set -euo pipefail

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")"
REPO_DIR="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"
REAL_BOARD_CLI="$REPO_DIR/scripts/agent-board"
BOARD_CLI="$REAL_BOARD_CLI"
WORKER_BOARD_TOKEN="${AGENT_BOARD_TOKEN:-}"
unset AGENT_BOARD_TOKEN
source "$REPO_DIR/scripts/worker-worktree.sh"
source "$REPO_DIR/scripts/worker-sandbox.sh"
source "$REPO_DIR/scripts/worker-auth-telemetry.sh"
source "$REPO_DIR/scripts/adapter-session.sh"
source "$REPO_DIR/scripts/worker-health.sh"
CFG_FILE="${AGENT_BOARD_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/agent-board/worker.json}"
FORCE_ENROLL=0
ENROLL_WAIT_SEC="${AGENT_BOARD_ENROLL_WAIT:-300}"
ENROLL_JOIN_CODE="${AGENT_BOARD_JOIN_CODE:-}"
CLI_BOARD_URL=""
CLI_WORKER_ID=""
CLI_USE_WORKTREE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --enroll) FORCE_ENROLL=1; shift ;;
    --wait) ENROLL_WAIT_SEC="$2"; shift 2 ;;
    --join-code) ENROLL_JOIN_CODE="$2"; FORCE_ENROLL=1; shift 2 ;;
    --url) CLI_BOARD_URL="$2"; shift 2 ;;
    --worker-id) CLI_WORKER_ID="$2"; shift 2 ;;
    --worktree) CLI_USE_WORKTREE=1; shift ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"

load_worker_json() {
  local override="${1:-0}"
  if [[ -f "$CFG_FILE" ]]; then
    eval "$("$PYTHON_BIN" - "$CFG_FILE" "$override" << 'PYEOF'
import json, shlex, sys
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8").read())
except Exception:
    d = {}
override = sys.argv[2] == "1"
mapping = {
    "board_url": "AGENT_BOARD_URL",
    "worker_id": "WORKER_ID",
    "harness": "WORKER_HARNESS",
    "repo_dir": "TARGET_REPO_DIR",
    "min_mem_mb": "MIN_MEM_MB",
    "heartbeat_sec": "HEARTBEAT_SEC",
    "custom_cmd": "CUSTOM_AGENT_CMD",
    "pair_reviews": "PAIR_REVIEWS",
    "max_cards_per_run": "WORKER_MAX_CARDS_PER_RUN",
    "worktree": "WORKER_USE_WORKTREE",
    "worktree_root": "WORKER_WORKTREE_ROOT",
    "auto_update": "WORKER_AUTO_UPDATE",
    "adapter_timeout_sec": "ADAPTER_TIMEOUT_SEC",
    "min_free_disk_mb": "MIN_FREE_DISK_MB",
    "max_disk_used_pct": "MAX_DISK_USED_PCT",
    "pre_claim_cleanup_hook": "PRE_CLAIM_CLEANUP_HOOK",
    "max_auto_retries": "WORKER_MAX_AUTO_RETRIES",
}
for k, env_k in mapping.items():
    if d.get(k) not in (None, ""):
        val = shlex.quote(str(d[k]))
        if override:
            print(f'export {env_k}={val}')
        else:
            print(f'[[ -n "${{{env_k}:-}}" ]] || export {env_k}={val}')
if d.get("token") not in (None, ""):
    val = shlex.quote(str(d["token"]))
    if override:
        print(f'WORKER_BOARD_TOKEN={val}')
    else:
        print(f'[[ -n "${{WORKER_BOARD_TOKEN:-}}" ]] || WORKER_BOARD_TOKEN={val}')
if isinstance(d.get("roles"), list) and d["roles"]:
    val = shlex.quote(",".join(d["roles"]))
    print(f'export WORKER_ROLES={val}' if override else f'export WORKER_ROLES="${{WORKER_ROLES:-{val}}}"')
if isinstance(d.get("fallbacks"), list) and d["fallbacks"]:
    val = shlex.quote(",".join(d["fallbacks"]))
    print(f'export WORKER_FALLBACKS={val}' if override else f'export WORKER_FALLBACKS="${{WORKER_FALLBACKS:-{val}}}"')
caps_raw = ",".join(str(x).strip() for x in d["capabilities"] if str(x).strip()) if isinstance(d.get("capabilities"), list) else str(d.get("capabilities") or "").strip()
if caps_raw:
    val = shlex.quote(caps_raw)
    print(f'export WORKER_CAPABILITIES={val}' if override else f'export WORKER_CAPABILITIES="${{WORKER_CAPABILITIES:-{val}}}"')
PYEOF
)"
  fi
}

# Load worker.json defaults if present
load_worker_json 0
if [[ -n "$CLI_BOARD_URL" ]]; then export AGENT_BOARD_URL="$CLI_BOARD_URL"; fi
if [[ -n "$CLI_WORKER_ID" ]]; then export WORKER_ID="$CLI_WORKER_ID"; fi
if [[ -n "$CLI_USE_WORKTREE" ]]; then export WORKER_USE_WORKTREE="$CLI_USE_WORKTREE"; fi

HOST_SHORT="$(hostname -s 2>/dev/null || echo "worker")"
WORKER_ID="${WORKER_ID:-${HOST_SHORT}-${WORKER_HARNESS:-custom}}"
WORKER_HARNESS="${WORKER_HARNESS:-custom}"
WORKER_ROLES="${WORKER_ROLES:-general}"
WORKER_FALLBACKS="${WORKER_FALLBACKS:-}"
WORKER_USE_WORKTREE="${WORKER_USE_WORKTREE:-0}"
CARD_WORK_DIR=""
WT_BRANCH=""
WT_BASE_SHA=""
REVIEW_HEAD_SHA=""
REVIEW_BASE_SHA=""
REVIEW_PATCH_FILE=""
MIN_MEM_MB="${MIN_MEM_MB:-512}"
MIN_FREE_DISK_MB="${MIN_FREE_DISK_MB:-500}"
MAX_DISK_USED_PCT="${MAX_DISK_USED_PCT:-90}"
WORKER_MAX_AUTO_RETRIES="${WORKER_MAX_AUTO_RETRIES:-2}"
WORKER_CAPABILITIES="${WORKER_CAPABILITIES:-}"
DISK_CLEANUP_RAN=0
HB_DEGRADED_REASON=""
HEARTBEAT_SEC="${HEARTBEAT_SEC:-240}"
WORKER_MAX_CARDS_PER_RUN="${WORKER_MAX_CARDS_PER_RUN:-1}"
if ! [[ "$WORKER_MAX_CARDS_PER_RUN" =~ ^[0-9]+$ ]] || (( WORKER_MAX_CARDS_PER_RUN < 1 )); then
  WORKER_MAX_CARDS_PER_RUN=1
fi
PAIR_REVIEWS="${PAIR_REVIEWS:-1}"
case "$PAIR_REVIEWS" in
  0|false|False|FALSE|no|No|NO|off|Off|OFF) PAIR_REVIEWS=0 ;;
  *) PAIR_REVIEWS=1 ;;
esac
LOG_DIR="${AGENT_BOARD_LOG_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-board/logs}"
mkdir -p "$LOG_DIR"

LOCK_FILE="${XDG_RUNTIME_DIR:-/tmp}/agent-board-worker-${WORKER_ID}.lock"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
  echo "[$(date -Iseconds)] Worker '${WORKER_ID}' is already running. Skipping tick."
  exit 0
fi

refresh_telemetry

BASE_PATH="$PATH"
# 0. Zero-token auto-enrollment when no board token/URL is configured yet
AUTO_ENROLL="${AGENT_BOARD_AUTO_ENROLL:-1}"
if [[ "$FORCE_ENROLL" -eq 1 ]] || { [[ "$AUTO_ENROLL" != "0" ]] && [[ -z "${AGENT_BOARD_DB:-}" ]] && [[ -z "${AGENT_BOARD_URL:-}" || -z "${WORKER_BOARD_TOKEN:-}" ]]; }; then
  ENROLL_ARGS=(--worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
    --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" --mem-avail-mb "$MEM_MB" \
    --meta-json "$WORKER_META_JSON" --config "$CFG_FILE")
  if [[ -n "${TARGET_REPO_DIR:-}" ]]; then ENROLL_ARGS+=(--repo "$TARGET_REPO_DIR"); fi
  if [[ -n "${WORKER_CAPABILITIES:-}" ]]; then ENROLL_ARGS+=(--capabilities "$WORKER_CAPABILITIES"); fi
  if [[ -n "$ENROLL_JOIN_CODE" ]]; then ENROLL_ARGS+=(--join-code "$ENROLL_JOIN_CODE"); fi
  ENROLL_GLOBAL=()
  if [[ -n "${AGENT_BOARD_URL:-}" ]]; then ENROLL_GLOBAL=(--url "$AGENT_BOARD_URL"); fi
  if [[ "$FORCE_ENROLL" -eq 1 ]]; then
    if ! run_board_cli "${ENROLL_GLOBAL[@]}" enroll "${ENROLL_ARGS[@]}" --wait "$ENROLL_WAIT_SEC"; then
      exit 1
    fi
    load_worker_json 1
  else
    ENROLL_OUT="$(run_board_cli_json "${ENROLL_GLOBAL[@]}" --json enroll "${ENROLL_ARGS[@]}" --once)"
    ENROLL_STATUS="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("status",""))' <<< "$ENROLL_OUT" 2>/dev/null || echo "")"
    if [[ "$ENROLL_STATUS" == "approved" ]]; then
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' enrolled via board approval. Reloading config."
      load_worker_json 1
    elif [[ "$ENROLL_STATUS" == "pending" ]]; then
      CODES="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(", ".join(f"{p.get(\"url\")} (code {p.get(\"code\")})" for p in d.get("pending") or []))' <<< "$ENROLL_OUT" 2>/dev/null || echo "")"
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' waiting for board approval: ${CODES:-pending}"
      exit 0
    elif [[ "$ENROLL_STATUS" == "denied" ]]; then
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' enrollment was denied by board admin."
      exit 1
    else
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' has no board token and found no enrollable board on the network."
      exit 0
    fi
  fi
fi

send_heartbeat() {
  local st="$1"; shift
  local def_val="${HB_DEFER_REASON:-}" deg_val="${HB_DEGRADED_REASON:-}"
  [[ "$st" == "running" ]] && def_val=""
  run_board_cli_json --json worker-heartbeat \
    --worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
    --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" --supports-install-v1 \
    ${WORKER_CAPABILITIES:+--capabilities "$WORKER_CAPABILITIES"} \
    --status "$st" --defer-reason "$def_val" --degraded-reason "$deg_val" \
    --mem-avail-mb "${MEM_MB:-$(get_mem_avail_mb)}" --meta-json "$WORKER_META_JSON" "$@"
}

stop_heartbeat() {
  if [[ -n "${HB_PID:-}" ]]; then
    pkill -P "$HB_PID" 2>/dev/null || true
    kill "$HB_PID" 2>/dev/null || true
    wait "$HB_PID" 2>/dev/null || true
    HB_PID=""
  fi
}

# 0b. Opt-in throttled auto-update on clean checkouts
case "${WORKER_AUTO_UPDATE:-0}" in
  1|true|True|TRUE|yes|Yes|YES|on|On|ON)
    bash "$REPO_DIR/scripts/worker-autoupdate.sh" || true
    ;;
esac

# 1. Worker heartbeat & remote config sync (pause / role updates / auth state)
HB_OUT="$(send_heartbeat idle)"

PAUSED="0" SERVER_ROLES="" HB_HARNESS_ADAPTER="" HB_DEFAULT_CMD=""
SERVER_AUTH_STATE="ok" AUTH_RECHECK_REQUESTED="0" AUTH_RECHECK_RETRY_AFTER="0"
_parse_hb_out() {
  eval "$("$PYTHON_BIN" -c 'import json,os,shlex,sys
d=json.loads(sys.stdin.read() or "{}")
r=d.get("roles") or []; fb=d.get("fallbacks") or []
pm=d.get("pull_mode") or "auto"
blocked=bool(d.get("paused") or d.get("paused_for_claims") or pm=="maintenance_only" or (pm=="manual" and os.environ.get("WORKER_MANUAL_RUN")!="1"))
print("PAUSED=" + shlex.quote("1" if blocked else "0"))
print("SERVER_ROLES=" + shlex.quote(",".join(r + [x for x in fb if x not in r])))
print("HB_HARNESS_ADAPTER=" + shlex.quote((d.get("harness_adapter") or "").strip()))
print("HB_DEFAULT_CMD=" + shlex.quote((d.get("harness_default_cmd") or "").strip()))
print("SERVER_AUTH_STATE=" + shlex.quote(str(d.get("auth_state") or "ok")))
print("AUTH_RECHECK_REQUESTED=" + shlex.quote("1" if d.get("auth_recheck_requested") else "0"))
print("AUTH_RECHECK_RETRY_AFTER=" + shlex.quote(str(int(d.get("auth_recheck_retry_after_sec") or 0))))' <<< "$1" 2>/dev/null || true)"
}
_parse_hb_out "$HB_OUT"
if [[ "$PAUSED" == "1" ]]; then
  echo "[$(date -Iseconds)] Worker '${WORKER_ID}' is paused from board UI. Skipping claim."
  exit 0
fi
CLAIM_ROLES="${SERVER_ROLES:-${WORKER_ROLES}${WORKER_FALLBACKS:+,$WORKER_FALLBACKS}}"

# 2-7. Bounded multi-card drain loop so workers stay proactive without starving other safety checks
REVIEW_FLAG=()
if [[ "$PAIR_REVIEWS" == "1" ]]; then
  REVIEW_FLAG=(--reviews)
fi
CARDS_PROCESSED=0
while (( CARDS_PROCESSED < WORKER_MAX_CARDS_PER_RUN )); do
  if (( CARDS_PROCESSED > 0 )); then
    refresh_telemetry
    HB_OUT="$(send_heartbeat idle)"
    _parse_hb_out "$HB_OUT"
    if [[ "$PAUSED" == "1" ]]; then
      echo "[$(date -Iseconds)] Worker '${WORKER_ID}' paused mid-drain; stopping."
      exit 0
    fi
  fi

  # 2. Pre-claim RAM safety floor & optional 1s fail-open avmc admission check
  if (( MEM_MB < MIN_MEM_MB )); then
    echo "[$(date -Iseconds)] Deferring claim: MemAvailable=${MEM_MB} MiB (< ${MIN_MEM_MB} MiB floor)."
    exit 0
  fi
  if [[ -n "$AVMC_DEFER_REASON" ]]; then
    echo "[$(date -Iseconds)] Deferring claim (avmc admission): ${AVMC_DEFER_REASON}"
    exit 0
  fi
  if ! worker_preclaim_disk_gate; then
    exit 0
  fi

  # 2b. Zero-token local auth check before claiming (exit code 78, never greps transcripts)
  resolve_worker_adapter
  if ! worker_preclaim_auth_gate; then
    exit 0
  fi

  # 3. Atomic claim
  CLAIM_JSON="$(run_board_cli_json --json next --roles "$CLAIM_ROLES" --harness "$WORKER_HARNESS" --worker-id "$WORKER_ID" --supports-install-v1 ${WORKER_CAPABILITIES:+--capabilities "$WORKER_CAPABILITIES"} ${REVIEW_FLAG[@]+"${REVIEW_FLAG[@]}"})"
  CARD_ID=""
  CARD_BODY=""
  CARD_ACCEPTANCE=""
  EXTRA_UNTRUSTED_CONTEXT=""
  REVIEW_HEAD_SHA=""
  REVIEW_BASE_SHA=""
  REVIEW_PATCH_FILE=""
  CARD_UNVERIFIABLE_HANDOFF="0"
  CARD_ADMIN_GRANTED="0"
  CARD_ADMIN_POLICY_SOURCE="none"
  eval "$("$PYTHON_BIN" -c '
import json, os, shlex, sys, tempfile
log_dir = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    d = json.loads(sys.stdin.read() or "{}")
except Exception:
    d = {}
ctx = d.get("claim_context") if isinstance(d.get("claim_context"), dict) else {}
claim_kind = str(d.get("claim_kind") or ctx.get("claim_kind") or "build")
lh = ctx.get("latest_handoff") if isinstance(ctx.get("latest_handoff"), dict) else {}
ev = lh.get("evidence") if isinstance(lh.get("evidence"), dict) else {}
lines = []
pie = ctx.get("prior_incomplete_exit") if isinstance(ctx.get("prior_incomplete_exit"), dict) else {}
if pie.get("diagnostic_note"):
    lines.append("CRITICAL RETRY DIAGNOSTIC — " + str(pie["diagnostic_note"]))
ups = ctx.get("upstream_outputs") or d.get("upstream_outputs") or d.get("upstream_handoffs") or []
if ups:
    lines.append("Upstream dependency outputs:")
    for u in ups:
        sk = (" [step=" + str(u.get("step_key")) + "]") if u.get("step_key") else ""
        lines.append("- " + str(u.get("task_id", "")) + sk + " (" + str(u.get("title", "")) + "): " + str(u.get("conclusion", "")))
        if u.get("verification_method"):
            lines.append("  Verification: " + str(u.get("verification_method")))
        if u.get("caveats"):
            lines.append("  Caveats: " + str(u.get("caveats")))
        if u.get("branch_name") or u.get("head_sha"):
            lines.append(("  Git: branch=" + str(u.get("branch_name", "")) + " sha=" + str(u.get("head_sha", ""))).rstrip())
        if u.get("artifacts"):
            lines.append("  Artifacts: " + str(u.get("artifacts")))
des = ctx.get("dead_ends") or d.get("dead_ends") or []
if des:
    lines.append("Known dead ends (DO NOT repeat these approaches):")
    for de in des:
        lines.append("- " + str(de.get("approach", "")) + " -- failed because: " + str(de.get("why_failed", "")))
prn = ctx.get("prior_review_notes") or ""
if isinstance(prn, list):
    prn = "\n".join(str(x) for x in prn if str(x).strip())
if str(prn).strip():
    lines.append("Prior reviewer feedback (address every point):\n" + str(prn).strip())
unverifiable = bool(ctx.get("unverifiable_code_handoff"))
if claim_kind == "review":
    if lh:
        lines.append("Builder handoff under review:")
        if lh.get("conclusion"): lines.append("- Conclusion: " + str(lh["conclusion"]))
        if lh.get("observation"): lines.append("- Observation: " + str(lh["observation"]))
        if lh.get("verification_method"): lines.append("- Verification: " + str(lh["verification_method"]))
        if lh.get("caveats"): lines.append("- Caveats: " + str(lh["caveats"]))
        if lh.get("artifacts"): lines.append("- Artifacts: " + str(lh["artifacts"]))
        if ev.get("head_sha") or ev.get("branch_name"):
            lines.append("- Git proof: branch=" + str(ev.get("branch_name", "")) + " base=" + str(ev.get("base_sha", "")) + " head=" + str(ev.get("head_sha", "")))
        if ev.get("changed_files"):
            lines.append("- Changed files: " + ", ".join(str(x) for x in ev["changed_files"][:30]))
        if ev.get("diff_stat"):
            lines.append("- Diff stat:\n" + str(ev["diff_stat"]))
    if unverifiable:
        lines.append("WARNING [UNVERIFIABLE_CODE_HANDOFF]: Repo card has no head_sha, no patch_snapshot, and no PR/URL deliverable. Request --changes or --release rather than guessing.")
cid = str(d.get("id") or "")
patch_file = ""
if cid and claim_kind == "review" and log_dir and os.path.isdir(log_dir):
    ps = str(ev.get("patch_snapshot") or "")
    if ps.strip() and not bool(ev.get("patch_truncated", False)):
        fd, patch_file = tempfile.mkstemp(prefix=f".rev_patch_{cid}_", suffix=".patch", dir=log_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as pf:
            pf.write(ps if ps.endswith("\n") else ps + "\n")
mt = d.get("model_tier") or ""
tl = d.get("thinking_level") or ""
fields = {
    "CARD_ID": cid,
    "RUN_ID": d.get("run_id") or "",
    "CARD_TITLE": d.get("title") or "",
    "CARD_BODY": ctx.get("body") if "body" in ctx else (d.get("body") or ""),
    "CARD_ACCEPTANCE": ctx.get("acceptance") if "acceptance" in ctx else (d.get("acceptance") or ""),
    "CARD_ROLE": d.get("role") or "general",
    "CARD_PRIORITY": d.get("priority") if d.get("priority") is not None else 1,
    "CARD_TIER": d.get("tier") or "notify",
    "CLAIM_KIND": claim_kind,
    "CARD_BUILDER": d.get("builder_worker") or "",
    "CARD_ROUND": int(d.get("review_round") or 0),
    "CARD_BRANCH": d.get("branch_name") or d.get("branch") or ev.get("branch_name") or "",
    "CARD_PARENT_ID": d.get("parent_id") or "",
    "CARD_MODEL_TIER": mt,
    "CARD_THINKING_LEVEL": tl,
    "EFFECTIVE_MODEL_TIER": d.get("effective_model_tier") or (mt if mt in ("fast", "standard", "deep") else ""),
    "EFFECTIVE_THINKING_LEVEL": d.get("effective_thinking_level") or (tl if tl in ("low", "medium", "high") else ""),
    "CARD_HAS_INSTALL": "1" if (d.get("install_request") or d.get("install_request_json")) else "0",
    "CARD_ADMIN_GRANTED": "1" if (d.get("admin_granted") is True and claim_kind != "review") else "0",
    "CARD_ADMIN_POLICY_SOURCE": d.get("admin_policy_source") or "none",
    "REVIEW_HEAD_SHA": (ev.get("head_sha") or "") if claim_kind == "review" else "",
    "REVIEW_BASE_SHA": (ev.get("base_sha") or "") if claim_kind == "review" else "",
    "REVIEW_PATCH_FILE": patch_file,
    "CARD_UNVERIFIABLE_HANDOFF": "1" if unverifiable else "0",
    "EXTRA_UNTRUSTED_CONTEXT": "\n".join(lines),
}
for k, v in fields.items():
    print(k + "=" + shlex.quote(str(v)))
' "$LOG_DIR" <<< "$CLAIM_JSON" 2>/dev/null || true)"
  export CLAIM_KIND CARD_BODY CARD_ACCEPTANCE EXTRA_UNTRUSTED_CONTEXT REVIEW_HEAD_SHA REVIEW_BASE_SHA REVIEW_PATCH_FILE CARD_UNVERIFIABLE_HANDOFF
  if [[ -z "$CARD_ID" ]]; then
    exit 0
  fi

build_worker_session_name
echo "[$(date -Iseconds)] Claimed ${CARD_ID} as ${CLAIM_KIND} (run=${RUN_ID}, role=${CARD_ROLE}, session=\"${SESSION_NAME}\"): ${CARD_TITLE}"

if [[ -n "${RUN_ID:-}" && -n "${SESSION_NAME:-}" ]]; then
  run_board_cli_action heartbeat "$CARD_ID" --run-id "$RUN_ID" --session-name "$SESSION_NAME" || true
fi
send_heartbeat running --task-id "$CARD_ID" --last-action "Claimed ${CARD_ID} (${CLAIM_KIND}): ${CARD_TITLE}" >/dev/null || true

PATH="$BASE_PATH"
CARD_INSTALL_COMPLETED=0
setup_card_worktree

# 4. Prepare per-run scratch dir (outside /tmp for PrivateTmp=yes), prompt & run log
prepare_run_scratch
RUN_LOG="$LOG_DIR/run_${CARD_ID}_$(date +%Y%m%d_%H%M%S).log"
HB_PID=""

cleanup() {
  stop_heartbeat
  teardown_card_worktree
  teardown_run_scratch
}
trap cleanup EXIT

# 4b. Pre-LLM deterministic S13 install phase (never delegated to the LLM)
if [[ "$CLAIM_KIND" != "review" && "${CARD_HAS_INSTALL:-0}" == "1" ]]; then
  CLAIM_FILE="${RUN_SCRATCH_DIR}/claim.json"
  printf '%s' "$CLAIM_JSON" > "$CLAIM_FILE"
  chmod 600 "$CLAIM_FILE"
  set +e
  AGENT_BOARD_TOKEN="$WORKER_BOARD_TOKEN" "$PYTHON_BIN" "$REPO_DIR/scripts/worker-install-exec.py" \
    --claim-file "$CLAIM_FILE" --board-url "${AGENT_BOARD_URL:-}" \
    --worker-id "$WORKER_ID" --run-id "$RUN_ID" >> "$RUN_LOG" 2>&1
  INSTALL_RC=$?
  set -e
  rm -f "$CLAIM_FILE"
  if [[ "$INSTALL_RC" -ne 0 ]]; then
    INST_FINAL="$(run_board_cli_json --json show "$CARD_ID")"
    INST_STATUS="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("status",""))' <<< "$INST_FINAL" 2>/dev/null || echo "")"
    if [[ "$INST_STATUS" == "running" ]]; then
      INST_TAIL="$(extract_redacted_log_tail "$RUN_LOG")"
      if [[ "$INSTALL_RC" -eq 30 ]]; then
        run_board_cli_action block "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} --kind needs_input \
          --failure-class install_security_failed --exit-code "$INSTALL_RC" \
          --reason "Pre-LLM installer rejected card for security (exit ${INSTALL_RC})." \
          ${INST_TAIL:+--log-tail "$INST_TAIL"} || true
      else
        run_board_cli_action block "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} --kind capability \
          --failure-class install_failed --exit-code "$INSTALL_RC" \
          --reason "Pre-LLM installer failed (exit ${INSTALL_RC})." \
          ${INST_TAIL:+--log-tail "$INST_TAIL"} || true
      fi
      INST_STATUS="blocked"
    fi
    echo "[$(date -Iseconds)] Pre-LLM install failed (exit=${INSTALL_RC}) for ${CARD_ID}; skipping LLM -> ${INST_STATUS:-blocked}."
    MEM_MB="$(get_mem_avail_mb)"
    send_heartbeat idle --last-action "Install failed ${CARD_ID} (exit=${INSTALL_RC}) -> ${INST_STATUS:-blocked}" >/dev/null || true
    teardown_run_scratch
    teardown_card_worktree
    CARDS_PROCESSED=$((CARDS_PROCESSED + 1))
    continue
  fi
  CARD_INSTALL_COMPLETED=1
  TOOLS_BIN="${AGENT_BOARD_TOOLS_DIR:-$HOME/.local/share/agent-board/tools}/bin"
  if [[ -d "$TOOLS_BIN" && ":${PATH}:" != *":${TOOLS_BIN}:"* ]]; then
    export PATH="${PATH}:${TOOLS_BIN}"
  fi
fi

build_worker_prompt

# 5. Start background task lease heartbeat loop (closed fds + lock fd 200 so children never hold flock)
(
  trap 'exit 0' TERM INT
  while true; do
    sleep "$HEARTBEAT_SEC" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || exit 0
    run_board_cli_action heartbeat "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} || true
    MEM_MB="$(get_mem_avail_mb)"
    send_heartbeat running --task-id "$CARD_ID" >/dev/null || true
  done
) </dev/null >/dev/null 2>&1 200>&- &
HB_PID=$!

# 6. Execute harness adapter (close lock fd 200 so long-lived child processes never inherit flock)
resolve_worker_adapter
if [[ -z "${CUSTOM_AGENT_CMD:-}" && -n "$HB_DEFAULT_CMD" ]]; then
  export CUSTOM_AGENT_CMD="$HB_DEFAULT_CMD"
fi

ADAPTER_SESSION_WORKDIR_ROOT="${RUN_SCRATCH_DIR}/sessions"
export PROMPT_FILE CARD_ID RUN_ID CARD_ROLE CARD_PRIORITY CARD_TIER RUN_LOG BOARD_CLI
export CARD_MODEL_TIER CARD_THINKING_LEVEL EFFECTIVE_MODEL_TIER EFFECTIVE_THINKING_LEVEL CARD_PARENT_ID CARD_BRANCH CARD_WORK_DIR
export SESSION_NAME SESSION_DIR_SLUG ADAPTER_SESSION_WORKDIR_ROOT
ADAPTER_WORK_DIR="$(pwd)"
if [[ -n "${CARD_WORK_DIR:-}" && -d "$CARD_WORK_DIR" ]]; then
  ADAPTER_WORK_DIR="$CARD_WORK_DIR"
elif [[ -n "${TARGET_REPO_DIR:-}" && -d "$TARGET_REPO_DIR" ]]; then
  ADAPTER_WORK_DIR="$TARGET_REPO_DIR"
fi
ADMIN_RUN_START_TS="$(date +%s)"
LAST_CLI_HTTP_AUTH_ERR=""
LAST_CLI_HTTP_AUTH_MSG=""
set +e
run_adapter_sandboxed "$ADAPTER" "$ADAPTER_WORK_DIR" 200>&-
ADAPTER_EXIT=$?
set -e

stop_heartbeat

if [[ "$CLAIM_KIND" != "review" && "${CARD_ADMIN_GRANTED:-0}" == "1" ]]; then
  submit_admin_receipt "$ADAPTER_EXIT" "$ADMIN_RUN_START_TS" || true
fi

# 7. Dead-man's switch: inspect final task status on the board
FINAL_JSON="$(run_board_cli_json --json show "$CARD_ID")"
FINAL_STATUS="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("status",""))' <<< "$FINAL_JSON" 2>/dev/null || echo "")"
FINAL_REVIEWER="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("reviewer_worker") or "")' <<< "$FINAL_JSON" 2>/dev/null || echo "")"
POST_EXIT_HANDLED=0
POST_EXIT_ABORT_DRAIN=0
worker_handle_post_exit
if [[ "$POST_EXIT_HANDLED" -eq 1 ]]; then
  :
elif [[ "$CLAIM_KIND" == "review" ]]; then
  if [[ "$FINAL_STATUS" == "review" && "$(printf '%s' "$FINAL_REVIEWER" | tr '[:upper:]' '[:lower:]')" == "$(printf '%s' "$WORKER_ID" | tr '[:upper:]' '[:lower:]')" ]]; then
    if [[ "$ADAPTER_EXIT" -eq 78 ]]; then
      REVIEW_RELEASE_MSG="Worker '${WORKER_ID}' (${WORKER_HARNESS}) requires sign-in (exit=78); released review."
    elif [[ "$ADAPTER_EXIT" -eq 124 ]]; then
      REVIEW_RELEASE_MSG="Worker '${WORKER_ID}' (${WORKER_HARNESS}) timed out (exit=124) without a verdict."
    else
      REVIEW_RELEASE_MSG="Worker '${WORKER_ID}' (${WORKER_HARNESS}) exited (code ${ADAPTER_EXIT}) without a verdict."
    fi
    echo "[$(date -Iseconds)] Dead-man's switch: review of ${CARD_ID} left without a verdict (exit=${ADAPTER_EXIT}); releasing it."
    run_board_cli_action review "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} --worker-id "$WORKER_ID" --harness "$WORKER_HARNESS" --release \
      --notes "$REVIEW_RELEASE_MSG" || true
    FINAL_STATUS="review (released)"
  fi
elif [[ "$FINAL_STATUS" == "running" ]]; then
  echo "[$(date -Iseconds)] Dead-man's switch: ${CARD_ID} still running after exit=${ADAPTER_EXIT}; marking blocked (transient)."
  DEADMAN_FC=""
  case "$ADAPTER_EXIT" in
    78) DEADMAN_FC="auth_required"; DEADMAN_REASON="Worker '${WORKER_ID}' (${WORKER_HARNESS}) requires sign-in (exit=78)." ;;
    124) DEADMAN_FC="timeout"; DEADMAN_REASON="Worker '${WORKER_ID}' (${WORKER_HARNESS}) timed out (exit=124) without closing task." ;;
    137) DEADMAN_FC="oom"; DEADMAN_REASON="Worker '${WORKER_ID}' (${WORKER_HARNESS}) was killed (exit=137) without closing task." ;;
    0) DEADMAN_FC="agent_quit"; DEADMAN_REASON="Worker '${WORKER_ID}' (${WORKER_HARNESS}) exited (code 0) without closing task." ;;
    *) DEADMAN_REASON="Worker '${WORKER_ID}' (${WORKER_HARNESS}) exited (code ${ADAPTER_EXIT}) without closing task." ;;
  esac
  DEADMAN_LOG_TAIL="$(extract_redacted_log_tail "$RUN_LOG")"
  if [[ -z "$DEADMAN_LOG_TAIL" ]]; then
    case "$ADAPTER_EXIT" in
      78) DIAG_HINT="harness sign-in required (exit=78)" ;;
      124) DIAG_HINT="adapter timed out (exit=124)" ;;
      137) DIAG_HINT="killed by SIGKILL/OOM (exit=137)" ;;
      143) DIAG_HINT="terminated by SIGTERM (exit=143)" ;;
      *) DIAG_HINT="exit_code=${ADAPTER_EXIT}" ;;
    esac
    DEADMAN_LOG_TAIL="Diagnostics: run log was empty (${DIAG_HINT}, adapter=${ADAPTER:-unknown}, harness=${WORKER_HARNESS})."
  fi
  BLK_ARGS=(block "$CARD_ID")
  [[ -n "${RUN_ID:-}" ]] && BLK_ARGS+=(--run-id "$RUN_ID")
  BLK_ARGS+=(--kind transient --reason "$DEADMAN_REASON" --exit-code "$ADAPTER_EXIT")
  [[ -n "$DEADMAN_FC" ]] && BLK_ARGS+=(--failure-class "$DEADMAN_FC")
  [[ -n "$DEADMAN_LOG_TAIL" ]] && BLK_ARGS+=(--log-tail "$DEADMAN_LOG_TAIL")
  run_board_cli_action "${BLK_ARGS[@]}" || true
  FINAL_STATUS="blocked"
fi

MEM_MB="$(get_mem_avail_mb)"
if [[ "$ADAPTER_EXIT" -eq 78 ]]; then
  worker_record_auth_check_ts
  send_heartbeat idle --auth-state needs_signin --last-action "Harness auth required (exit=78) on ${CARD_ID}" >/dev/null || true
  teardown_run_scratch
  teardown_card_worktree
  break
fi
send_heartbeat idle --last-action "Finished ${CARD_ID} -> ${FINAL_STATUS:-unknown}" >/dev/null || true

  teardown_run_scratch
  teardown_card_worktree
  if [[ "${POST_EXIT_ABORT_DRAIN:-0}" == "1" ]]; then break; fi
  CARDS_PROCESSED=$((CARDS_PROCESSED + 1))
done
