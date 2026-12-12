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
#   7. Dead-man's switch: marks any card left in 'running' state as 'blocked --kind transient'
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
CFG_FILE="${AGENT_BOARD_CONFIG:-${XDG_CONFIG_HOME:-$HOME/.config}/agent-board/worker.json}"

PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"

# Load worker.json defaults if present
if [[ -f "$CFG_FILE" ]]; then
  eval "$("$PYTHON_BIN" - "$CFG_FILE" << 'PYEOF'
import json, shlex, sys
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8").read())
except Exception:
    d = {}
mapping = {
    "board_url": "AGENT_BOARD_URL",
    "token": "AGENT_BOARD_TOKEN",
    "worker_id": "WORKER_ID",
    "harness": "WORKER_HARNESS",
    "repo_dir": "TARGET_REPO_DIR",
    "min_mem_mb": "MIN_MEM_MB",
    "heartbeat_sec": "HEARTBEAT_SEC",
    "custom_cmd": "CUSTOM_AGENT_CMD",
}
for k, env_k in mapping.items():
    if d.get(k) not in (None, ""):
        print(f'export {env_k}="${{{env_k}:-{shlex.quote(str(d[k]))}}}"')
if isinstance(d.get("roles"), list) and d["roles"]:
    print(f'export WORKER_ROLES="${{WORKER_ROLES:-{shlex.quote(",".join(d["roles"]))}}}"')
if isinstance(d.get("fallbacks"), list) and d["fallbacks"]:
    print(f'export WORKER_FALLBACKS="${{WORKER_FALLBACKS:-{shlex.quote(",".join(d["fallbacks"]))}}}"')
PYEOF
)"
fi

HOST_SHORT="$(hostname -s 2>/dev/null || echo "worker")"
WORKER_ID="${WORKER_ID:-${HOST_SHORT}-${WORKER_HARNESS:-custom}}"
WORKER_HARNESS="${WORKER_HARNESS:-custom}"
WORKER_ROLES="${WORKER_ROLES:-general}"
WORKER_FALLBACKS="${WORKER_FALLBACKS:-}"
MIN_MEM_MB="${MIN_MEM_MB:-512}"
HEARTBEAT_SEC="${HEARTBEAT_SEC:-240}"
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

MEM_MB="$(get_mem_avail_mb)"

# 1. Worker heartbeat & remote config sync (pause / role updates)
HB_OUT="$("$BOARD_CLI" --json worker-heartbeat \
  --worker-id "$WORKER_ID" \
  --hostname "$HOST_SHORT" \
  --harness "$WORKER_HARNESS" \
  --roles "$WORKER_ROLES" \
  --fallbacks "$WORKER_FALLBACKS" \
  --status idle \
  --mem-avail-mb "$MEM_MB" 2>/dev/null || echo "{}")"

PAUSED="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print("1" if d.get("paused") else "0")' <<< "$HB_OUT" 2>/dev/null || echo "0")"
if [[ "$PAUSED" == "1" ]]; then
  echo "[$(date -Iseconds)] Worker '${WORKER_ID}' is paused from board UI. Skipping claim."
  exit 0
fi

# Merge server-configured roles/fallbacks if updated remotely
SERVER_ROLES="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); r=d.get("roles") or []; fb=d.get("fallbacks") or []; print(",".join(r + [x for x in fb if x not in r]))' <<< "$HB_OUT" 2>/dev/null || true)"
CLAIM_ROLES="${SERVER_ROLES:-${WORKER_ROLES}${WORKER_FALLBACKS:+,$WORKER_FALLBACKS}}"

# 2. Pre-claim RAM safety floor
if (( MEM_MB < MIN_MEM_MB )); then
  echo "[$(date -Iseconds)] Deferring claim: MemAvailable=${MEM_MB} MiB (< ${MIN_MEM_MB} MiB floor)."
  exit 0
fi

# 3. Atomic claim
CLAIM_JSON="$("$BOARD_CLI" --json next --roles "$CLAIM_ROLES" --harness "$WORKER_HARNESS" --worker-id "$WORKER_ID" 2>/dev/null || echo "{}")"
CARD_ID="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("id",""))' <<< "$CLAIM_JSON" 2>/dev/null || echo "")"
if [[ -z "$CARD_ID" ]]; then
  exit 0
fi

RUN_ID="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("run_id",""))' <<< "$CLAIM_JSON" 2>/dev/null || echo "")"
CARD_TITLE="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("title",""))' <<< "$CLAIM_JSON" 2>/dev/null || echo "")"
CARD_ROLE="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("role","general"))' <<< "$CLAIM_JSON" 2>/dev/null || echo "general")"
CARD_PRIORITY="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("priority",1))' <<< "$CLAIM_JSON" 2>/dev/null || echo "1")"
CARD_TIER="$("$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("tier","notify"))' <<< "$CLAIM_JSON" 2>/dev/null || echo "notify")"

echo "[$(date -Iseconds)] Claimed ${CARD_ID} (run=${RUN_ID}, role=${CARD_ROLE}): ${CARD_TITLE}"

"$BOARD_CLI" --json worker-heartbeat \
  --worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
  --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" \
  --status running --task-id "$CARD_ID" --last-action "Claimed ${CARD_ID}: ${CARD_TITLE}" \
  --mem-avail-mb "$MEM_MB" >/dev/null 2>&1 || true

