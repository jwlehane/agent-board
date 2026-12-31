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
BOARD_CLI="$REPO_DIR/scripts/agent-board"
source "$REPO_DIR/scripts/worker-worktree.sh"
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
    "token": "AGENT_BOARD_TOKEN",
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
    "git_author_name": "WORKER_GIT_AUTHOR_NAME",
    "git_author_email": "WORKER_GIT_AUTHOR_EMAIL",
}
for k, env_k in mapping.items():
    if d.get(k) not in (None, ""):
        val = shlex.quote(str(d[k]))
        if override:
            print(f'export {env_k}={val}')
        else:
            print(f'export {env_k}="${{{env_k}:-{val}}}"')
if isinstance(d.get("roles"), list) and d["roles"]:
    val = shlex.quote(",".join(d["roles"]))
    print(f'export WORKER_ROLES={val}' if override else f'export WORKER_ROLES="${{WORKER_ROLES:-{val}}}"')
if isinstance(d.get("fallbacks"), list) and d["fallbacks"]:
    val = shlex.quote(",".join(d["fallbacks"]))
    print(f'export WORKER_FALLBACKS={val}' if override else f'export WORKER_FALLBACKS="${{WORKER_FALLBACKS:-{val}}}"')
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
MIN_MEM_MB="${MIN_MEM_MB:-512}"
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

get_mem_avail_mb() {
  awk '/MemAvailable/ {printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo "2048"
}

collect_host_telemetry() {
  REPO_DIR="$REPO_DIR" "$PYTHON_BIN" - << 'PYEOF'
import json, os, re, shutil
from pathlib import Path
from urllib.request import urlopen

meta = {}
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
}
refresh_telemetry

