#!/usr/bin/env bash
# scripts/worker-worktree.sh — Per-card git worktree isolation helpers for agent-worker.sh.
# Defines setup_card_worktree and teardown_card_worktree (safe under set -euo pipefail).

setup_card_worktree() {
  local use_wt
  use_wt="$(printf '%s' "${WORKER_USE_WORKTREE:-0}" | tr '[:upper:]' '[:lower:]')"
  case "$use_wt" in
    1|true|yes|on) ;;
    *)
      CARD_WORK_DIR=""
      WT_BRANCH=""
      WT_BASE_SHA=""
      export CARD_WORK_DIR WT_BRANCH WT_BASE_SHA
      return 0
      ;;
  esac

  if [[ -z "${TARGET_REPO_DIR:-}" ]] || ! git -C "$TARGET_REPO_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    CARD_WORK_DIR=""
    WT_BRANCH=""
    WT_BASE_SHA=""
    export CARD_WORK_DIR WT_BRANCH WT_BASE_SHA
    return 0
  fi

  local raw_branch="${CARD_BRANCH:-}"
  if [[ -n "$raw_branch" && "$raw_branch" =~ ^[A-Za-z0-9._/-]+$ && "$raw_branch" != *".."* && "$raw_branch" != -* ]]; then
    WT_BRANCH="$raw_branch"
  else
    WT_BRANCH="ab/${CARD_ID}"
  fi

  local wt_root="${WORKER_WORKTREE_ROOT:-${TARGET_REPO_DIR%/}.worktrees}"
  CARD_WORK_DIR="${wt_root}/${WORKER_ID}-${CARD_ID}"
  WT_BASE_SHA="$(git -C "$TARGET_REPO_DIR" rev-parse HEAD 2>/dev/null || echo "")"

  git -C "$TARGET_REPO_DIR" worktree prune >/dev/null 2>&1 || true
  mkdir -p "$wt_root"

  if [[ -d "$CARD_WORK_DIR" ]] && git -C "$CARD_WORK_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    local existing_branch
    existing_branch="$(git -C "$CARD_WORK_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")"
    if [[ -n "$existing_branch" && "$existing_branch" != "HEAD" ]]; then
      WT_BRANCH="$existing_branch"
    fi
  elif git -C "$TARGET_REPO_DIR" worktree add -B "$WT_BRANCH" "$CARD_WORK_DIR" >/dev/null 2>&1; then
    :
  else
    WT_BRANCH="ab/${CARD_ID}-${WORKER_ID}"
    if ! git -C "$TARGET_REPO_DIR" worktree add -B "$WT_BRANCH" "$CARD_WORK_DIR" >/dev/null 2>&1; then
      echo "[$(date -Iseconds)] Warning: failed to create worktree at ${CARD_WORK_DIR}; continuing in ${TARGET_REPO_DIR}" >&2
      CARD_WORK_DIR=""
      WT_BRANCH=""
      WT_BASE_SHA=""
      export CARD_WORK_DIR WT_BRANCH WT_BASE_SHA
      return 0
    fi
  fi

  export CARD_WORK_DIR WT_BRANCH WT_BASE_SHA
}

teardown_card_worktree() {
  if [[ -n "${CARD_WORK_DIR:-}" && -e "$CARD_WORK_DIR" ]]; then
    local dirty cur_sha up_sha has_unpushed=0
    dirty="$(git -C "$CARD_WORK_DIR" status --porcelain 2>/dev/null || true)"
    cur_sha="$(git -C "$CARD_WORK_DIR" rev-parse HEAD 2>/dev/null || echo "")"
    up_sha="$(git -C "$CARD_WORK_DIR" rev-parse "@{u}" 2>/dev/null || echo "")"

    if [[ -n "$cur_sha" && "$cur_sha" != "${WT_BASE_SHA:-}" && "$cur_sha" != "$up_sha" ]]; then
      has_unpushed=1
    fi

    if [[ -n "$dirty" || "$has_unpushed" -eq 1 ]]; then
      echo "[$(date -Iseconds)] Preserving worktree ${CARD_WORK_DIR} (uncommitted or unpushed changes present)"
    else
      if [[ -n "${TARGET_REPO_DIR:-}" ]]; then
        git -C "$TARGET_REPO_DIR" worktree remove --force "$CARD_WORK_DIR" >/dev/null 2>&1 || true
        if [[ -n "${WT_BRANCH:-}" && -n "${WT_BASE_SHA:-}" ]]; then
          local branch_sha
          branch_sha="$(git -C "$TARGET_REPO_DIR" rev-parse --verify "refs/heads/${WT_BRANCH}" 2>/dev/null || echo "")"
          if [[ -n "$branch_sha" && "$branch_sha" == "$WT_BASE_SHA" ]]; then
            git -C "$TARGET_REPO_DIR" branch -D "$WT_BRANCH" >/dev/null 2>&1 || true
          fi
        fi
      fi
    fi
  fi

  if [[ -n "${CARD_ID:-}" && -n "${WT_BRANCH:-}" ]]; then
    if declare -F run_board_cli >/dev/null 2>&1; then
      run_board_cli edit "$CARD_ID" --branch "$WT_BRANCH" >/dev/null 2>&1 || true
    elif [[ -n "${BOARD_CLI:-}" ]]; then
      "$BOARD_CLI" edit "$CARD_ID" --branch "$WT_BRANCH" >/dev/null 2>&1 || true
    fi
  fi

  CARD_WORK_DIR=""
  WT_BRANCH=""
  WT_BASE_SHA=""
  export CARD_WORK_DIR WT_BRANCH WT_BASE_SHA
}
