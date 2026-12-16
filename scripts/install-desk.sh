#!/usr/bin/env bash
# install-desk.sh: install agent-board as a client's "Owner's Desk" server.
#
# What the desk profile adds to a plain install:
#   - The board runs as its own system user (default: agent-board), so an agent
#     running as a person's login cannot open board.db or tokens.json.
#   - Loopback admin is off: every request needs a token, even from this machine.
#   - systemd system units with filesystem hardening, plus a nightly backup and a
#     weekly restore drill. Both record their result, and Today shows a failure.
#   - The owner gets a one-time approver link on this terminal. Opening it creates
#     their human approver token in their browser. No admin token is written to disk.
#
# Usage (as root, from a checkout of agent-board):
#   sudo bash install.sh --profile desk [--public-url https://board.example.com]
#     [--host 127.0.0.1] [--port 8731] [--user agent-board]
#     [--backup-copy-cmd 'rclone copy {file} client-drive:agent-board']
#     [--no-human-token] [--no-start]
#
# Re-running upgrades the code in place; the database and tokens are kept and
# migrations run (with an automatic pre-migration backup). The host, port, public
# URL and backup copy command from the last run are kept unless a flag sets them.
#
# For tests only: --prefix DIR writes everything under DIR, and --no-user uses
# the current user instead of creating one. Together they need no root.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST=""   # empty: keep the last run's value, else 127.0.0.1
PORT=""   # empty: keep the last run's value, else 8731
PUBLIC_URL=""
SVC_USER="agent-board"
PREFIX=""
CREATE_USER=1
START=1
HUMAN_TOKEN=1
COPY_CMD=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --public-url) PUBLIC_URL="$2"; shift 2 ;;
    --user) SVC_USER="$2"; shift 2 ;;
    --backup-copy-cmd) COPY_CMD="$2"; shift 2 ;;
    --prefix) PREFIX="${2%/}"; shift 2 ;;
    --no-user) CREATE_USER=0; shift ;;
    --no-start) START=0; shift ;;
    --no-human-token) HUMAN_TOKEN=0; shift ;;
    -h|--help) sed -n '2,27p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

