#!/usr/bin/env bash
# adapters/muse.sh — Harness adapter for Muse CLI/agent workers.
# Set MUSE_CMD to override invocation (defaults to `muse -p <prompt>`).
set -euo pipefail
exec 200>&-

PROMPT="$(cat "$PROMPT_FILE")"
MUSE_TIMEOUT_SEC="${MUSE_TIMEOUT_SEC:-${ADAPTER_TIMEOUT_SEC:-1500}}"
if [[ -n "${MUSE_CMD:-}" ]]; then
  RUN_CMD=(bash -c "$MUSE_CMD")
else
  MUSE_BIN="$(command -v muse || echo "muse")"
  RUN_CMD=("$MUSE_BIN" -p "$PROMPT")
fi
if command -v timeout >/dev/null 2>&1 && [[ "$MUSE_TIMEOUT_SEC" =~ ^[0-9]+$ ]] && (( MUSE_TIMEOUT_SEC > 0 )); then
  RUN_CMD=(timeout --signal=TERM --kill-after=30 "$MUSE_TIMEOUT_SEC" "${RUN_CMD[@]}")
fi
set +e
"${RUN_CMD[@]}" 2>&1 | tee -a "$RUN_LOG"
rc="${PIPESTATUS[0]}"
set -e
if [[ "$rc" -eq 124 ]]; then
  echo "[$(date -Iseconds)] muse-adapter TIMEOUT after ${MUSE_TIMEOUT_SEC}s (exit=124)" | tee -a "$RUN_LOG"
fi
exit "$rc"
