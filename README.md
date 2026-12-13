# Agent Board (`agent-board`)

[![CI](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml/badge.svg)](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Stdlib-3776AB.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-10b981.svg)](#what-is-agent-board)

**One shared to-do board for all your AI coding assistants—built with plain Python 3 and SQLite.**

[Changelog](CHANGELOG.md) • [Architecture](docs/architecture.md) • [Writing Harness Adapters](docs/adapters.md) • [Tokens & Onboarding](docs/tokens-and-onboarding.md) • [Security Policy](SECURITY.md) • [Contributing](CONTRIBUTING.md)

---

## What Is Agent Board?

When you use more than one AI tool—like Claude Code on your laptop, Cursor on your desktop, and Claude on your phone—they usually cannot see what the others are doing. Two agents might edit the same file at once, or a background job might crash without telling anyone.

**Agent Board** fixes this by giving all of your AI assistants one shared Kanban board.

- **Works with any AI tool:** Mix and match Claude, Antigravity, Codex, Cursor, Aider, OpenCode, Hermes, or custom shell scripts on the same project.

- **Zero extra packages:** Everything runs on the standard Python 3 library, SQLite, vanilla HTML/CSS/JS, and bash. There is no Node build step, Docker container, or external database to maintain.

- **Private by default:** Run it on `localhost` or your private Tailscale network with zero open router ports. Add HTTPS only if you want cloud or mobile apps to reach it.

---

## How It Works (In 4 Simple Steps)

1. **You add a task card:** Pick a title, a role lane (like `backend`, `frontend`, or `docs`), a priority (`0`–`5`), and how much supervision it needs (`silent`, `notify`, or `gate`).

2. **An agent claims the next card safely:** A locking step ensures two workers never grab the same card at the same time.

3. **Heartbeats catch stuck jobs:** While a worker runs, it checks in every few minutes and reports free memory. If a machine crashes or freezes, its claim expires after 15 minutes and the card moves to `Blocked` so nothing gets lost silently.

4. **You review important work:** Workers can finish routine tasks on their own, or pause in `Review` with a clear summary of what changed and how it was tested before you approve it.

```mermaid
flowchart LR
    subgraph Clients["Agents & People"]
        CLI["Terminal Workers (Claude, AGY, Codex, Aider, OpenCode)"]
        IDE["Desktop Editors (Cursor, Windsurf, Cline, Claude Desktop)"]
        CLOUD["Web & Mobile Apps (Claude Web, ChatGPT, Devin)"]
        UI["Your Browser (Desktop & Phone Web UI)"]
    end

    subgraph Core["Agent Board Server (~25 MB RAM)"]
        REST["REST API (/api/*)"]
        STDIO["Local Bridge (agent-board-mcp)"]
        MCP["Cloud MCP + OAuth 2.1 (/mcp)"]
        WEB["Web Dashboard (/)"]
        AUTH["Scoped Token Check"]
        DB[("SQLite Database")]
        HOOKS["Webhook Alerts"]
    end

    CLI -->|"Pull Tasks + Heartbeat"| REST
    IDE -->|"Local stdio"| STDIO
    STDIO -->|"Local DB or HTTPS"| MCP
    CLOUD -->|"OAuth 2.1 or Token"| MCP
    UI --> WEB
    WEB --> REST
    REST --> AUTH --> DB
    MCP --> AUTH
    DB -->|"Review / Done / Blocked"| HOOKS
```

---

## 3 Ways Agents Connect

You do not have to run every agent the same way. Pick the method that fits each machine or app.

| Connection Type | How It Works | Great For | Network Setup |
| :--- | :--- | :--- | :--- |
| **CLI Pull-Workers** | A small timer pulls the next matching card and runs your agent CLI. | Claude Code CLI, Antigravity CLI (`agy`), Codex CLI, Aider, OpenCode, Muse, custom scripts | **No open ports** (worker reaches out over HTTP or Tailscale) |
| **Local Editors & IDEs** | Your editor launches `agent-board-mcp` locally over standard input/output. | Claude Desktop, Cursor, Windsurf, Cline / Roo Code, VS Code Copilot, Antigravity IDE | **100% private** on localhost or Tailscale |
| **Cloud & Mobile Apps** | Hosted assistants connect over HTTPS `/mcp` with OAuth 2.1 or a bearer token. | Claude Web / Mobile / Duet, ChatGPT / Codex Web, Devin, Copilot Cloud | **HTTPS tunnel** (Cloudflare Tunnel or Tailscale Funnel) |

---

## 5-Minute Quick Start

### Option A: Linux (with Background Service)

Clone the repo and run the installer. It sets up the database, creates your first admin token, adds the CLI commands to `~/.local/bin/`, and starts the background service on port `8731`.

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
bash install.sh
```

Open `http://127.0.0.1:8731` in your browser and click **Load Sample Board** to explore demo tasks and mock workers right away.

### Option B: macOS or Quick Local Test (No Background Service)

Start the board directly in a terminal window. Press `Ctrl+C` when you are done.

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
python3 -m board.server --host 127.0.0.1 --port 8731 --local-admin
```

---

## Connecting Your First Worker or App

Follow these steps to add a machine, editor, or mobile app. For detailed instructions—including QR codes, Taildrop, password-manager sync, Hermes, and OAuth setup—read the [Tokens & Onboarding Guide](docs/tokens-and-onboarding.md).

1. **Create a scoped token:**

   Open the Web UI and go to **Workers → + Add Worker / Connect Agent**, or run this in your terminal:

   ```bash
   agent-board token issue --roles backend,general --harness claude --label macbook-claude
   ```

2. **Install a background pull-worker (optional, Linux/macOS):**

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

   To run just one pull cycle by hand without setting up a timer, run `agent-worker`.

3. **Connect a desktop IDE or cloud app:**

   Copy the ready-made JSON config or `/mcp` URL shown inside **Workers → + Add Worker / Connect Agent** in the Web UI. To add a brand-new CLI harness, see [Writing Harness Adapters](docs/adapters.md).

---

## Everyday Features

### Safe Task Claiming & Crash Recovery

- **Role + fallback matching:** Workers check their main role lane first, then fall back to secondary lanes if nothing is waiting.

- **Low-memory protection:** Before starting a job, `agent-worker.sh` checks available RAM (`/proc/meminfo` `MemAvailable`) against `min_mem_mb` so smaller VMs do not run out of memory.

- **Automatic dead-man's switch:** If a worker script exits unexpectedly or its 15-minute lease runs out, the task automatically moves to `Blocked (transient)` instead of staying stuck in `Running`.

### Built for Desktop & Phone

- **Responsive layout:** Desktop screens show 5 columns (`Ready`, `Running`, `Review`, `Blocked`, `Done`). Screens under `960px` automatically switch to a clean single-column phone switcher.

- **Smooth long-term lists:** `Done` and `Archived` columns load cleanly with a **Show 25 more** button so months of finished work never slow down the page.

- **Easy sign-in:** The browser login bar works with Chrome, Safari, Bitwarden, and 1Password password managers, includes a **Remember on this browser** toggle, and shows a **Sign out** button when signed in.

### Standup Reports & Automatic Cleanup

- **Daily standup modal:** Click **Standup** in the header (or run `agent-board standup`) to see what finished, what is running, what needs review, and what is blocked over the last 24 hours.

- **Auto-archiving (`v0.3.0`):** Finished cards older than `7` days automatically move from `Done` to `Archived` so your board stays tidy without losing history (set `AGENT_BOARD_ARCHIVE_DAYS=0` to disable, or toggle **Show Archived** to inspect or restore cards).

- **Stale-card sweep:** Run `agent-board sweep --stale-days 10 --apply` to move forgotten `Ready` cards older than 10 days to `Blocked (needs_input)`.

### Simple Upgrades & Health Checks

- **Safe SQLite backups:** Every schema update (`board/migrations.py`) automatically saves a hot SQLite `.backup()` copy (`board.db.bak-v<ver>-<ts>`) before changing tables.

- **One-command updater:** Run `agent-board update` (`update.sh`) to verify a clean git folder, back up the database, pull updates, run migrations, restart services, and verify health.

- **Redacted diagnostics:** Run `agent-board doctor` to check Python, disk permissions (`0600`), local CLI tools, server health, and newer releases—without leaking secrets.

- **Webhook alerts:** Set `AGENT_BOARD_WEBHOOK_URL` and optional `AGENT_BOARD_WEBHOOK_SECRET` to get signed HTTP notifications (`X-Agent-Board-Signature: sha256=<hex>`) whenever tasks move to `review`, `done`, `blocked`, `approved`, or `archived`.

---

## Security in Plain English

- **Tokens are never stored in plain text:** When you mint an `abt_*` token, you see the raw key once. The server saves only a one-way SHA-256 hash and a short display prefix (`abt_xxxxxxxx`) in `tokens.json` (`0600`), plus the last-used timestamp so you can spot active vs. forgotten tokens in the Web UI.

- **Least-privilege lanes:** A worker token only sees and edits tasks in its assigned lanes. Only an `admin` token can view all lanes, approve `gate`-tier cards, pause workers, run sweeps, or manage tokens.

- **Proxy-safe local admin:** Starting the server with `--local-admin` only auto-signs in direct connections from `127.0.0.1` / `::1` when no proxy headers (`X-Forwarded-For` or `CF-Connecting-IP`) are present. Public requests and `/mcp` always require a token.

- **Persistent OAuth 2.1 with instant revoke (`v0.3.1`):** Hosted MCP clients use OAuth 2.1 + PKCE with strict `redirect_uri` checks (`https://` or exact loopback). Access tokens (`abo_*`, 24h) and single-use rotating refresh tokens (`abr_*`, 90d) are hashed in SQLite WAL and stop working the instant you revoke the parent `abt_*` token.

---

## CLI Cheat Sheet

Pass `--url` and `--token` (or set `AGENT_BOARD_URL` and `AGENT_BOARD_TOKEN`) to talk to a remote server, or leave them out to read/write local SQLite directly. Add `--json` to any command for script-friendly output.

| Command | What It Does |
| :--- | :--- |
| `agent-board list [--status S] [--role R] [--include-archived]` | List tasks sorted by active priority (`running`, `review`, `blocked`, `ready`, `done`) |
| `agent-board add TITLE [--role R] [--tier silent\|notify\|gate] [--priority 0..5]` | Add a new task card (supports `--body`, `--repo`, `--acceptance`) |
| `agent-board show TASK_ID` | View task details, comments, run attempts, handoffs, and dead ends |
| `agent-board next [--role R \| --roles R1,R2] [--harness H] [--worker-id ID]` | Claim the highest-priority waiting card for a worker |
| `agent-board heartbeat TASK_ID [--run-id ID]` | Extend the 15-minute claim timer while a worker is busy |
| `agent-board comment TASK_ID BODY` | Post a progress note on a card |
| `agent-board handoff TASK_ID --observation OBS --conclusion CONC` | Submit findings and move the card to `review` for human approval |
| `agent-board complete TASK_ID [--evidence TEXT] [--run-id ID]` | Mark a `silent`/`notify` card (or approved `gate` card) `done` |
| `agent-board block TASK_ID --reason TEXT [--kind dependency\|needs_input\|capability\|transient]` | Move a card to `blocked` and explain what is missing |
| `agent-board unblock TASK_ID [--note TEXT]` | Send a `blocked` or `review` card back to `ready` |
| `agent-board approve TASK_ID [--note TEXT]` | Approve a `gate` or `review` card as an admin |
| `agent-board workers` | Show all registered workers, status, current task, and free RAM |
| `agent-board standup [--hours 24]` | Print a summary of recent progress and blockers |
| `agent-board sweep [--stale-days 10] [--apply]` | Preview or expire untouched `ready` cards older than N days |
| `agent-board archive [TASK_ID \| --older-than N --apply]` | Archive a card or clean up `done` cards older than N days (dry-run by default) |
| `agent-board unarchive TASK_ID [--to done\|ready]` | Restore an `archived` card to `done` or reopen it to `ready` |
| `agent-board doctor` | Run health, file-permission, CLI, and update checks |
| `agent-board migrate [--dry-run]` | Preview or apply database upgrades with automatic backup |
| `agent-board update [--force]` | Back up SQLite, pull `origin/main`, migrate, restart services, run `doctor` |
| `agent-board token {issue,list,revoke}` | Create (`--roles`, `--harness`, `--label`, `--admin`), list, or revoke tokens |
| `agent-board worker-heartbeat --worker-id ID ...` | Send worker status and pick up any role/pause changes from the server |

---

## Common Settings (Environment Variables)

| Variable | Default | What It Controls |
| :--- | :--- | :--- |
| `AGENT_BOARD_HOST` | `127.0.0.1` | Server IP/interface to listen on |
| `AGENT_BOARD_PORT` | `8731` | Server port |
| `AGENT_BOARD_DB` | `~/.local/share/agent-board/board.db` | SQLite database file path (respects `XDG_DATA_HOME`) |
| `AGENT_BOARD_TOKENS` | `~/.config/agent-board/tokens.json` | Hashed token file path (respects `XDG_CONFIG_HOME`) |
| `AGENT_BOARD_PUBLIC_URL` | *(empty)* | Public HTTPS URL shown in OAuth metadata and setup snippets |
| `AGENT_BOARD_ARCHIVE_DAYS` | `7` | Days before `done` tasks auto-archive (`0` disables auto-archive) |
| `AGENT_BOARD_LOCAL_ADMIN` | `1` | Set to `0` (or `--no-local-admin`) to require a token even on `localhost` |
| `AGENT_BOARD_URL` | *(from `worker.json`)* | Server URL used by the CLI, MCP bridge, and worker scripts |
| `AGENT_BOARD_TOKEN` | *(from `worker.json`)* | `abt_*` token used by the CLI, MCP bridge, and worker scripts |
| `AGENT_BOARD_CONFIG` | `~/.config/agent-board/worker.json` | Custom path for `worker.json` |
| `AGENT_BOARD_WEBHOOK_URL` | *(unset)* | `http://` or `https://` URL for lifecycle notifications |
| `AGENT_BOARD_WEBHOOK_SECRET` | *(unset)* | Shared secret used to sign `X-Agent-Board-Signature` |
| `AGENT_BOARD_NO_UPDATE_CHECK` | *(unset)* | Set to `1`, `true`, or `yes` to skip the daily GitHub release check |
| `AGENT_BOARD_LOG_DIR` | `~/.local/state/agent-board/logs` | Folder for worker run logs (respects `XDG_STATE_HOME`) |
| `MIN_MEM_MB` / `HEARTBEAT_SEC` | `512` / `240` | Minimum free RAM (MiB) before claiming work, and heartbeat interval (seconds) |
| `AGY_SKIP_PERMISSIONS` / `CLAUDE_SKIP_PERMISSIONS` | `0` | Set to `1` in sandboxed workers to bypass interactive permission prompts |
| `AGY_MODEL` / `AGY_EFFORT` | *(unset)* | Optional `--model` and `--effort` flags passed by `adapters/agy.sh` |
| `AIDER_MODEL` / `MUSE_CMD` / `CUSTOM_AGENT_CMD` | *(unset)* | Adapter-specific model or command overrides |

---

## Testing & Uninstall

Run the full built-in test suite (database, API, MCP, OAuth, backups/migrations, worker scripts, JS syntax, bash syntax, and repo hygiene):

```bash
python3 -m unittest discover -s tests -v
```

Remove the systemd user service and `~/.local/bin` commands (keeps `board.db` and `tokens.json` unless you also pass `--purge-data`):

```bash
bash uninstall.sh
```

---

Created by **JLC** ([johnnylehane.com](https://johnnylehane.com)) • MIT License

*Assisted by Google Antigravity (Gemini 4 Neon) · 2026-12-12 · Ref: GBK-db6f650a*
