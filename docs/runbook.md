# Runbook: supporting an Owner's Desk install

For whoever looks after a client's board. It assumes the desk profile (`sudo bash install.sh --profile desk`) on Linux with systemd, and, for hosted assistants, the tunnel from `scripts/tunnel.sh`. Run the commands on the server. Commands in a `sudo -i` block need a root shell, because the data folder is closed to everyone but the board's own user.

## Where everything is

| What | Where |
| :--- | :--- |
| Code (replaced on every install) | `/opt/agent-board`, owned by root |
| Database and token registry | `/var/lib/agent-board/board.db`, `tokens.json` (user `agent-board`, folder `0750`, files `0600`) |
| Backups (14 kept, each with a `.json` manifest) | `/var/lib/agent-board/backups/board-YYYYMMDDTHHMMSSZ.db` |
| Settings: host, port, public URL, offsite copy command | `/etc/agent-board/desk.env` |
| Services | `agent-board.service`; `agent-board-backup.timer` (02:30 nightly); `agent-board-drill.timer` (Sunday 03:30); `agent-board-tunnel.service` |
| Tunnel config and credentials | `/etc/cloudflared/agent-board.yml`, `/etc/cloudflared/agent-board.json` |
| CLI (runs as `agent-board` with the desk settings) | `sudo agent-board ...` |

Backups hold `board.db` only. `tokens.json` (hashes of every `abt_` token and approver link) is not in them: see [Moving to a new server](#moving-to-a-new-server).

## Is it healthy?

```bash
sudo agent-board doctor                                   # database, tokens file, last backup and drill
sudo agent-board public-check https://board.example.com   # the way in, as Claude sees it
systemctl status agent-board agent-board-tunnel
systemctl list-timers 'agent-board-*'
journalctl -u agent-board -n 100
```

The board itself raises a failed or overdue backup (over 2 days) or drill (over 8 days) to the top of **Today**, so the owner sees it first.

## When something is wrong

| Symptom | Do |
| :--- | :--- |
| Claude or the phone cannot reach the board | `sudo agent-board public-check https://...` and fix the first `FAIL` line; it says what to do |
| `public-check` says HTTP 530 | The tunnel is down: `systemctl restart agent-board-tunnel`, then `journalctl -u agent-board-tunnel -n 50` |
| `public-check` says HTTP 502 | The board is down: `systemctl restart agent-board`, then `journalctl -u agent-board -n 100` |
| Today: backup failed or overdue | `sudo agent-board backup` prints the reason (disk full, offsite copy command failing) |
| Today: restore drill failed | Treat the backups as unproven. `sudo agent-board drill` prints the reason; take a fresh backup and drill again before anything else |
| A phone is lost, or a token was pasted somewhere | Revoke it: `sudo agent-board token list`, then `sudo agent-board token revoke abt_xxxxxx` (the prefix from the list), or **Revoke** in **Workers → Issued Scoped Tokens** as an approver with admin rights. Assistants signed in through that token are signed out at once |
| The owner needs a new approver token | On the server: `sudo agent-board token invite --label owner-new-phone`, then open the link on the new phone within 24 hours. Or an approver with admin rights (the default for these links) uses **Workers → + Invite Approver** |
| An agent is misbehaving | **Pause** its worker on the Workers tab, or revoke its token. Either way, no agent can approve a gate card or finish one without a person's approval |

## Update

```bash
cd ~/agent-board && git pull --ff-only     # the checkout you installed from
sudo bash install.sh --profile desk
```

The installer replaces the code, keeps the database, tokens and settings (host, port, public URL, copy command), migrates the database (saving a copy next to it first), restarts the board, and ends with a backup and a drill. It exits with an error if either fails. `agent-board update` is for the personal install; on a desk it refuses and prints these two steps.

## Restore from a backup (same server)

Rehearsed on a staged desk install after a crash: the board came back with exactly the backed-up cards, and the drill and `doctor` passed.

```bash
sudo -i
systemctl stop agent-board
cd /var/lib/agent-board
ls -1 backups/                                  # newest last
B=backups/board-YYYYMMDDTHHMMSSZ.db
sha256sum "$B"; grep sha256 "${B%.db}.json"     # the two must match; if not, pick another
mkdir before-restore && mv board.db* before-restore/   # the -wal and -shm files must go too
install -o agent-board -g agent-board -m 0600 "$B" board.db
systemctl start agent-board
agent-board doctor
```

Cards made after that backup are gone from the board; they are still in `before-restore/board.db` until you delete it. Tokens are untouched.

## Moving to a new server

1. Install on the new server with the same `--port`, and copy the newest backup across (from `backups/` or the offsite copy), then restore it as above.
2. Copy `/var/lib/agent-board/tokens.json` from the old server if its disk is still readable (`install -o agent-board -g agent-board -m 0600`). If not, every token must be issued again: the owner's with `sudo agent-board token invite`, a new one for each worker, and hosted assistants reconnect through OAuth.
3. Copy `/etc/cloudflared/agent-board.json` to the same path, then run `sudo bash scripts/tunnel.sh setup --hostname board.example.com --port PORT`. It logs in to Cloudflare once and reuses the tunnel. Without the credentials file, delete the old tunnel first (`cloudflared tunnel delete agent-board`).
4. `sudo agent-board public-check https://board.example.com`.

## Remove a desk install

Take a final backup and keep a copy somewhere else first.

```bash
sudo -i
systemctl disable --now agent-board.service agent-board-backup.timer agent-board-drill.timer agent-board-tunnel.service
rm -f /etc/systemd/system/agent-board*.service /etc/systemd/system/agent-board*.timer && systemctl daemon-reload
rm -rf /opt/agent-board /usr/local/bin/agent-board /etc/agent-board
cloudflared tunnel delete agent-board && rm -f /etc/cloudflared/agent-board.*
rm -rf /var/lib/agent-board && userdel agent-board          # the data: last, and only with a copy elsewhere
```

The DNS record for the hostname stays in Cloudflare until you delete it there.

## Never

- Paste a human approver token into an assistant, an agent's config, a chat or a ticket.
- Set `AGENT_BOARD_LOCAL_ADMIN=1` or `AGENT_BOARD_LOCAL_HUMAN=1` on a desk, or start the board with `--local-human` where an agent runs.
- Edit `board.db` while `agent-board.service` runs.
