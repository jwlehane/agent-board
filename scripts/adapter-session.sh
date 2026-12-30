#!/usr/bin/env bash
# scripts/adapter-session.sh — §18 readable session names & fallback helper for worker/adapters.
# Safe to source under `set -euo pipefail`.
#
# Provides:
#   - build_worker_session_name        Sets & exports SESSION_NAME and SESSION_DIR_SLUG
#   - build_standing_session_name      Prints "<worker_id> · <lane> · standing [· <card_id>]"
#   - sanitize_session_dirname         Prints safe single-segment directory basename
#   - adapter_resolve_session_flag     Resolves native naming flag (<HARNESS>_SESSION_NAME_FLAG)
#   - adapter_prepare_session          Applies native flag OR prompt line-1 + sanitized workdir symlink
#   - adapter_cleanup_session          Safely removes symlink & temp prompt file (never target files!)
#
# Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [design/planning],
# Gemini Helium (High) [build] | 2026-12-30T22:20:00Z | Ref: GBK-24d7b0ee

session_py_bin() {
  if [[ -n "${PYTHON_BIN:-}" && -x "${PYTHON_BIN}" ]]; then
    printf '%s\n' "${PYTHON_BIN}"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  elif [[ -x /usr/bin/python3 ]]; then
    printf '%s\n' "/usr/bin/python3"
  fi
}

_session_repo_dir() {
  local self_dir
  self_dir="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || echo "${BASH_SOURCE[0]}")")" && pwd)"
  cd "$self_dir/.." && pwd
}

_session_bash_sanitize() {
  local s="${1:-}"
  s="${s//$'\r'/ }"
  s="${s//$'\n'/ }"
  s="${s//$'\t'/ }"
  s="$(printf '%s' "$s" | tr -d '\000-\037\177' | sed -E 's/ +/ /g; s/^ +//; s/ +$//')"
  printf '%s' "${s:0:200}"
}

_session_bash_dirname() {
  local s="${1:-}"
  s="$(printf '%s' "$s" | sed -E 's/·/-/g; s/›/-/g; s/[^A-Za-z0-9._-]+/-/g; s/\.\.+/-/g; s/-+/-/g; s/^[._-]+//; s/[._-]+$//')"
  s="${s:0:80}"
  s="$(printf '%s' "$s" | sed -E 's/[._-]+$//')"
  printf '%s' "${s:-session}"
}

_run_sessions_py() {
  local pybin repo_dir
  pybin="$(session_py_bin)"
  repo_dir="$(_session_repo_dir)"
  if [[ -n "$pybin" && -f "$repo_dir/board/sessions.py" ]]; then
    PYTHONPATH="${repo_dir}${PYTHONPATH:+:$PYTHONPATH}" "$pybin" "$repo_dir/board/sessions.py" "$@" 2>/dev/null
    return $?
  fi
  return 1
}

sanitize_session_dirname() {
  local raw="${1:-}" out=""
  if out="$(_run_sessions_py dirname "$raw")"; then
    printf '%s' "${out:-session}"
  else
    _session_bash_dirname "$raw"
  fi
}

build_standing_session_name() {
  local wid="${1:-}" lane="${2:-general}" cid="${3:-}" out=""
  if out="$(_run_sessions_py standing --worker-id "$wid" --lane "$lane" --task-id "$cid")"; then
    printf '%s' "$out"
  else
    local raw="${wid} · ${lane:-general} · standing"
    [[ -n "$cid" ]] && raw="${raw} · ${cid}"
    _session_bash_sanitize "$raw"
  fi
}

build_worker_session_name() {
  local mode="${WORKER_SESSION_MODE:-}"
  local out="" slug=""
  if [[ "$mode" == "standing" ]]; then
    out="$(build_standing_session_name "${WORKER_ID:-}" "${CARD_ROLE:-general}" "${CARD_ID:-}")"
  elif out="$(_run_sessions_py build \
      --task-id "${CARD_ID:-}" \
      --title "${CARD_TITLE:-}" \
      --worker-id "${WORKER_ID:-}" \
      --lane "${CARD_ROLE:-general}" \
      --parent-id "${CARD_PARENT_ID:-}")"; then
    :
  else
    local short_title
    short_title="$(_session_bash_sanitize "${CARD_TITLE:-}")"
    short_title="${short_title:0:40}"
    if [[ -n "${CARD_PARENT_ID:-}" && "${CARD_PARENT_ID}" != "${CARD_ID:-}" ]]; then
      out="${CARD_PARENT_ID} › ${CARD_ID:-} · ${short_title} · ${WORKER_ID:-}"
    else
      out="${CARD_ID:-} · ${short_title} · ${WORKER_ID:-} · ${CARD_ROLE:-general}"
    fi
    out="$(_session_bash_sanitize "$out")"
  fi
  slug="$(sanitize_session_dirname "$out")"
  SESSION_NAME="$out"
  SESSION_DIR_SLUG="$slug"
  export SESSION_NAME SESSION_DIR_SLUG
}

