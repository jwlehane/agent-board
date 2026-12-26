# Installing & Updating Agent Board

`agent-board` is built so both business owners and engineers can stay up to date safely—without losing tasks, tokens, or local settings.

## Pick the Path That Matches Your Setup

### 1. One-Line Install or Upgrade (No `git` Required)

Downloads the latest versioned release tarball from GitHub, verifies its SHA-256 checksum (when `checksums.txt` is published), swaps files atomically, migrates SQLite, and restarts active services:

```bash
curl -fsSL https://raw.githubusercontent.com/jwlehane/agent-board/main/scripts/bootstrap.sh | bash
```

Preview without making changes, or pin a specific version:

```bash
bash scripts/bootstrap.sh --dry-run
bash scripts/bootstrap.sh --version v1.3.0
```

### 2. Git Checkout (`agent-board update`)

Every update:
- Checks that your working tree is clean (unless `--force`).
- Creates a **WAL-safe SQLite backup** (`0600`) using `sqlite3.Connection.backup()`.
- Auto-discovers active `agent-board*.service` and `agent-board-worker*.timer` user units (and any custom `AGENT_BOARD_DB` / port configured inside them).
- Runs pending migrations and restarts affected units.
- Probes `/health` and **automatically rolls back** code and database if the health check fails.

```bash
agent-board update --tagged
```

Use `agent-board update` (without `--tagged`) to track `origin/main`, or add `--dry-run` to preview first.

### 3. Opt-In Automatic Updates (Weekly or Daily)

For hands-off personal servers, enable the opt-in systemd user timer. It runs `update.sh --tagged` with full WAL-safe backup, health verification, and automatic rollback:

```bash
bash scripts/autoupdate.sh enable --schedule weekly
bash scripts/autoupdate.sh status
bash scripts/autoupdate.sh disable
```

### 4. Desk Server Install (`/opt/agent-board`)

```bash
git pull --ff-only && sudo bash install.sh --profile desk
```

See [docs/runbook.md](runbook.md) for backups, restore drills, and service management.

### 5. Docker Compose (`ghcr.io/jwlehane/agent-board`)

```bash
docker compose pull && docker compose up -d
```

The container runs as a non-root user with a built-in `/health` check and persists SQLite + token hashes under `/data`.

### 6. Packaged CLI (`pipx`)

```bash
pipx install "git+https://github.com/jwlehane/agent-board.git"
pipx upgrade agent-board
```

### 7. Worker Version Drift & Opt-In Worker Auto-Update

Every worker reports its code version (`worker_version`) in heartbeats. On the **Workers** tab, any machine behind the board shows a warning pill (`v1.2.0 · update`).

To let a clean worker checkout fast-forward to tagged releases automatically between runs (throttled to every 6 hours), add this to `~/.config/agent-board/worker.json`:

```json
{
  "auto_update": true
}
```

Dirty working trees are skipped safely and `worker.json` is never modified.

## In-App "What's New" Banner

The server checks GitHub Releases once every 24 hours (cached in `~/.local/state/agent-board/update_check.json`). When a newer version ships, an **Update available** pill appears in the top bar—click it to read release highlights and copy the exact update command for your install mode.

Set `AGENT_BOARD_NO_UPDATE_CHECK=1` to disable outbound release checks.
