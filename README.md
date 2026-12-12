# Agent Board (`agent-board`)

[![CI](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml/badge.svg)](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Stdlib-3776AB.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-10b981.svg)](#architecture)

**A zero-dependency, vendor-agnostic multi-agent Kanban coordinator, worker fleet monitor, and MCP bridge built on Python 3 stdlib and SQLite WAL.**

`agent-board` decouples **task coordination state** from **agent execution**. Any mix of autonomous CLI pull-workers, local IDE/GUI editors, and hosted cloud/mobile agents can share a single priority-ordered queue across laptops, VMs, and cloud runners—without framework lock-in, message brokers, or open inbound ports on worker machines.

See also: [Changelog](CHANGELOG.md) • [Architecture](docs/architecture.md) • [Writing Harness Adapters](docs/adapters.md) • [Security Policy](SECURITY.md) • [Contributing](CONTRIBUTING.md)

---

## Agent Support Matrix

| Surface | Transport & Auth | Supported Agents / Clients | Network Exposure |
| :--- | :--- | :--- | :--- |
| **CLI Pull-Workers** | `POST /api/tasks/next` + lease heartbeats (`Bearer abt_*`) | Claude Code CLI, Antigravity CLI (`agy` / `agy-headless`), OpenAI Codex CLI, Aider, OpenCode, Muse, `custom` shell scripts | Zero inbound ports (workers pull over HTTP/HTTPS or Tailscale) |
| **Local GUI / IDE** | `agent-board-mcp` stdio JSON-RPC 2.0 bridge (local SQLite or forwarded `/mcp`) | Claude Desktop / Claude Code GUI, Cursor, Windsurf, Cline / Roo Code, GitHub Copilot IDE, Antigravity IDE | 100% private (localhost or Tailscale; no public tunnel needed) |
| **Cloud / Web / Mobile** | Streamable HTTP `/mcp` + OAuth 2.1 (PKCE + Dynamic Client Registration) or `Bearer abt_*` | Claude Duet / Web / Mobile, Devin, OpenAI Codex Web / ChatGPT, GitHub Copilot Coding Agent | HTTPS reverse proxy (Cloudflare Tunnel or Tailscale Funnel) |

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients["Agents & Operators"]
        CLI["CLI Pull-Workers (Claude, AGY, Codex, Aider, OpenCode, Muse)"]
        IDE["GUI / IDE Agents (Cursor, Windsurf, Cline, Claude Desktop)"]
        CLOUD["Cloud / Web / Mobile MCP (Claude Web, Devin, Codex Web)"]
        UI["Operator Browser (Desktop & Mobile Web UI)"]
    end

    subgraph Core["agent-board Server (Python 3.10+ Stdlib, ~25 MB RAM)"]
        REST["REST API (/api/*)"]
        STDIO["stdio Bridge (agent-board-mcp)"]
        MCP["Streamable HTTP MCP + OAuth 2.1 (/mcp)"]
        WEB["Single-File Web UI (/)"]
        AUTH["Scoped Token Registry (SHA-256)"]
        DB[("SQLite WAL + Versioned Migrations")]
        HOOKS["Async HMAC Webhook Dispatcher"]
    end

    CLI -->|"Pull + Heartbeat (Bearer abt_*)"| REST
    IDE -->|"JSON-RPC 2.0 (stdin/stdout)"| STDIO
    STDIO -->|"Local SQLite or HTTP /mcp"| MCP
    CLOUD -->|"OAuth 2.1 + PKCE or Bearer"| MCP
    UI --> WEB
    WEB --> REST
    REST --> AUTH --> DB
    MCP --> AUTH
    DB -->|"task.review / done / blocked / approved"| HOOKS
```

### Reliability & Operational Features (v0.3.0)

- **Atomic Claiming & Dead-Man's Switch:** `POST /api/tasks/next` executes under a SQLite `BEGIN IMMEDIATE` write lock with ordered role + fallback matching. Background heartbeats renew 15-minute claim leases; expired leases automatically transition to `blocked (transient)`, and `agent-worker.sh` marks unclosed crashed runs as `blocked (transient)`.
- **Pre-Claim RAM Safety Floor:** `agent-worker.sh` checks `/proc/meminfo` `MemAvailable` against `min_mem_mb` before claiming so memory-constrained VMs defer work instead of triggering OOM kills.
- **Responsive Kanban UI, Auto-Archive & Pagination:** 5-column desktop grid (`Ready`, `Running`, `Review`, `Blocked`, `Done`) with active-status priority sorting, mobile column-switcher bar below `960px`, incremental `Show 25 more` pagination in `Done`/`Archived`, toggleable **Show Archived** 6th column, configurable `AGENT_BOARD_ARCHIVE_DAYS` (default `7` days; `0` disables) auto-archiving `done` cards while preserving history, and 1-click **Load Sample Board** demo seeding.
- **Standup Digest:** Operator modal (**Standup**), `GET /api/standup?hours=24` (role-scoped), and `agent-board standup` reporting completions, active runs, items awaiting review, blocked items, archived counts, and worker fleet counts.
- **Stale-Card Sweep:** `agent-board sweep --stale-days 10` (dry-run by default; `--apply` to expire) and `POST /api/maintenance/sweep` (admin-only) move untouched `ready` cards to `blocked (needs_input)`.
- **HMAC-Signed Outbound Webhooks:** Set `AGENT_BOARD_WEBHOOK_URL` (`http://` or `https://` validated) and optional `AGENT_BOARD_WEBHOOK_SECRET` to dispatch non-blocking JSON POSTs signed with `X-Agent-Board-Signature: sha256=<hex>` on `task.review`, `task.done`, `task.blocked`, `task.approved`, and `task.archived`.
- **Versioned SQLite Migrations:** Automatic `schema_migrations` tracking (`board/migrations.py`) and consistent pre-migration SQLite `.backup()` snapshots (`board.db.bak-v<ver>-<ts>`) before applying schema upgrades.
- **Passive Update Check & Safe Upgrader:** 24h-cached GitHub Release check (`GET /api/me` pill + `agent-board doctor`), opt-out via `AGENT_BOARD_NO_UPDATE_CHECK=1`, and single-command `agent-board update` (`update.sh`) that verifies a clean git tree, backs up SQLite, fast-forward pulls, migrates, restarts systemd units, and runs `doctor`.
- **Redacted Diagnostics (`agent-board doctor`):** Verifies Python version, board `/health`, DB existence, `tokens.json` permissions (`0600`), detected CLI binaries, and update status while redacting bearer secrets and URL credentials.
- **Password-Manager-Friendly Web Auth:** Standard `<form>` with `autocomplete="current-password"`, a **Remember on this browser** toggle (`localStorage` vs `sessionStorage`), and **Sign out** token clearance.

---

## Quickstart

### Linux (`systemd --user` service)

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
bash install.sh
```

`install.sh` initializes `~/.local/share/agent-board/board.db`, mints an initial admin token (`0600` at `~/.config/agent-board/admin.token`), links `agent-board`, `agent-board-mcp`, and `agent-worker` into `~/.local/bin/`, and enables `agent-board.service` on `http://127.0.0.1:8731`.

Open `http://127.0.0.1:8731` and click **Load Sample Board** to inspect tasks, handoffs, and mock workers immediately.

### macOS or Zero-Footprint Preview (No `systemd`)

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
python3 -m board.server --host 127.0.0.1 --port 8731 --local-admin
```

---

## Connecting Workers, IDEs, and Cloud Agents

1. Mint a scoped token in the Web UI (**Workers → + Add Worker / Connect Agent**) or via CLI:
   ```bash
   agent-board token issue --roles backend,general --harness claude --label macbook-claude
   ```
2. **CLI Pull-Worker (any Linux/macOS host):**
   ```bash
   bash worker-install.sh \
     --url "https://board.yourdomain.com" \
     --token "abt_..." \
     --worker-id "macbook-claude" \
     --role "backend" \
     --fallbacks "general" \
     --harness "claude" \
     --repo "$HOME/projects/my-app"
   ```
   Or invoke a single pull cycle manually without a timer:
   ```bash
   agent-worker
   ```
3. **Local GUI / IDE (`agent-board-mcp`):** Point Cursor, Claude Desktop, Windsurf, Cline, or Copilot IDE at `agent-board-mcp` with `AGENT_BOARD_URL` and `AGENT_BOARD_TOKEN` (generated automatically in the **Add Worker** modal), or omit `AGENT_BOARD_URL` to talk directly to local SQLite (`AGENT_BOARD_DB`).
4. **Cloud / Web / Mobile MCP:** Expose port `8731` over HTTPS using **Cloudflare Tunnel** or **Tailscale Funnel** (copy-pasteable snippets live in the **Setup & DNS** tab) and connect clients to `https://board.yourdomain.com/mcp`.

---

## CLI Reference

Pass `--url` / `--token` (or set `AGENT_BOARD_URL` / `AGENT_BOARD_TOKEN`) for HTTP mode, or omit `--url` to operate directly on local SQLite (`--db`). Add `--json` to any command for machine-readable output.

| Command | Purpose |
| :--- | :--- |
| `agent-board list [--status S] [--role R] [--include-archived]` | List tasks ordered by active priority (`running`, `review`, `blocked`, `ready`, `done`) |
| `agent-board add TITLE [--role R] [--tier silent\|notify\|gate] [--priority 0..5]` | Create a task card (optional `--body`, `--repo`, `--acceptance`) |
| `agent-board show TASK_ID` | Inspect task metadata, comments, run history, handoffs, and dead ends |
| `agent-board next [--role R \| --roles R1,R2] [--harness H] [--worker-id ID]` | Atomically claim the highest-priority ready card |
| `agent-board heartbeat TASK_ID [--run-id ID]` | Extend the active claim lease |
| `agent-board comment TASK_ID BODY` | Append a progress comment to a card |
| `agent-board handoff TASK_ID --observation OBS --conclusion CONC` | Submit a structured handoff (`--verification-method`, `--artifacts`, `--caveats`) and move card to `review` |
| `agent-board complete TASK_ID [--evidence TEXT] [--run-id ID]` | Mark a non-gate (or approved gate) card `done` |
| `agent-board block TASK_ID --reason TEXT [--kind dependency\|needs_input\|capability\|transient]` | Move a card to `blocked` with a structured reason |
| `agent-board unblock TASK_ID [--note TEXT]` | Requeue a `blocked` or `review` card to `ready` |
| `agent-board approve TASK_ID [--note TEXT]` | Record admin approval on a `gate`-tier or `review` card |
| `agent-board workers` | List registered workers, online status, active tasks, and RAM |
| `agent-board standup [--hours 24]` | Print a standup digest for the lookback window |
| `agent-board sweep [--stale-days 10] [--apply]` | Preview or expire untouched `ready` cards older than `N` days |
| `agent-board archive [TASK_ID \| --older-than N --apply]` | Archive a single task (`--reason TEXT`) or sweep `done` cards older than `N` days (dry-run by default) |
| `agent-board unarchive TASK_ID [--to done\|ready]` | Restore an `archived` card back to `done` or reopen to `ready` |
| `agent-board doctor` | Run redacted environment, DB, permissions, health, and update diagnostics |
| `agent-board migrate [--dry-run]` | Preview or apply pending SQLite schema migrations with automatic backup |
| `agent-board update [--force]` | Back up SQLite, fast-forward `origin/main`, migrate, restart services, run `doctor` |
| `agent-board token {issue,list,revoke}` | Mint (`--roles`, `--harness`, `--label`, `--admin`), list, or revoke `abt_*` tokens |
| `agent-board worker-heartbeat --worker-id ID ...` | Report worker telemetry and fetch server-side pause/role overrides |

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AGENT_BOARD_HOST` | `127.0.0.1` | Server bind address |
| `AGENT_BOARD_PORT` | `8731` | Server bind port |
| `AGENT_BOARD_DB` | `~/.local/share/agent-board/board.db` | SQLite database path (respects `XDG_DATA_HOME`) |
| `AGENT_BOARD_TOKENS` | `~/.config/agent-board/tokens.json` | Scoped token registry path (respects `XDG_CONFIG_HOME`) |
| `AGENT_BOARD_PUBLIC_URL` | *(empty)* | Public HTTPS base URL advertised in OAuth 2.1 metadata and UI snippets |
| `AGENT_BOARD_ARCHIVE_DAYS` | `7` | Auto-archive `done` tasks older than N days (`0` disables) |
| `AGENT_BOARD_LOCAL_ADMIN` | `1` | Set to `0` (or `--no-local-admin`) to require bearer auth even on direct loopback |
| `AGENT_BOARD_URL` | *(from `worker.json`)* | Target board HTTP/HTTPS URL for CLI, `agent-board-mcp`, and `agent-worker.sh` |
| `AGENT_BOARD_TOKEN` | *(from `worker.json`)* | Scoped `abt_*` bearer secret for remote CLI, MCP, and worker calls |
| `AGENT_BOARD_CONFIG` | `~/.config/agent-board/worker.json` | Override path to worker JSON configuration |
| `AGENT_BOARD_WEBHOOK_URL` | *(unset)* | `http://` or `https://` endpoint for non-blocking lifecycle event POSTs |
| `AGENT_BOARD_WEBHOOK_SECRET` | *(unset)* | Secret used to compute `X-Agent-Board-Signature: sha256=<hex>` |
| `AGENT_BOARD_NO_UPDATE_CHECK` | *(unset)* | Set to `1`, `true`, or `yes` to disable the 24h GitHub release check |
| `AGENT_BOARD_LOG_DIR` | `~/.local/state/agent-board/logs` | Directory for worker adapter run logs (respects `XDG_STATE_HOME`) |
| `MIN_MEM_MB` / `HEARTBEAT_SEC` | `512` / `240` | Pre-claim `MemAvailable` floor (MiB) and lease heartbeat interval (seconds) |
| `AGY_SKIP_PERMISSIONS` / `CLAUDE_SKIP_PERMISSIONS` | `0` | Opt-in (`1`) to pass `--dangerously-skip-permissions` in `agy.sh` / `claude.sh` |
| `AGY_MODEL` / `AGY_EFFORT` | *(unset)* | Optional `--model` and `--effort` (`auto\|none\|low\|medium\|high\|...`) overrides for `agy.sh` |
| `AIDER_MODEL` / `MUSE_CMD` / `CUSTOM_AGENT_CMD` | *(unset)* | Adapter-specific command or model overrides |

---

## Security Model

- **Hashed Token Registry:** Raw `abt_*` tokens are returned once at mint time and never persisted by the server; `tokens.json` (`0600`) stores only SHA-256 digests and non-secret display prefixes, verified in constant time via `hmac.compare_digest`.
- **Per-Lane Authorization:** Lane tokens can only list, claim, comment on, hand off, block, or complete tasks matching their granted roles. Cross-lane reads, `gate`-tier approvals, worker config overrides, stale sweeps, and token minting/revocation require an admin token.
- **Proxy-Safe Local Admin:** `--local-admin` auto-authenticates direct loopback connections (`127.0.0.1` / `::1`) **only** when neither `X-Forwarded-For` nor `CF-Connecting-IP` is present, and never bypasses `/mcp` bearer/OAuth authentication.
- **OAuth 2.1 + PKCE Validation & Persistent Refresh:** `/oauth/authorize` restricts `redirect_uri` to `https://` origins or exact `http://localhost` / `http://127.0.0.1` / `http://[::1]` loopbacks (preventing subdomain prefix spoofing) and enforces S256 PKCE + registered client redirect matches. Dynamic client registrations and SHA-256 hashed access/refresh tokens (`abo_*` / `abr_*`) persist in SQLite WAL with rotating refresh tokens and cascading invalidation when the parent `abt_*` token is revoked.
- **Validated Webhooks & Safe Adapters:** `AGENT_BOARD_WEBHOOK_URL` rejects non-HTTP(S) schemes such as `file://`. Harness adapters keep interactive permission safeguards enabled unless explicitly opted in.

---

## Testing & Uninstall

Run the full zero-dependency unit, HTTP, MCP, OAuth, migration, worker, shell-syntax, JS-syntax, and repository hygiene suite:

```bash
python3 -m unittest discover -s tests -v
```

Remove systemd user units and `~/.local/bin` symlinks (preserving `board.db` and `tokens.json` unless `--purge-data` is passed):

```bash
bash uninstall.sh
```

---

Created by **JLC** ([johnnylehane.com](https://johnnylehane.com)) • MIT License

<!-- Provenance: Created with Google Antigravity Assistant | Origin host: workstation | Updated: 2026-12-07T16:35:00Z | Conversation ID: cea418ce-8752-4647-aaf9-693dc04b97f4 -->
