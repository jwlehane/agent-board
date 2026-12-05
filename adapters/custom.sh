#!/usr/bin/env bash
# adapters/custom.sh — Generic harness adapter for any CLI agent or script.
# Set CUSTOM_AGENT_CMD in worker.json or env (receives PROMPT_FILE and CARD_ID in env).
set -euo pipefail

if [[ -z "${CUSTOM_AGENT_CMD:-}" ]]; then
  echo "ERROR: CUSTOM_AGENT_CMD is not set for custom harness." >&2
  exit 2
fi

bash -c "$CUSTOM_AGENT_CMD" 2>&1 | tee -a "$RUN_LOG"
