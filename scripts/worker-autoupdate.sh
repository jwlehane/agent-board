#!/usr/bin/env bash
# scripts/worker-autoupdate.sh — Opt-in throttled auto-updater for clean worker checkouts.
#
# Env:
#   WORKER_AUTO_UPDATE_CHANNEL      tagged (default) | main
#   WORKER_AUTO_UPDATE_INTERVAL_SEC 21600 (6h default)
#   AGENT_BOARD_AUTOUPDATE_STAMP    override stamp path
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CHANNEL="${WORKER_AUTO_UPDATE_CHANNEL:-tagged}"
INTERVAL="${WORKER_AUTO_UPDATE_INTERVAL_SEC:-21600}"
STAMP="${AGENT_BOARD_AUTOUPDATE_STAMP:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-board/worker_autoupdate.stamp}"

if ! [[ "$INTERVAL" =~ ^[0-9]+$ ]]; then
  INTERVAL=21600
fi

NOW="$(date +%s)"
if [[ -f "$STAMP" ]]; then
  LAST="$(cat "$STAMP" 2>/dev/null || echo 0)"
  if [[ "$LAST" =~ ^[0-9]+$ ]] && (( NOW - LAST < INTERVAL )); then
    exit 0
  fi
fi

mkdir -p "$(dirname "$STAMP")"
echo "$NOW" > "$STAMP"

if [[ ! -d "$REPO_DIR/.git" ]]; then
  echo "[$(date -Iseconds)] worker-autoupdate: skipping (not a git checkout)"
  exit 0
fi

cd "$REPO_DIR"
if [[ -n "$(git status --porcelain)" ]]; then
  echo "[$(date -Iseconds)] worker-autoupdate: skipping (working tree has local changes)"
  exit 0
fi

PREV_HEAD="$(git rev-parse HEAD)"
case "$CHANNEL" in
  main)
    git pull --ff-only origin main >/dev/null
    NEW_HEAD="$(git rev-parse HEAD)"
    if [[ "$NEW_HEAD" != "$PREV_HEAD" ]]; then
      echo "[$(date -Iseconds)] worker-autoupdate: updated main ${PREV_HEAD:0:7} -> ${NEW_HEAD:0:7}"
    fi
    ;;
  tagged|*)
    git fetch --tags origin >/dev/null
    LATEST_TAG="$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' | sort -V | tail -n 1)"
    if [[ -z "$LATEST_TAG" ]]; then
      echo "[$(date -Iseconds)] worker-autoupdate: no semver tags found; skipping"
      exit 0
    fi
    TAG_SHA="$(git rev-parse "${LATEST_TAG}^{commit}")"
    if [[ "$TAG_SHA" == "$PREV_HEAD" ]]; then
      exit 0
    fi
    if git symbolic-ref -q HEAD >/dev/null; then
      git merge --ff-only "$LATEST_TAG" >/dev/null
    else
      git checkout --detach "$LATEST_TAG" >/dev/null
    fi
    echo "[$(date -Iseconds)] worker-autoupdate: updated to ${LATEST_TAG} (${TAG_SHA:0:7})"
    ;;
esac