# 4. Build prompt (check repo-local .agent-board/prompts/<role>.md if TARGET_REPO_DIR is set)
PROMPT_FILE="$(mktemp)"
RUN_LOG="$LOG_DIR/run_${CARD_ID}_$(date +%Y%m%d_%H%M%S).log"
HB_PID=""

cleanup() {
  if [[ -n "$HB_PID" ]]; then
    pkill -P "$HB_PID" 2>/dev/null || true
    kill "$HB_PID" 2>/dev/null || true
    wait "$HB_PID" 2>/dev/null || true
  fi
  rm -f "$PROMPT_FILE"
}
trap cleanup EXIT

ROLE_PROMPT=""
if [[ -n "${TARGET_REPO_DIR:-}" && -f "${TARGET_REPO_DIR}/.agent-board/prompts/${CARD_ROLE}.md" ]]; then
  ROLE_PROMPT="$(cat "${TARGET_REPO_DIR}/.agent-board/prompts/${CARD_ROLE}.md")"
fi

cat > "$PROMPT_FILE" << EOF
You are autonomous worker '${WORKER_ID}' (harness='${WORKER_HARNESS}', host='${HOST_SHORT}').
You have claimed task ${CARD_ID} (run_id=${RUN_ID}, role=${CARD_ROLE}, tier=${CARD_TIER}):
Title: ${CARD_TITLE}

Protocol:
1. Inspect full task details and comments:
   ${BOARD_CLI} show ${CARD_ID}
2. Execute the work safely in an isolated git branch/worktree (never force-push or commit secrets).
3. Close out the task before exiting using ONE of:
   - Complete (non-gate tasks):
     ${BOARD_CLI} complete ${CARD_ID} --run-id ${RUN_ID} --evidence "<summary or PR URL>"
   - Handoff for human/admin review (required for gate-tier tasks):
     ${BOARD_CLI} handoff ${CARD_ID} --run-id ${RUN_ID} --observation "<findings>" --conclusion "<recommendation>" --verification-method "<tests run>"
   - Block if unable to proceed:
     ${BOARD_CLI} block ${CARD_ID} --run-id ${RUN_ID} --kind <dependency|needs_input|capability> --reason "<why>"

${ROLE_PROMPT}
EOF

# 5. Start background task lease heartbeat loop (closed fds + lock fd 200 so children never hold flock)
(
  trap 'exit 0' TERM INT
  while true; do
    sleep "$HEARTBEAT_SEC" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || exit 0
    "$BOARD_CLI" heartbeat "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} >/dev/null 2>&1 || true
    "$BOARD_CLI" worker-heartbeat \
      --worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
      --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" \
      --status running --task-id "$CARD_ID" --mem-avail-mb "$(get_mem_avail_mb)" >/dev/null 2>&1 || true
  done
) </dev/null >/dev/null 2>&1 200>&- &
HB_PID=$!

# 6. Execute harness adapter (close lock fd 200 so long-lived child processes never inherit flock)
ADAPTER="$REPO_DIR/adapters/${WORKER_HARNESS}.sh"
if [[ ! -x "$ADAPTER" ]]; then
  ADAPTER="$REPO_DIR/adapters/custom.sh"
fi

export PROMPT_FILE CARD_ID RUN_ID CARD_ROLE CARD_PRIORITY CARD_TIER RUN_LOG BOARD_CLI
set +e
bash "$ADAPTER" 200>&-
ADAPTER_EXIT=$?
set -e

if [[ -n "$HB_PID" ]]; then
  pkill -P "$HB_PID" 2>/dev/null || true
  kill "$HB_PID" 2>/dev/null || true
  wait "$HB_PID" 2>/dev/null || true
  HB_PID=""
fi

# 7. Dead-man's switch: inspect final task status on the board
FINAL_STATUS="$("$BOARD_CLI" --json show "$CARD_ID" 2>/dev/null | "$PYTHON_BIN" -c 'import json,sys; d=json.loads(sys.stdin.read() or "{}"); print(d.get("task",{}).get("status",""))' 2>/dev/null || echo "")"
if [[ "$FINAL_STATUS" == "running" ]]; then
  echo "[$(date -Iseconds)] Dead-man's switch: ${CARD_ID} still running after exit=${ADAPTER_EXIT}; marking blocked (transient)."
  "$BOARD_CLI" block "$CARD_ID" ${RUN_ID:+--run-id "$RUN_ID"} \
    --kind transient \
    --reason "Worker '${WORKER_ID}' (${WORKER_HARNESS}) exited (code ${ADAPTER_EXIT}) without closing task." >/dev/null 2>&1 || true
  FINAL_STATUS="blocked"
fi

"$BOARD_CLI" --json worker-heartbeat \
  --worker-id "$WORKER_ID" --hostname "$HOST_SHORT" --harness "$WORKER_HARNESS" \
  --roles "$WORKER_ROLES" --fallbacks "$WORKER_FALLBACKS" \
  --status idle --last-action "Finished ${CARD_ID} -> ${FINAL_STATUS:-unknown}" \
  --mem-avail-mb "$(get_mem_avail_mb)" >/dev/null 2>&1 || true
