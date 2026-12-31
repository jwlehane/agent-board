#!/usr/bin/env bash
# update.sh — WAL-safe, unit-aware update script with health verification & automatic rollback.
#
# Usage:
#   bash update.sh [--force] [--tagged] [--dry-run] [--no-rollback] [--db <path>] [--health-url <url>]
set -euo pipefail

FORCE=0
TAGGED=0
DRY_RUN=0
NO_ROLLBACK=0
EXPLICIT_DB=""
EXPLICIT_HEALTH_URL=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --tagged) TAGGED=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --no-rollback) NO_ROLLBACK=1; shift ;;
    --db) EXPLICIT_DB="${2:?--db requires a path}"; shift 2 ;;
    --health-url) EXPLICIT_HEALTH_URL="${2:?--health-url requires a URL}"; shift 2 ;;
    -h|--help)
      echo "Usage: bash update.sh [--force] [--tagged] [--dry-run] [--no-rollback] [--db <path>] [--health-url <url>]"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if [[ "$DRY_RUN" -ne 1 && "$FORCE" -ne 1 ]] && [[ -n "$(git status --porcelain)" ]]; then
  echo "Error: working tree has uncommitted changes. Commit/stash them or re-run with --force." >&2
  exit 1
fi

PREV_HEAD="$(git rev-parse HEAD)"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

SERVICES=()
TIMERS=()
DBS=()
HEALTH_URLS=()

add_unique() {
  local -n arr_ref="$1"
  local val="$2"
  [[ -z "$val" ]] && return 0
  local existing
  for existing in "${arr_ref[@]:-}"; do
    [[ "$existing" == "$val" ]] && return 0
  done
  arr_ref+=("$val")
}

