#!/usr/bin/env bash
# adapters/custom.sh — Generic harness adapter for any CLI agent or script.
# Set CUSTOM_AGENT_CMD in worker.json or env (receives PROMPT_FILE and CARD_ID in env).
set -euo pipefail
exec 200>&-

if [[ -z "${CUSTOM_AGENT_CMD:-}" ]]; then
  echo "ERROR: CUSTOM_AGENT_CMD is not set for custom harness." >&2
  exit 2
fi

CUSTOM_TIMEOUT_SEC="${CUSTOM_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
RUN_CMD=(bash -c "$CUSTOM_AGENT_CMD")
if command -v timeout >/dev/null 2>&1 && [[ "$CUSTOM_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( CUSTOM_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$CUSTOM_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi
set +e
"${RUN_CMD[@]}" 2>&1 | tee -a "$RUN_LOG"
rc="${PIPESTATUS[0]}"
set -e
if [[ "$rc" -eq 124 ]]; then
  echo "[$(date -Iseconds)] custom-adapter TIMEOUT after ${CUSTOM_TIMEOUT_SEC}s (exit=124)" | tee -a "$RUN_LOG"
fi
exit "$rc"