if [[ ! "$SVC_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; then
  echo "Invalid --user '$SVC_USER'." >&2; exit 2
fi
if [[ -n "$PORT" && ! "$PORT" =~ ^[0-9]{1,5}$ ]]; then
  echo "Invalid --port '$PORT'." >&2; exit 2
fi
if [[ "$COPY_CMD" == *"'"* || "$COPY_CMD" == *$'\n'* ]]; then
  echo "--backup-copy-cmd cannot contain single quotes or newlines." >&2; exit 2
fi
if [[ "$PUBLIC_URL" =~ [[:space:]\'\"] ]]; then
  echo "Invalid --public-url '$PUBLIC_URL'." >&2; exit 2
fi
if [[ "$CREATE_USER" -eq 0 ]]; then
  SVC_USER="$(id -un)"
fi
if [[ "$(id -u)" -ne 0 && ( -z "$PREFIX" || "$CREATE_USER" -eq 1 ) ]]; then
  echo "The desk profile creates a system user and system services. Run it with sudo." >&2
  exit 1
fi

PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "python3 is required (3.10 or newer)." >&2; exit 1
fi
if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "python3 3.10 or newer is required." >&2; exit 1
fi

APP_DIR="$PREFIX/opt/agent-board"
DATA_DIR="$PREFIX/var/lib/agent-board"
BACKUP_DIR="$DATA_DIR/backups"
ETC_DIR="$PREFIX/etc/agent-board"
ENV_FILE="$ETC_DIR/desk.env"
UNIT_DIR="$PREFIX/etc/systemd/system"
BIN_DIR="$PREFIX/usr/local/bin"

# An upgrade keeps the address the board, and the tunnel in front of it, already use.
if [[ -f "$ENV_FILE" ]]; then
  if [[ -z "$HOST" ]]; then HOST="$(sed -n 's/^AGENT_BOARD_HOST=//p' "$ENV_FILE" | tail -1)"; fi
  if [[ -z "$PORT" ]]; then PORT="$(sed -n 's/^AGENT_BOARD_PORT=//p' "$ENV_FILE" | tail -1)"; fi
fi
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8731}"
if [[ ! "$PORT" =~ ^[0-9]{1,5}$ ]]; then
  echo "Invalid port '$PORT' (from $ENV_FILE). Pass --port." >&2; exit 2
fi
if [[ ! "$HOST" =~ ^[A-Za-z0-9.:_-]+$ ]]; then
  echo "Invalid host '$HOST' (from $ENV_FILE). Pass --host." >&2; exit 2
fi

# 1. The service user owns the data and nothing else.
if [[ "$CREATE_USER" -eq 1 ]] && ! id -u "$SVC_USER" >/dev/null 2>&1; then
  NOLOGIN="$(command -v nologin || echo /usr/sbin/nologin)"
  useradd --system --user-group --home-dir "$DATA_DIR" --no-create-home --shell "$NOLOGIN" "$SVC_USER"
  echo "✓ Created system user $SVC_USER"
fi
SVC_GROUP="$(id -gn "$SVC_USER")"

# An upgrade stops the board first, so it never runs old code against a database
# the new code has migrated, or new code half copied. Step 9 starts it again.
HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then HAVE_SYSTEMD=1; fi
if [[ "$HAVE_SYSTEMD" -eq 1 ]] && systemctl is-active --quiet agent-board.service 2>/dev/null; then
  if [[ "$START" -eq 1 ]]; then
    systemctl stop agent-board.service
    echo "✓ Stopped agent-board.service for the upgrade"
  else
    echo "! agent-board.service is running and --no-start leaves it on the old code. Restart it: systemctl restart agent-board" >&2
  fi
fi

# 2. Code: root-owned, world-readable, not writable by the service user.
mkdir -p "$APP_DIR" "$DATA_DIR" "$BACKUP_DIR" "$ETC_DIR" "$UNIT_DIR" "$BIN_DIR"
STAGE="$(mktemp -d "$PREFIX/opt/.agent-board-stage.XXXXXX" 2>/dev/null || mktemp -d)"
tar -C "$REPO_DIR" --exclude=.git --exclude=tests --exclude='__pycache__' --exclude='*.pyc' -cf - . | tar -C "$STAGE" -xf -
rm -rf "$APP_DIR.old"
if [[ -d "$APP_DIR" ]]; then mv "$APP_DIR" "$APP_DIR.old"; fi
mv "$STAGE" "$APP_DIR"
rm -rf "$APP_DIR.old"
chmod -R go+rX,go-w "$APP_DIR"
if [[ "$(id -u)" -eq 0 && -z "$PREFIX" ]]; then chown -R root:root "$APP_DIR"; fi
echo "✓ Installed code to $APP_DIR"

# 3. Data: only the service user can read it.
chown "$SVC_USER:$SVC_GROUP" "$DATA_DIR" "$BACKUP_DIR"
chmod 0750 "$DATA_DIR"
chmod 0700 "$BACKUP_DIR"

# 4. Settings. Readable by root and the service user only.
OLD_COPY_LINE=""
if [[ -f "$ENV_FILE" ]]; then
  # Keep what was set before unless a flag overrides it.
  OLD_PUBLIC_URL="$(sed -n 's/^AGENT_BOARD_PUBLIC_URL=//p' "$ENV_FILE")"
  OLD_COPY_LINE="$(grep '^AGENT_BOARD_BACKUP_COPY_CMD=' "$ENV_FILE" || true)"
  if [[ -z "$PUBLIC_URL" ]]; then PUBLIC_URL="$OLD_PUBLIC_URL"; fi
fi
{
  echo "# agent-board desk settings (written by install-desk.sh)"
  echo "AGENT_BOARD_PROFILE=desk"
  echo "AGENT_BOARD_HOST=$HOST"
  echo "AGENT_BOARD_PORT=$PORT"
  echo "AGENT_BOARD_PUBLIC_URL=$PUBLIC_URL"
  echo "AGENT_BOARD_DB=$DATA_DIR/board.db"
  echo "AGENT_BOARD_TOKENS=$DATA_DIR/tokens.json"
  echo "AGENT_BOARD_BACKUP_DIR=$BACKUP_DIR"
  echo "AGENT_BOARD_LOCAL_ADMIN=0"
  echo "AGENT_BOARD_LOCAL_HUMAN=0"
  echo "PYTHONPATH=$APP_DIR"
  echo "HOME=$DATA_DIR"
  # Single quotes: read the same way by bash and by systemd's EnvironmentFile.
  if [[ -n "$COPY_CMD" ]]; then
    echo "AGENT_BOARD_BACKUP_COPY_CMD='$COPY_CMD'"
  elif [[ -n "$OLD_COPY_LINE" ]]; then
    echo "$OLD_COPY_LINE"
  fi
} > "$ENV_FILE.tmp"
chmod 0640 "$ENV_FILE.tmp"
if [[ "$(id -u)" -eq 0 ]]; then chown "root:$SVC_GROUP" "$ENV_FILE.tmp"; fi
mv "$ENV_FILE.tmp" "$ENV_FILE"
echo "✓ Wrote $ENV_FILE"

# 5. systemd units. Paths inside units are the real ones (no --prefix), because
#    --prefix is only for staging and tests.
REAL_APP="${APP_DIR#"$PREFIX"}"
REAL_DATA="${DATA_DIR#"$PREFIX"}"
REAL_ENV="${ENV_FILE#"$PREFIX"}"
HARDENING="NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=${REAL_DATA}
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
UMask=0077"

cat > "$UNIT_DIR/agent-board.service" <<EOF
[Unit]
Description=Agent Board (Owner's Desk) on ${HOST}:${PORT}
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SVC_USER}
Group=${SVC_GROUP}
WorkingDirectory=${REAL_APP}
EnvironmentFile=${REAL_ENV}
ExecStart=${PYTHON_BIN} -m board.server
Restart=on-failure
RestartSec=3s
${HARDENING}

[Install]
WantedBy=multi-user.target
EOF

cat > "$UNIT_DIR/agent-board-backup.service" <<EOF
[Unit]
Description=Agent Board nightly backup

[Service]
Type=oneshot
User=${SVC_USER}
Group=${SVC_GROUP}
WorkingDirectory=${REAL_APP}
EnvironmentFile=${REAL_ENV}
ExecStart=${PYTHON_BIN} -m board.cli backup
${HARDENING}
EOF

cat > "$UNIT_DIR/agent-board-backup.timer" <<'EOF'
[Unit]
Description=Run the Agent Board backup every night

[Timer]
OnCalendar=*-*-* 02:30:00
RandomizedDelaySec=20m
Persistent=true

[Install]
WantedBy=timers.target
EOF

cat > "$UNIT_DIR/agent-board-drill.service" <<EOF
[Unit]
Description=Agent Board restore drill (restores the newest backup into a scratch dir and checks it)

[Service]
Type=oneshot
User=${SVC_USER}
Group=${SVC_GROUP}
WorkingDirectory=${REAL_APP}
EnvironmentFile=${REAL_ENV}
ExecStart=${PYTHON_BIN} -m board.cli drill
${HARDENING}
EOF

cat > "$UNIT_DIR/agent-board-drill.timer" <<'EOF'
[Unit]
Description=Run the Agent Board restore drill every week

[Timer]
OnCalendar=Sun *-*-* 03:30:00
RandomizedDelaySec=20m
Persistent=true

[Install]
WantedBy=timers.target
EOF
echo "✓ Wrote systemd units to $UNIT_DIR"

# 6. A CLI wrapper that runs as the service user with the desk settings.
cat > "$BIN_DIR/agent-board" <<EOF
#!/usr/bin/env bash
# agent-board (desk): runs the CLI as ${SVC_USER} against the desk's own board.
set -euo pipefail
if [[ "\$(id -un)" != "${SVC_USER}" ]]; then
  if [[ "\$(id -u)" -ne 0 ]]; then exec sudo "\$0" "\$@"; fi
  exec runuser -u "${SVC_USER}" -- "\$0" "\$@"
fi
set -a
# shellcheck disable=SC1091
. "${REAL_ENV}"
set +a
exec "${PYTHON_BIN}" -m board.cli "\$@"
EOF
chmod 0755 "$BIN_DIR/agent-board"
echo "✓ Installed CLI wrapper $BIN_DIR/agent-board (runs as $SVC_USER)"

# Run a command as the service user with the desk settings loaded.
as_service() {
  local loader='set -a; . "$1"; set +a; shift; exec "$@"'
  if [[ "$(id -un)" == "$SVC_USER" ]]; then
    bash -c "$loader" _ "$ENV_FILE" "$@"
  else
    runuser -u "$SVC_USER" -- bash -c "$loader" _ "$ENV_FILE" "$@"
  fi
}

# 7. Create or migrate the database as the service user.
(cd "$APP_DIR" && as_service "$PYTHON_BIN" -m board.cli migrate >/dev/null)
chmod 0600 "$DATA_DIR"/board.db* 2>/dev/null || true
echo "✓ Database ready at $DATA_DIR/board.db"

# 8. The owner's approver link: a one-time link, made here on the terminal, that
#    creates the owner's human approver token in their own browser. Only its hash
#    is stored, it works once, and it expires in 24 hours.
if [[ "$HUMAN_TOKEN" -eq 1 && ! -s "$DATA_DIR/tokens.json" ]]; then
  BOARD_URL="${PUBLIC_URL:-http://${HOST}:${PORT}}"
  if [[ -t 0 && -t 1 ]]; then
    echo ""
    echo "Next: your approver link. Only a person can approve gate cards; this link gives you the token that does."
    echo "Open it on your own phone or browser. Never paste it into an assistant or an agent's config."
    if CODE="$(cd "$APP_DIR" && as_service "$PYTHON_BIN" -m board.tokens invite --label owner --path "$DATA_DIR/tokens.json")"; then
      echo ""
      echo "  Your approver link (works once, expires in 24 hours):"
      echo "    ${BOARD_URL}/#invite=${CODE}"
      if [[ -z "$PUBLIC_URL" ]]; then
        echo "  That address only works from this machine. If you reach the board another way, open it"
        echo "  there and add #invite=${CODE} to the end of the address."
      fi
      echo ""
    else
      echo "  Skipped. Later, run in a terminal: sudo agent-board token invite"
    fi
  else
    echo "  No terminal: run later: sudo agent-board token invite"
  fi
fi

# 9. Start services, then prove the backup pipeline works once.
if [[ "$START" -eq 1 ]]; then
  if [[ "$HAVE_SYSTEMD" -eq 1 ]]; then
    systemctl daemon-reload
    systemctl enable --now agent-board.service agent-board-backup.timer agent-board-drill.timer
    systemctl restart agent-board.service
    echo "✓ Started agent-board.service and the backup and drill timers"
  else
    echo "! systemd is not running here; start the units on the target host." >&2
  fi
fi

(cd "$APP_DIR" && as_service "$PYTHON_BIN" -m board.cli backup) || { echo "First backup failed; see above." >&2; exit 1; }
(cd "$APP_DIR" && as_service "$PYTHON_BIN" -m board.cli drill) || { echo "First restore drill failed; see above." >&2; exit 1; }

echo ""
echo "✓ Owner's Desk installed. The board listens on http://${HOST}:${PORT} as user ${SVC_USER}."
echo "  Every request needs a token, even from this machine."
echo "  Give each assistant its own lane token from the web UI; give an advisor an advisor token."
if [[ -z "$PUBLIC_URL" ]]; then
  echo "  To reach it from Claude on the web or a phone, put it on HTTPS with Cloudflare Tunnel:"
  echo "    sudo bash scripts/tunnel.sh setup --hostname board.example.com --port ${PORT}"
  echo "  (or Tailscale Funnel, then re-run with --public-url https://your-board-host)"
fi
echo "  Check it: sudo agent-board doctor"
