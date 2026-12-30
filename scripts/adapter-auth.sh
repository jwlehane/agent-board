#!/usr/bin/env bash
# scripts/adapter-auth.sh — Zero-token local auth preflight check (exit code 78).
# Safe to source under `set -euo pipefail`.
#
# Never reads or greps task transcripts, prompts, or run logs.
# Returns 0 when local harness credentials look present, or 78 when sign-in is required.
#
# Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [design/plan],
# Gemini Helium (High) [build] | 2026-12-30T22:12:00Z | Ref: GBK-df56ba25

ADAPTER_AUTH_EXIT=78

_adapter_any_nonempty_file() {
  local f
  for f in "$@"; do
    [[ -n "$f" && -s "$f" ]] && return 0
  done
  return 1
}

_adapter_any_env_set() {
  local v
  for v in "$@"; do
    [[ -n "${!v:-}" ]] && return 0
  done
  return 1
}

_adapter_run_custom_auth_cmd() {
  local cmd="$1"
  local pybin="" rc=0
  pybin="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"
  if [[ -x "$pybin" ]]; then
    (
      unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN
      exec "$pybin" -I -c '
import subprocess, sys
try:
    p = subprocess.run(["bash", "-c", sys.argv[1]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    sys.exit(0 if p.returncode == 0 else 78)
except Exception:
    sys.exit(78)
' "$cmd"
    ) || rc=$?
  else
    (
      unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN
      bash -c "$cmd" >/dev/null 2>&1
    ) || rc=$?
  fi
  [[ "$rc" -eq 0 ]] && return 0
  return "$ADAPTER_AUTH_EXIT"
}

_adapter_claude_status_probe() {
  local bin_path="$1"
  [[ "${CLAUDE_AUTH_STATUS_PROBE:-1}" == "0" ]] && return 1
  [[ -n "$bin_path" && -x "$bin_path" ]] || return 1
  local pybin=""
  pybin="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"
  [[ -x "$pybin" ]] || return 1
  (
    unset AGENT_BOARD_TOKEN WORKER_BOARD_TOKEN
    exec "$pybin" -I -c '
import json, subprocess, sys
try:
    p = subprocess.run([sys.argv[1], "auth", "status", "--json"], capture_output=True, text=True, timeout=5)
except Exception:
    sys.exit(1)
if p.returncode != 0:
    sys.exit(1)
raw = (p.stdout or "").strip()
if not raw:
    sys.exit(0)
try:
    data = json.loads(raw)
except ValueError:
    sys.exit(0)
if isinstance(data, dict) and "loggedIn" in data:
    sys.exit(0 if data.get("loggedIn") is True else 1)
sys.exit(0)
' "$bin_path"
  )
}

_adapter_claude_json_logged_in() {
  local json_file="${HOME:-}/.claude.json"
  [[ -s "$json_file" ]] || return 1
  local pybin=""
  pybin="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"
  [[ -x "$pybin" ]] || return 1
  "$pybin" -I -c '
import json, sys
try:
    d = json.loads(open(sys.argv[1], encoding="utf-8", errors="replace").read())
except Exception:
    sys.exit(1)
sys.exit(0 if isinstance(d, dict) and bool(d.get("oauthAccount")) else 1)
' "$json_file" >/dev/null 2>&1
}

adapter_check_auth() {
  local harness="${1:-custom}" bin_path="${2:-}"
  local norm_h="${harness,,}"
  [[ "$norm_h" == "agy-headless" ]] && norm_h="agy"
  local upper_h var_name override_cmd=""
  upper_h="$(printf '%s' "$norm_h" | tr '[:lower:]-' '[:upper:]_')"
  var_name="${upper_h}_AUTH_CHECK_CMD"
  override_cmd="${!var_name:-${WORKER_AUTH_CHECK_CMD:-}}"
  if [[ -n "$override_cmd" ]]; then
    _adapter_run_custom_auth_cmd "$override_cmd"
    return $?
  fi

  local xdg_cfg="${XDG_CONFIG_HOME:-${HOME:-}/.config}"
  local xdg_data="${XDG_DATA_HOME:-${HOME:-}/.local/share}"
  local agy_hl="${xdg_data}/agy-headless-home"
  local claude_dir="${CLAUDE_CONFIG_DIR:-${HOME:-}/.claude}"
  local codex_dir="${CODEX_HOME:-${HOME:-}/.codex}"

  case "$norm_h" in
    agy)
      _adapter_any_env_set GEMINI_API_KEY GOOGLE_API_KEY && return 0
      [[ -n "${AGY_AUTH_FILE:-}" && -s "${AGY_AUTH_FILE}" ]] && return 0
      _adapter_any_nonempty_file \
        "${xdg_cfg}/antigravity/credential-user-scope" \
        "${xdg_cfg}/antigravity/auth.json" \
        "${xdg_cfg}/antigravity/credentials.json" \
        "${xdg_cfg}/agy/auth.json" \
        "${xdg_cfg}/agy/credentials.json" \
        "${HOME:-}/.gemini/oauth_creds.json" \
        "${HOME:-}/.gemini/google_accounts.json" \
        "${HOME:-}/.gemini/antigravity-cli/auth.json" \
        "${HOME:-}/.gemini/antigravity-cli/credentials.json" \
        "${HOME:-}/.gemini/antigravity-cli/oauth_creds.json" \
        "${agy_hl}/.gemini/oauth_creds.json" \
        "${agy_hl}/.gemini/google_accounts.json" \
        "${agy_hl}/.config/antigravity/credential-user-scope" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    claude)
      _adapter_any_env_set ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN && return 0
      _adapter_any_nonempty_file \
        "${claude_dir}/.credentials.json" \
        "${claude_dir}/credentials.json" && return 0
      _adapter_claude_json_logged_in && return 0
      _adapter_claude_status_probe "$bin_path" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    codex)
      _adapter_any_env_set OPENAI_API_KEY CODEX_API_KEY && return 0
      _adapter_any_nonempty_file \
        "${codex_dir}/auth.json" \
        "${xdg_cfg}/codex/auth.json" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    grok)
      _adapter_any_env_set XAI_API_KEY GROK_API_KEY && return 0
      _adapter_any_nonempty_file \
        "${HOME:-}/.grok/auth.json" \
        "${HOME:-}/.grok/credentials.json" \
        "${HOME:-}/.grok/user-settings.json" \
        "${xdg_cfg}/grok/auth.json" \
        "${xdg_cfg}/grok/credentials.json" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    aider)
      _adapter_any_env_set OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY OPENROUTER_API_KEY \
        DEEPSEEK_API_KEY XAI_API_KEY AZURE_API_KEY GROQ_API_KEY OLLAMA_API_BASE && return 0
      _adapter_any_nonempty_file \
        "${HOME:-}/.aider.conf.yml" \
        "${HOME:-}/.aider.oauth.json" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    opencode)
      _adapter_any_env_set ANTHROPIC_API_KEY OPENAI_API_KEY GEMINI_API_KEY OPENROUTER_API_KEY \
        XAI_API_KEY GROQ_API_KEY DEEPSEEK_API_KEY && return 0
      _adapter_any_nonempty_file \
        "${xdg_data}/opencode/auth.json" \
        "${xdg_cfg}/opencode/auth.json" \
        "${HOME:-}/.opencode/auth.json" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    muse)
      [[ -n "${MUSE_CMD:-}" ]] && return 0
      _adapter_any_env_set MUSE_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY GEMINI_API_KEY && return 0
      _adapter_any_nonempty_file \
        "${xdg_cfg}/muse/auth.json" \
        "${HOME:-}/.muse/auth.json" && return 0
      return "$ADAPTER_AUTH_EXIT"
      ;;
    custom|*)
      return 0
      ;;
  esac
}

adapter_preflight_auth() {
  local harness="${1:-custom}" bin_path="${2:-}"
  [[ "${ADAPTER_AUTH_CHECK:-1}" == "0" ]] && return 0
  if ! adapter_check_auth "$harness" "$bin_path"; then
    local msg="[$(date -Iseconds)] ${harness}-adapter AUTH_REQUIRED: zero-token local auth check failed (exit=${ADAPTER_AUTH_EXIT})"
    echo "$msg" >&2
    if [[ -n "${RUN_LOG:-}" ]]; then
      echo "$msg" >> "$RUN_LOG" 2>/dev/null || true
    fi
    return "$ADAPTER_AUTH_EXIT"
  fi
  return 0
}