adapter_resolve_session_flag() {
  local harness="${1:-custom}"
  local upper var_name override
  upper="$(printf '%s' "$harness" | tr '[:lower:]-' '[:upper:]_')"
  var_name="${upper}_SESSION_NAME_FLAG"
  if [[ -n "${!var_name+x}" ]]; then
    override="${!var_name}"
    case "$(printf '%s' "$override" | tr '[:upper:]' '[:lower:]')" in
      ""|none|off|false|0) printf ''; return 0 ;;
      *) printf '%s' "$override"; return 0 ;;
    esac
  fi
  case "$harness" in
    claude) printf '%s' "--name" ;;
    *) printf '' ;;
  esac
}

adapter_prepare_session() {
  local harness="${1:-custom}"
  local _bin_path="${2:-}"

  ADAPTER_SESSION_FLAGS=()
  ADAPTER_SESSION_MODE="none"
  ADAPTER_SESSION_PROMPT_FILE=""
  ADAPTER_SESSION_LINK_DIR=""
  ADAPTER_SESSION_TEMP_ROOT=""
  ADAPTER_SESSION_ORIG_PWD="$PWD"
  SESSION_WORK_DIR=""
  PROMPT=""
  if [[ -n "${PROMPT_FILE:-}" && -r "${PROMPT_FILE}" ]]; then
    PROMPT="$(cat "$PROMPT_FILE")"
  fi

  local raw_name="${SESSION_NAME:-}"
  [[ -z "$raw_name" ]] && return 0

  local clean_name=""
  if clean_name="$(_run_sessions_py sanitize "$raw_name")"; then
    :
  else
    clean_name="$(_session_bash_sanitize "$raw_name")"
  fi
  if [[ -z "$clean_name" ]]; then
    SESSION_NAME=""
    SESSION_DIR_SLUG=""
    export SESSION_NAME SESSION_DIR_SLUG
    return 0
  fi
  SESSION_NAME="$clean_name"
  SESSION_DIR_SLUG="$(sanitize_session_dirname "$SESSION_NAME")"
  export SESSION_NAME SESSION_DIR_SLUG

  local flag
  flag="$(adapter_resolve_session_flag "$harness")"
  if [[ -n "$flag" ]]; then
    ADAPTER_SESSION_MODE="flag"
    ADAPTER_SESSION_FLAGS=("$flag" "$SESSION_NAME")
    return 0
  fi

  ADAPTER_SESSION_MODE="fallback"
  local base_root="${ADAPTER_SESSION_WORKDIR_ROOT:-}"
  if [[ -n "$base_root" ]]; then
    if ! mkdir -p "$base_root" 2>/dev/null || [[ ! -w "$base_root" ]]; then
      base_root=""
    fi
  fi
  if [[ -z "$base_root" ]]; then
    base_root="$(mktemp -d)"
    chmod 700 "$base_root" 2>/dev/null || true
    ADAPTER_SESSION_TEMP_ROOT="$base_root"
  fi

  # 1. Put session name on line 1 of the prompt (idempotent).
  local first_line=""
  IFS= read -r first_line <<< "$PROMPT" || true
  if [[ "$first_line" != "$SESSION_NAME" ]]; then
    if [[ -n "$PROMPT" ]]; then
      PROMPT="${SESSION_NAME}"$'\n\n'"${PROMPT}"
    else
      PROMPT="${SESSION_NAME}"
    fi
  fi
  local prompt_tmp="${base_root}/prompt-${SESSION_DIR_SLUG}.txt"
  printf '%s' "$PROMPT" > "$prompt_tmp"
  chmod 600 "$prompt_tmp" 2>/dev/null || true
  ADAPTER_SESSION_PROMPT_FILE="$prompt_tmp"
  PROMPT_FILE="$prompt_tmp"
  export PROMPT_FILE

  # 2. Run inside a sanitized session working folder symlink so real repo files stay intact.
  local real_cwd link_path
  real_cwd="$(pwd -P)"
  link_path="${base_root}/${SESSION_DIR_SLUG}"
  ln -sfn "$real_cwd" "$link_path"
  ADAPTER_SESSION_LINK_DIR="$link_path"
  SESSION_WORK_DIR="$link_path"
  export SESSION_WORK_DIR
  cd -L "$link_path"
}

adapter_cleanup_session() {
  if [[ -n "${ADAPTER_SESSION_ORIG_PWD:-}" && -d "${ADAPTER_SESSION_ORIG_PWD}" ]]; then
    cd "$ADAPTER_SESSION_ORIG_PWD" 2>/dev/null || true
  fi
  if [[ -n "${ADAPTER_SESSION_LINK_DIR:-}" ]]; then
    rm -f "$ADAPTER_SESSION_LINK_DIR" 2>/dev/null || true
  fi
  if [[ -n "${ADAPTER_SESSION_PROMPT_FILE:-}" ]]; then
    rm -f "$ADAPTER_SESSION_PROMPT_FILE" 2>/dev/null || true
  fi
  if [[ -n "${ADAPTER_SESSION_TEMP_ROOT:-}" && -d "${ADAPTER_SESSION_TEMP_ROOT}" ]]; then
    rmdir "$ADAPTER_SESSION_TEMP_ROOT" 2>/dev/null || true
  fi
  ADAPTER_SESSION_LINK_DIR=""
  ADAPTER_SESSION_PROMPT_FILE=""
  ADAPTER_SESSION_TEMP_ROOT=""
}
