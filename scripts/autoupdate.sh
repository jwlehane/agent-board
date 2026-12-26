#!/usr/bin/env bash
# scripts/autoupdate.sh — Opt-in weekly/daily auto-update systemd timer for agent-board.
#
# Usage:
#   bash scripts/autoupdate.sh enable|disable|status [--schedule weekly|daily] [--unit-dir <dir>] [--no-systemctl]
set -euo pipefail

ACTION="${1:-status}"
shift || true

SCHEDULE="weekly"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
NO_SYSTEMCTL=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --schedule) SCHEDULE="${2:?--schedule requires weekly or daily}"; shift 2 ;;
    --unit-dir) UNIT_DIR="${2:?--unit-dir requires a path}"; shift 2 ;;
    --no-systemctl) NO_SYSTEMCTL=1; shift ;;
    -h|--help)
      echo "Usage: bash scripts/autoupdate.sh enable|disable|status [--schedule weekly|daily] [--unit-dir <dir>] [--no-systemctl]"
      exit 0
      ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SVC_FILE="$UNIT_DIR/agent-board-autoupdate.service"
TMR_FILE="$UNIT_DIR/agent-board-autoupdate.timer"

case "$SCHEDULE" in
  weekly) ON_CAL="Sun 03:30:00" ;;
  daily) ON_CAL="*-*-* 03:30:00" ;;
  *) echo "Error: --schedule must be 'weekly' or 'daily'." >&2; exit 2 ;;
esac

case "$ACTION" in
  enable)
    mkdir -p "$UNIT_DIR"
    cat > "$SVC_FILE" <<EOF
[Unit]
Description=Agent Board automatic tagged update (with SQLite backup & rollback)
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=${REPO_DIR}
ExecStart=/usr/bin/env bash "${REPO_DIR}/update.sh" --tagged
StandardOutput=journal
StandardError=journal
EOF
    cat > "$TMR_FILE" <<EOF
[Unit]
Description=Schedule Agent Board automatic tagged updates (${SCHEDULE})

[Timer]
OnCalendar=${ON_CAL}
RandomizedDelaySec=1800
Persistent=true

[Install]
WantedBy=timers.target
EOF
    if [[ "$NO_SYSTEMCTL" -ne 1 ]] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user daemon-reload
      systemctl --user enable --now agent-board-autoupdate.timer
      echo "✓ Enabled agent-board-autoupdate.timer (${SCHEDULE}: ${ON_CAL})"
    else
      echo "✓ Wrote ${SVC_FILE} and ${TMR_FILE} (${SCHEDULE}: ${ON_CAL})"
    fi
    ;;
  disable)
    if [[ "$NO_SYSTEMCTL" -ne 1 ]] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user disable --now agent-board-autoupdate.timer 2>/dev/null || true
    fi
    rm -f "$SVC_FILE" "$TMR_FILE"
    if [[ "$NO_SYSTEMCTL" -ne 1 ]] && command -v systemctl >/dev/null 2>&1; then
      systemctl --user daemon-reload 2>/dev/null || true
    fi
    echo "✓ Disabled and removed agent-board-autoupdate units"
    ;;
  status)
    if [[ -f "$TMR_FILE" ]]; then
      echo "agent-board-autoupdate: installed (${TMR_FILE})"
      grep -E '^OnCalendar=' "$TMR_FILE" || true
      if [[ "$NO_SYSTEMCTL" -ne 1 ]] && command -v systemctl >/dev/null 2>&1; then
        systemctl --user is-active agent-board-autoupdate.timer || true
      fi
    else
      echo "agent-board-autoupdate: disabled"
    fi
    ;;
  *)
    echo "Unknown action: ${ACTION} (use enable, disable, or status)" >&2
    exit 2
    ;;
esac