# 0. Zero-token auto-enrollment when no board token/URL is configured yet
AUTO_ENROLL="${AGENT_BOARD_AUTO_ENROLL:-1}"
if [[ "$FORCE_ENROLL" -eq 1 ]] || { [[ "$AUTO_ENROLL" != "0" ]] && [[ -z "${AGENT_BOARD_DB:-}" ]] && [[ -z "${AGENT_BOARD_URL:-}" || -z "${AGENT_BOARD_TOKEN:-}" ]]; }; then
  ENROLL_ARGS=(--worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
    --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" --mem-avail-mb "$MEM_MB" \
    --meta-json "$WORKER_META_JSON" --config "$CFG_FILE")
  if [[ -n "${TARGET_REPO_DIR:-}" ]]; then ENROLL_ARGS+=(--repo "$TARGET_REPO_DIR"); fi
  if [[ -n "$ENROLL_JOIN_CODE" ]]; then ENROLL_ARGS+=(--join-code "$ENROLL_JOIN_CODE"); fi
  ENROLL_GLOBAL=()
  if [[ -n "${AGENT_BOARD_URL:-}" ]]; then ENROLL_GLOBAL=(--url "$AGENT_BOARD_URL"); fi
  if [[ "$FORCE_ENROLL" -eq 1 ]]; then
    if ! "$BOARD_CLI" "${ENROLL_GLOBAL[@]}" enroll "${ENROLL_ARGS[@]}" --wait "$ENROLL_WAIT_SEC"; then
      exit 1
    fi
    load_worker_json 1
  else
    ENROLL_OUT="$("$BOARD_CLI" "${ENROLL_GLOBAL[@]}" --json enroll "${ENROLL_ARGS[@]}" --once 2>/dev/null || echo '{}')"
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

run_board_json() {
  local out err_file rc=0 err_msg
  err_file="$(mktemp)"
  out="$("$BOARD_CLI" --json "$@" 2>"$err_file")" || rc=$?
  if (( rc != 0 )); then
    err_msg="$(cat "$err_file" 2>/dev/null || true)"; rm -f "$err_file"
    if [[ "$err_msg" =~ HTTP[[:space:]]+(401|403): ]]; then
      echo "[$(date -Iseconds)] FATAL auth/permission error ($1): ${err_msg}" >&2; exit 1
    fi
    echo "{}"; return 0
  fi
  rm -f "$err_file"
  if [[ -n "$out" ]]; then printf '%s\n' "$out"; else echo "{}"; fi
}

send_heartbeat() {
  local st="$1"; shift
  run_board_json worker-heartbeat \
    --worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
    --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" \
    --status "$st" --mem-avail-mb "${MEM_MB:-$(get_mem_avail_mb)}" --meta-json "$WORKER_META_JSON" "$@"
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

# 1. Worker heartbeat & remote config sync (pause / role updates)
HB_OUT="$(send_heartbeat idle)"

PAUSED="0" SERVER_ROLES="" HB_HARNESS_ADAPTER="" HB_DEFAULT_CMD=""
eval "$("$PYTHON_BIN" -c 'import json,shlex,sys
d=json.loads(sys.stdin.read() or "{}")
r=d.get("roles") or []; fb=d.get("fallbacks") or []
print("PAUSED=" + shlex.quote("1" if d.get("paused") else "0"))
print("SERVER_ROLES=" + shlex.quote(",".join(r + [x for x in fb if x not in r])))
print("HB_HARNESS_ADAPTER=" + shlex.quote((d.get("harness_adapter") or "").strip()))
print("HB_DEFAULT_CMD=" + shlex.quote((d.get("harness_default_cmd") or "").strip()))' <<< "$HB_OUT" 2>/dev/null || true)"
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
    PAUSED="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print("1" if d.get("paused") else "0")' <<< "$HB_OUT" 2>/dev/null || echo "0")"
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

  # 3. Atomic claim
  CLAIM_JSON="$(run_board_json next --roles "$CLAIM_ROLES" --harness "$WORKER_HARNESS" --worker-id "$WORKER_ID" ${REVIEW_FLAG[@]+"${REVIEW_FLAG[@]}"})"
  CARD_ID=""
  eval "$("$PYTHON_BIN" -c '
import json, shlex, sys
try:
    d = json.loads(sys.stdin.read() or "{}")
except Exception:
    d = {}
lines = []
ups = d.get("upstream_handoffs") or []
if ups:
    lines.append("Upstream handoffs from completed dependencies:")
    for u in ups:
        lines.append("- " + str(u.get("task_id", "")) + " (" + str(u.get("title", "")) + "): " + str(u.get("conclusion", "")))
        if u.get("artifacts"):
            lines.append("  Artifacts: " + str(u.get("artifacts")))
des = d.get("dead_ends") or []
if des:
    lines.append("Known dead ends (DO NOT repeat these approaches):")
    for de in des:
        lines.append("- " + str(de.get("approach", "")) + " -- failed because: " + str(de.get("why_failed", "")))
mt = d.get("model_tier") or ""
tl = d.get("thinking_level") or ""
fields = {
    "CARD_ID": d.get("id") or "",
    "RUN_ID": d.get("run_id") or "",
    "CARD_TITLE": d.get("title") or "",
    "CARD_ROLE": d.get("role") or "general",
    "CARD_PRIORITY": d.get("priority") if d.get("priority") is not None else 1,
    "CARD_TIER": d.get("tier") or "notify",
    "CLAIM_KIND": d.get("claim_kind") or "build",
    "CARD_BUILDER": d.get("builder_worker") or "",
    "CARD_ROUND": int(d.get("review_round") or 0),
    "CARD_BRANCH": d.get("branch") or "",
    "CARD_PARENT_ID": d.get("parent_id") or "",
    "CARD_MODEL_TIER": mt,
    "CARD_THINKING_LEVEL": tl,
    "EFFECTIVE_MODEL_TIER": d.get("effective_model_tier") or (mt if mt in ("fast", "standard", "deep") else ""),
    "EFFECTIVE_THINKING_LEVEL": d.get("effective_thinking_level") or (tl if tl in ("low", "medium", "high") else ""),
    "EXTRA_CONTEXT": "\n".join(lines),
}
for k, v in fields.items():
    print(k + "=" + shlex.quote(str(v)))
' <<< "$CLAIM_JSON" 2>/dev/null || true)"
  if [[ -z "$CARD_ID" ]]; then
    exit 0
  fi

echo "[$(date -Iseconds)] Claimed ${CARD_ID} as ${CLAIM_KIND} (run=${RUN_ID}, role=${CARD_ROLE}): ${CARD_TITLE}"

send_heartbeat running --task-id "$CARD_ID" --last-action "Claimed ${CARD_ID} (${CLAIM_KIND}): ${CARD_TITLE}" >/dev/null || true

setup_card_worktree

# 4. Build prompt (check repo-local .agent-board/prompts/<role>.md if TARGET_REPO_DIR is set)
PROMPT_FILE="$(mktemp)"
RUN_LOG="$LOG_DIR/run_${CARD_ID}_$(date +%Y%m%d_%H%M%S).log"
HB_PID=""

cleanup() {
  stop_heartbeat
  teardown_card_worktree
  if [[ -n "${PROMPT_FILE:-}" ]]; then rm -f "$PROMPT_FILE"; fi
}
trap cleanup EXIT

ROLE_PROMPT=""
if [[ -n "${TARGET_REPO_DIR:-}" && -f "${TARGET_REPO_DIR}/.agent-board/prompts/${CARD_ROLE}.md" ]]; then
  ROLE_PROMPT="$(cat "${TARGET_REPO_DIR}/.agent-board/prompts/${CARD_ROLE}.md")"
fi

BUDGET_LINE="Model & Thinking Budget: tier=${EFFECTIVE_MODEL_TIER:-standard}, thinking=${EFFECTIVE_THINKING_LEVEL:-medium}"
if [[ -n "${CARD_WORK_DIR:-}" ]]; then
  BUDGET_LINE="${BUDGET_LINE}
Worktree: ${CARD_WORK_DIR} (branch: ${WT_BRANCH})"
fi

PAIR_NOTE=""
if [[ "$CARD_TIER" == "pair" ]]; then
  PAIR_NOTE="This is a pair-tier card: you cannot complete it yourself. When the work is done, hand it off; a different agent will review it and must agree before it counts as done."
  if [[ "$CARD_ROUND" != "0" ]]; then
    PAIR_NOTE="${PAIR_NOTE} A reviewer has already asked for changes (round ${CARD_ROUND}). Read the latest [Changes requested] comment with 'show' and address every point before handing off again."
  fi
fi

if [[ "$CLAIM_KIND" == "review" ]]; then
cat > "$PROMPT_FILE" << EOF
You are autonomous worker '${WORKER_ID}' (harness='${WORKER_HARNESS}', host='${HOST_SHORT}').
You are the REVIEWER for pair-tier task ${CARD_ID} (run_id=${RUN_ID}, role=${CARD_ROLE}).
Title: ${CARD_TITLE}
${BUDGET_LINE}
A different agent ('${CARD_BUILDER}') built it and handed it off. The card is only done if you independently agree it is.

Protocol:
1. Read the task, its acceptance criteria and the builder's handoff (observation, verification method, artifacts):
   ${BOARD_CLI} show ${CARD_ID}
2. Check the work yourself. Check out the branch or PR, run the tests, read the diff, and compare it with the acceptance criteria. Do not take the handoff's word for it, and do not rewrite the builder's work.
3. Close out with ONE of:
   - Agree it is done:
     ${BOARD_CLI} review ${CARD_ID} --run-id ${RUN_ID} --worker-id ${WORKER_ID} --harness ${WORKER_HARNESS} --approve --notes "<what you checked and why it meets the acceptance criteria>"
   - Ask for changes (be specific, so the builder can act on every point):
     ${BOARD_CLI} review ${CARD_ID} --run-id ${RUN_ID} --worker-id ${WORKER_ID} --harness ${WORKER_HARNESS} --changes --notes "<each change needed, and how you will check it>"
   - You cannot review it (missing access, outside your skills):
     ${BOARD_CLI} review ${CARD_ID} --run-id ${RUN_ID} --worker-id ${WORKER_ID} --harness ${WORKER_HARNESS} --release --notes "<why>"

${ROLE_PROMPT}
EOF
else
cat > "$PROMPT_FILE" << EOF
You are autonomous worker '${WORKER_ID}' (harness='${WORKER_HARNESS}', host='${HOST_SHORT}').
You have claimed task ${CARD_ID} (run_id=${RUN_ID}, role=${CARD_ROLE}, tier=${CARD_TIER}):
Title: ${CARD_TITLE}
${BUDGET_LINE}

Protocol:
1. Inspect full task details and comments:
   ${BOARD_CLI} show ${CARD_ID}
2. Execute the work safely in an isolated git branch/worktree (never force-push or commit secrets).
3. Write concise, human-readable Markdown updates (never raw JSON dumps). When creating follow-up cards, structure the body with:
   - \`## Summary\` (what & why)
   - \`## Details / Constraints\` (key files, limits, links)
   - \`## Decision / Action Needed\` (specific review or approval needed, if any)
${PAIR_NOTE}
${EXTRA_CONTEXT}
4. Close out the task before exiting using ONE of:
   - Complete (silent and notify tasks only):
     ${BOARD_CLI} complete ${CARD_ID} --run-id ${RUN_ID} --evidence "<concise summary or PR URL>"
   - Handoff for review (required for gate and pair tasks; you cannot approve your own work):
     ${BOARD_CLI} handoff ${CARD_ID} --run-id ${RUN_ID} --observation "<what was found/changed>" --conclusion "<1-2 sentence recommendation/decision needed>" --verification-method "<tests/checks run>" --caveats "<risks/open questions>" --artifacts "<PR/file links>"
   - Block if unable to proceed:
     ${BOARD_CLI} block ${CARD_ID} --run-id ${RUN_ID} --kind <dependency|needs_input|capability> --reason "<clear blocker and what input is needed>"

${ROLE_PROMPT}
EOF
fi

# 5. Start background task lease heartbeat loop (closed fds + lock fd 200 so children never hold flock)
(
  trap 'exit 0' TERM INT
  while true; do
    sleep "$HEARTBEAT_SEC" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || exit 0
    "$BOARD_CLI" heartbeat "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} --worker-id "$WORKER_ID" >/dev/null 2>&1 || true
    MEM_MB="$(get_mem_avail_mb)"
    send_heartbeat running --task-id "$CARD_ID" >/dev/null || true
  done
) </dev/null >/dev/null 2>&1 200>&- &
HB_PID=$!

# 6. Execute harness adapter (close lock fd 200 so long-lived child processes never inherit flock)
ADAPTER_NAME="$WORKER_HARNESS"
if [[ "$ADAPTER_NAME" == "agy-headless" ]]; then
  ADAPTER_NAME="agy"
fi
ADAPTER="$REPO_DIR/adapters/${ADAPTER_NAME}.sh"
if [[ ! -x "$ADAPTER" && -n "$HB_HARNESS_ADAPTER" && -x "$REPO_DIR/adapters/${HB_HARNESS_ADAPTER}.sh" ]]; then
  ADAPTER="$REPO_DIR/adapters/${HB_HARNESS_ADAPTER}.sh"
fi
if [[ ! -x "$ADAPTER" ]]; then
  ADAPTER="$REPO_DIR/adapters/custom.sh"
fi
if [[ -z "${CUSTOM_AGENT_CMD:-}" && -n "$HB_DEFAULT_CMD" ]]; then
  export CUSTOM_AGENT_CMD="$HB_DEFAULT_CMD"
fi

export PROMPT_FILE CARD_ID RUN_ID CARD_ROLE CARD_PRIORITY CARD_TIER RUN_LOG BOARD_CLI
export CARD_MODEL_TIER CARD_THINKING_LEVEL EFFECTIVE_MODEL_TIER EFFECTIVE_THINKING_LEVEL CARD_PARENT_ID CARD_BRANCH CARD_WORK_DIR
set +e
(
  [[ -n "${WORKER_GIT_AUTHOR_NAME:-}" ]] && export GIT_AUTHOR_NAME="$WORKER_GIT_AUTHOR_NAME" GIT_COMMITTER_NAME="${WORKER_GIT_COMMITTER_NAME:-$WORKER_GIT_AUTHOR_NAME}"
  [[ -n "${WORKER_GIT_AUTHOR_EMAIL:-}" ]] && export GIT_AUTHOR_EMAIL="$WORKER_GIT_AUTHOR_EMAIL" GIT_COMMITTER_EMAIL="${WORKER_GIT_COMMITTER_EMAIL:-$WORKER_GIT_AUTHOR_EMAIL}"
  if [[ -n "${CARD_WORK_DIR:-}" && -d "$CARD_WORK_DIR" ]]; then
    cd "$CARD_WORK_DIR" || exit 1
  elif [[ -n "${TARGET_REPO_DIR:-}" && -d "$TARGET_REPO_DIR" ]]; then
    cd "$TARGET_REPO_DIR" || exit 1
  fi
  exec bash "$ADAPTER"
) 200>&-
ADAPTER_EXIT=$?
set -e

stop_heartbeat

# 7. Dead-man's switch: inspect final task status on the board
FINAL_JSON="$("$BOARD_CLI" --json show "$CARD_ID" 2>/dev/null || echo "{}")"
FINAL_STATUS="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("status",""))' <<< "$FINAL_JSON" 2>/dev/null || echo "")"
FINAL_WORKER="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("worker_id") or "")' <<< "$FINAL_JSON" 2>/dev/null || echo "")"
FINAL_REVIEWER="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("reviewer_worker") or "")' <<< "$FINAL_JSON" 2>/dev/null || echo "")"
if [[ "$CLAIM_KIND" == "review" ]]; then
  if [[ "$FINAL_STATUS" == "review" && "$(printf '%s' "$FINAL_REVIEWER" | tr '[:upper:]' '[:lower:]')" == "$(printf '%s' "$WORKER_ID" | tr '[:upper:]' '[:lower:]')" ]]; then
    echo "[$(date -Iseconds)] Dead-man's switch: review of ${CARD_ID} left without a verdict (exit=${ADAPTER_EXIT}); releasing it."
    "$BOARD_CLI" review "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} --worker-id "$WORKER_ID" --harness "$WORKER_HARNESS" --release \
      --notes "Worker '${WORKER_ID}' (${WORKER_HARNESS}) exited (code ${ADAPTER_EXIT}) without a verdict." >/dev/null 2>&1 || true
    FINAL_STATUS="review (released)"
  fi
elif [[ "$FINAL_STATUS" == "running" ]] && [[ -z "$FINAL_WORKER" || "$(printf '%s' "$FINAL_WORKER" | tr '[:upper:]' '[:lower:]')" == "$(printf '%s' "$WORKER_ID" | tr '[:upper:]' '[:lower:]')" ]]; then
  echo "[$(date -Iseconds)] Dead-man's switch: ${CARD_ID} still running after exit=${ADAPTER_EXIT}; marking blocked (transient)."
  DEADMAN_REASON="Worker '${WORKER_ID}' (${WORKER_HARNESS}) exited (code ${ADAPTER_EXIT}) without closing task."
  if [[ -s "$RUN_LOG" ]]; then
    REDACTED_TAIL="$("$PYTHON_BIN" - "$RUN_LOG" << 'PYEOF' 2>/dev/null || true
import re, sys
from pathlib import Path
try:
    lines = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
except OSError:
    lines = []
text = "\n".join(lines).strip()
if text:
    text = re.sub(r"\b(ab[tor]_[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{10,})\b", "[REDACTED]", text)
    text = re.sub(r"(\bBearer\s+)[^\s'\"]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"((?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)=)[^\s'\"]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"(--[A-Za-z0-9_-]*(?:token|api-key|secret|password)(?:=|\s+))[^\s'\"]+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    print(text[-1500:])
PYEOF
)"
    if [[ -n "$REDACTED_TAIL" ]]; then
      DEADMAN_REASON="${DEADMAN_REASON}"$'\n\n'"Last log lines (redacted):"$'\n'"${REDACTED_TAIL}"
    fi
  else
    case "$ADAPTER_EXIT" in
      124) DIAG_HINT="adapter timed out (exit=124)" ;;
      137) DIAG_HINT="killed by SIGKILL/OOM (exit=137)" ;;
      143) DIAG_HINT="terminated by SIGTERM (exit=143)" ;;
      *) DIAG_HINT="exit_code=${ADAPTER_EXIT}" ;;
    esac
    DEADMAN_REASON="${DEADMAN_REASON}"$'\n\n'"Diagnostics: run log was empty (${DIAG_HINT}, adapter=${ADAPTER:-unknown}, harness=${WORKER_HARNESS})."
  fi
  "$BOARD_CLI" block "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} --worker-id "$WORKER_ID" \
    --kind transient \
    --reason "$DEADMAN_REASON" >/dev/null 2>&1 || true
  FINAL_STATUS="blocked"
fi

MEM_MB="$(get_mem_avail_mb)"
send_heartbeat idle --last-action "Finished ${CARD_ID} -> ${FINAL_STATUS:-unknown}" >/dev/null || true

  if [[ -n "${PROMPT_FILE:-}" ]]; then
    rm -f "$PROMPT_FILE"
    PROMPT_FILE=""
  fi
  teardown_card_worktree
  CARDS_PROCESSED=$((CARDS_PROCESSED + 1))
done