if [[ "${AGENT_BOARD_SKIP_SYSTEMCTL:-0}" != "1" ]] && command -v systemctl >/dev/null 2>&1; then
  while IFS= read -r unit; do
    [[ -z "$unit" ]] && continue
    case "$unit" in
      *.service) add_unique SERVICES "$unit" ;;
      *.timer) add_unique TIMERS "$unit" ;;
    esac
  done < <(systemctl --user list-units --type=service,timer --state=active --no-legend 'agent-board*' 2>/dev/null | awk '{print $1}' || true)

  for svc in "${SERVICES[@]:-}"; do
    env_line="$(systemctl --user show -p Environment --value "$svc" 2>/dev/null || true)"
    svc_db=""; svc_host="127.0.0.1"; svc_port=""
    while IFS='=' read -r k v; do
      case "$k" in
        AGENT_BOARD_DB) svc_db="$v" ;;
        AGENT_BOARD_HOST) svc_host="$v" ;;
        AGENT_BOARD_PORT) svc_port="$v" ;;
      esac
    done < <("$PYTHON_BIN" -c 'import shlex,sys
for tok in shlex.split(sys.argv[1] if len(sys.argv)>1 else ""):
    if "=" in tok: print(tok)' "$env_line" 2>/dev/null || true)
    [[ -n "$svc_db" ]] && add_unique DBS "$svc_db"
    if [[ -n "$svc_port" ]]; then
      [[ "$svc_host" == "0.0.0.0" || -z "$svc_host" ]] && svc_host="127.0.0.1"
      add_unique HEALTH_URLS "http://${svc_host}:${svc_port}/health"
    fi
  done
fi

[[ -n "$EXPLICIT_DB" ]] && DBS=("$EXPLICIT_DB")
if [[ "${#DBS[@]}" -eq 0 ]]; then
  DEFAULT_DB="${AGENT_BOARD_DB:-${XDG_DATA_HOME:-$HOME/.local/share}/agent-board/board.db}"
  DBS=("$DEFAULT_DB")
fi
[[ -n "$EXPLICIT_HEALTH_URL" ]] && HEALTH_URLS=("$EXPLICIT_HEALTH_URL")

sqlite_backup() {
  local src="$1" dst="$2"
  "$PYTHON_BIN" -c 'import os, sqlite3, sys
src, dst = sys.argv[1], sys.argv[2]
s = sqlite3.connect(src, timeout=30.0)
d = sqlite3.connect(dst, timeout=30.0)
try:
    s.backup(d)
finally:
    d.close(); s.close()
os.chmod(dst, 0o600)' "$src" "$dst"
}

TARGET_DESC="origin/main"
LATEST_TAG=""
if [[ "$TAGGED" -eq 1 ]]; then
  if [[ "$DRY_RUN" -eq 1 ]]; then
    TARGET_DESC="latest semver tag (v*)"
  else
    git fetch --tags origin
    LATEST_TAG="$(git tag -l 'v[0-9]*.[0-9]*.[0-9]*' | sort -V | tail -n 1)"
    if [[ -z "$LATEST_TAG" ]]; then
      echo "Error: no semver release tags (vX.Y.Z) found." >&2
      exit 1
    fi
    TARGET_DESC="$LATEST_TAG"
  fi
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "agent-board update --dry-run"
  echo "  repo:     $REPO_DIR ($PREV_HEAD)"
  echo "  target:   $TARGET_DESC"
  echo "  dbs:      ${DBS[*]}"
  echo "  services: ${SERVICES[*]:-(none)}"
  echo "  timers:   ${TIMERS[*]:-(none)}"
  echo "  health:   ${HEALTH_URLS[*]:-(none)}"
  exit 0
fi

BACKUPS=()
BACKUP_SRCS=()
for db in "${DBS[@]}"; do
  if [[ -f "$db" ]]; then
    bak="${db}.bak-pre-update-${TS}"
    sqlite_backup "$db" "$bak"
    BACKUPS+=("$bak")
    BACKUP_SRCS+=("$db")
    echo "✓ Backed up database (WAL-safe) to ${bak}"
  fi
done

echo "→ Updating from ${PREV_HEAD:0:7} to ${TARGET_DESC}..."
if [[ "$TAGGED" -eq 1 ]]; then
  TAG_SHA="$(git rev-parse "${LATEST_TAG}^{commit}")"
  if [[ "$TAG_SHA" == "$PREV_HEAD" ]]; then
    echo "✓ Already up to date at ${LATEST_TAG} (${PREV_HEAD:0:7})."
    exit 0
  fi
  if git symbolic-ref -q HEAD >/dev/null; then
    git merge --ff-only "$LATEST_TAG"
  else
    git checkout --detach "$LATEST_TAG"
  fi
else
  git pull --ff-only origin main
fi

echo "→ Applying pending SQLite schema migrations..."
for db in "${DBS[@]}"; do
  if [[ -f "$db" || -n "$EXPLICIT_DB" ]]; then
    "$REPO_DIR/scripts/agent-board" --db "$db" migrate
  fi
done

restart_units() {
  [[ "${AGENT_BOARD_SKIP_SYSTEMCTL:-0}" == "1" ]] && return 0
  command -v systemctl >/dev/null 2>&1 || return 0
  local u
  for u in "${SERVICES[@]:-}"; do
    [[ -z "$u" ]] && continue
    systemctl --user restart "$u"
    echo "✓ Restarted ${u}"
  done
  for u in "${TIMERS[@]:-}"; do
    [[ -z "$u" ]] && continue
    systemctl --user restart "$u"
    echo "✓ Restarted ${u}"
  done
}

restart_units

HEALTH_OK=1
HEALTH_RETRIES="${AGENT_BOARD_HEALTH_RETRIES:-10}"
for hurl in "${HEALTH_URLS[@]:-}"; do
  [[ -z "$hurl" ]] && continue
  ok_one=0
  for ((i=1; i<=HEALTH_RETRIES; i++)); do
    if "$PYTHON_BIN" -c 'import sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=2) as r:
    raise SystemExit(0 if r.status == 200 else 1)' "$hurl" 2>/dev/null; then
      ok_one=1
      break
    fi
    sleep 1
  done
  if [[ "$ok_one" -eq 1 ]]; then
    echo "✓ Health check passed: ${hurl}"
  else
    echo "✗ Health check FAILED: ${hurl}" >&2
    HEALTH_OK=0
  fi
done

if [[ "$HEALTH_OK" -ne 1 ]]; then
  if [[ "$NO_ROLLBACK" -eq 1 ]]; then
    echo "Rollback disabled (--no-rollback). Leaving updated state in place." >&2
    exit 1
  fi
  echo "→ Rolling back to ${PREV_HEAD:0:7}..." >&2
  git reset --hard "$PREV_HEAD"
  for idx in "${!BACKUPS[@]}"; do
    sqlite_backup "${BACKUPS[$idx]}" "${BACKUP_SRCS[$idx]}"
    echo "✓ Restored database from ${BACKUPS[$idx]}" >&2
  done
  restart_units || true
  echo "✗ Update rolled back after failed health check." >&2
  exit 1
fi

if [[ "${AGENT_BOARD_SKIP_DOCTOR:-0}" != "1" ]]; then
  echo "→ Running health diagnostics..."
  "$REPO_DIR/scripts/agent-board" doctor
fi
