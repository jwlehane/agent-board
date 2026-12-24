# Runbook: supporting an Owner's Desk install

For whoever looks after a client's board. It assumes the desk profile (`sudo bash install.sh --profile desk`) on Linux with systemd, and, for hosted assistants, the tunnel from `scripts/tunnel.sh`. Run the commands on the server. Commands in a `sudo -i` block need a root shell, because the data folder is closed to everyone but the board's own user.

## Where everything is

| What | Where |
| :--- | :--- |
| Code (replaced on every install) | `/opt/agent-board`, owned by root |
| Database and token registry | `/var/lib/agent-board/board.db`, `tokens.json` (user `agent-board`, folder `0750`, files `0600`) |
| Backups (14 kept) | `/var/lib/agent-board/backups/`: for each, `board-YYYYMMDDTHHMMSSZ.db`, `.tokens.json` and the `.json` manifest with both checksums. The offsite copy command gets all three |
| Settings: host, port, public URL, offsite copy command | `/etc/agent-board/desk.env` |
| Services | `agent-board.service`; `agent-board-backup.timer` (02:30 nightly); `agent-board-drill.timer` (Sunday 03:30); `agent-board-tunnel.service` |
| Tunnel config and credentials | `/etc/cloudflared/agent-board.yml`, `/etc/cloudflared/agent-board.json` |
| CLI (runs as `agent-board` with the desk settings) | `sudo agent-board ...` |

A backup holds the database and the token registry. The registry stores hashes, never a usable token, so a backup can sit in the client's cloud drive, and it is all a new server needs.

## Is it healthy?

```bash
sudo agent-board doctor                                   # the board answering, database, tokens, last backup and drill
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
| Someone accidentally pasted a secret into a comment | Click **Redact** on the comment as an admin (or `POST /api/tasks/<id>/comments/<comment_id>/redact`). This replaces the comment text, scrubs matching `events.payload` entries, and logs a redacted `credential_audit_log` entry. Rotate the exposed credential immediately |
| Installed phone app (PWA) shows stale or cached read-only cards | Sign out to wipe the service-worker cache automatically (it also clears on `401`). The service worker never caches `/api/tokens`, `/api/invites`, `/api/audit`, `/api/notifications`, `/oauth/*`, or `/mcp` |

## Update

```bash
cd ~/agent-board && git pull --ff-only     # the checkout you installed from
sudo bash install.sh --profile desk
```

The installer stops the board, replaces the code, keeps the database, tokens and settings (host, port, public URL, copy command), migrates the database (saving a copy next to it first), starts the board, and ends with a backup and a drill. It exits with an error if either fails. `agent-board update` is for the personal install; on a desk it refuses and prints these two steps.

## Restore from a backup (same server)

```bash
sudo agent-board restore --list            # every backup, oldest first: time, cards, tokens; a damaged one says NOT USABLE
sudo systemctl stop agent-board
sudo agent-board restore                   # the newest, or name one: sudo agent-board restore board-YYYYMMDDTHHMMSSZ.db
sudo systemctl start agent-board
sudo agent-board doctor
sudo agent-board backup && sudo agent-board drill
```

- **Checks first.** `restore` checks the backup against its manifest and runs SQLite's integrity check before it touches anything, so a bad backup changes nothing. It refuses while the board still answers, and asks before it replaces the board.
- **Nothing is deleted.** The board it replaces, with its `-wal` and `-shm` files, goes into `/var/lib/agent-board/before-restore-<time>/`. Cards made after the backup live on there until you delete that folder.
- **Today's tokens stay.** On the same server, the tokens in use now are kept, so a token revoked since the backup stays revoked. `--tokens backup` puts the backup's tokens back instead and names each revoked token it revives.
- **Back up again at once.** Until the next backup, the newest one is not the board you restored, so the drill would fail.

## Moving to a new server

1. Install on the new server with the same port: `sudo bash install.sh --profile desk --port PORT --no-human-token`. The backup brings the owner's token.
2. Copy the backup's three files from the old server's `backups/`, or from the offsite copy, into the new server's backups:
   `sudo install -o agent-board -g agent-board -m 0600 board-YYYYMMDDTHHMMSSZ.* /var/lib/agent-board/backups/`
3. Restore it by name. The installer's own first backup is newer, so `restore` without a name would pick that empty one:
   `sudo systemctl stop agent-board && sudo agent-board restore board-YYYYMMDDTHHMMSSZ.db && sudo systemctl start agent-board`
   The new server has no tokens yet, so the backup's come back. Any token revoked after that backup works again: check `sudo agent-board token list` and revoke what should not be there.
4. `sudo agent-board backup && sudo agent-board drill`.
5. Copy `/etc/cloudflared/agent-board.json` to the same path, then run `sudo bash scripts/tunnel.sh setup --hostname board.example.com --port PORT`. It logs in to Cloudflare once and reuses the tunnel. Without the credentials file, delete the old tunnel first (`cloudflared tunnel delete agent-board`).
6. `sudo agent-board public-check https://board.example.com`. Hosted assistants that signed in before the backup stay signed in; any that first connected after it sign in again.

Rehearsed as a test (`test_moving_to_a_new_server_brings_the_board_and_its_tokens`): two desk installs, the move above, and the old owner token signing in to the new board as an approver.

## Remove a desk install

Take a final backup (`sudo agent-board backup`) and copy its three files somewhere else first.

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
