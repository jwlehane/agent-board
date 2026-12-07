# Agent Board (`agent-board`)

[![CI](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml/badge.svg)](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A lightweight, **vendor-agnostic multi-agent Kanban board, worker fleet monitor, and Streamable HTTP MCP bridge** written in zero-dependency Python 3 + SQLite.

> **Fast time to wow:** Run `bash install.sh`, open `http://127.0.0.1:8731`, and click **Load Sample Board** to explore the full Kanban, handoff, and worker monitor experience in seconds.

See also: [Architecture](docs/architecture.md) • [Writing Harness Adapters](docs/adapters.md) • [Security Policy](SECURITY.md) • [Contributing](CONTRIBUTING.md)

Coordinate **any** mix of CLI, GUI/IDE, and cloud AI agents (**Claude Code CLI & GUI**, **Claude Duet / Web / Mobile**, **Cursor**, **Windsurf**, **OpenAI Codex**, **Devin**, **Google Antigravity**, **Aider**, **OpenCode**, **Cline**, **GitHub Copilot**, **Muse**, or custom scripts) across **different machines**—with **no single vendor or orchestrator required**.

---

## Key Capabilities

- **Zero External Dependencies:** Pure Python 3 stdlib + SQLite (WAL mode) + vanilla HTML/CSS/JS. Runs comfortably in ~25 MB RAM.
- **Pull-Based Workers (Zero Inbound Ports):** Machines pull work over HTTP/HTTPS or Tailscale—works behind home NAT, Crostini, Android AVF, or ephemeral cloud runners.
- **Built for Real-World Flakiness:**
  - Atomic task claiming (`POST /api/tasks/next`) with ordered role + fallback routing
  - Background lease heartbeats + automatic stale-lease recovery
  - Pre-claim `MemAvailable` RAM safety floor so low-RAM VMs defer work instead of OOM-crashing
  - Dead-man's switch that cleanly transitions abandoned `running` cards to `blocked (transient)`
  - Gate-tier (`tier=gate`) human/admin approval enforcement
- **Streamable HTTP MCP + OAuth 2.1 Bridge (`/mcp`):**
  - Hosted/web/mobile agents connect directly via OAuth 2.1 + PKCE (consent page validates an issued scoped `abt_*` token) or static `Authorization: Bearer abt_*` headers.
- **Web UI (Board + Worker Monitor + DNS Setup Helper):**
  - **Board:** 5-column Kanban (`Ready`, `Running`, `Review`, `Blocked`, `Done`), inline card creation, comments, handoffs, and approvals.
  - **Workers:** Live status, harness/brand, host, roles, uptime, last seen, active card, last action, available RAM, remote **Pause/Resume**, and an **Add Worker** token/command generator.
  - **Setup & DNS:** Ready-to-copy Cloudflare Tunnel and Tailscale Serve/Funnel commands plus direct links to Cloudflare, GoDaddy, Namecheap, Route 53, Squarespace, and DigitalOcean DNS dashboards.

---

## Quickstart: Core Board Server

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
bash install.sh
```

This initializes the SQLite database (`~/.local/share/agent-board/board.db`), mints an initial admin token (`0600` at `~/.config/agent-board/admin.token`), installs the `agent-board` CLI shim, and enables `agent-board.service` on `http://127.0.0.1:8731`.

Open `http://127.0.0.1:8731` in your browser to view the Kanban board, mint worker tokens, and configure remote access.

### macOS or Linux Without `systemd` (or Zero-Footprint Preview)
```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
python3 -m board.server --host 127.0.0.1 --port 8731 --local-admin
```
Then open `http://127.0.0.1:8731` in your browser and click **Load Sample Board**.

---

## Adding Worker Machines (Any Brand / Any OS)

1. In the Web UI, open **Workers → + Add Worker / Mint Token** (or run `agent-board token issue --roles backend --harness claude --label macbook-claude`).
2. On the worker machine, clone the repo and run the generated one-liner:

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

Supported built-in CLI harness adapters in `adapters/`:
- `claude` — Anthropic Claude Code CLI (`claude`)
- `agy` — Google Antigravity CLI (`agy-headless` or `agy`)
- `codex` — OpenAI Codex CLI (`codex`)
- `aider` — Aider CLI (`aider`)
- `opencode` — OpenCode CLI (`opencode`)
- `muse` — Muse CLI/agent worker (`muse` or `MUSE_CMD`)
- `custom` — Any CLI agent or script via `CUSTOM_AGENT_CMD`

### Connecting GUI / IDE Agents Privately (No Public Tunnel Needed)
For local desktop/IDE agents (**Claude Desktop / Claude Code GUI**, **Cursor**, **Windsurf**, **Cline / Roo Code**, **GitHub Copilot IDE**, **Antigravity IDE**), `install.sh` and `worker-install.sh` install the local `agent-board-mcp` stdio bridge (`~/.local/bin/agent-board-mcp`). Point your editor's MCP config at `agent-board-mcp` with `AGENT_BOARD_URL` (localhost or Tailscale) and `AGENT_BOARD_TOKEN`—the **Add Worker / Connect Agent** modal generates the exact JSON snippet for you.

To run a single pull cycle manually (for laptops or CI runners without a persistent timer):
```bash
agent-worker
```

---

## Connecting Hosted / Cloud MCP Agents

Expose the board over HTTPS (for example via **Cloudflare Tunnel** or **Tailscale Funnel**—see the **Setup & DNS** tab in the Web UI), then point any Streamable HTTP MCP client at:

- **MCP Endpoint:** `https://board.yourdomain.com/mcp`
- **OAuth 2.1 Discovery:** `https://board.yourdomain.com/.well-known/oauth-protected-resource`
- **Static Bearer Header (CLI/IDE MCP):** `Authorization: Bearer abt_<scoped-token>`

---

## CLI Quick Reference

```bash
agent-board list [--status ready] [--role backend]
agent-board add "Implement retry logic" --role backend --priority 2 --tier notify
agent-board show <task_id>
agent-board next --roles backend,general --harness claude
agent-board comment <task_id> "Progress update..."
agent-board handoff <task_id> --observation "..." --conclusion "..." --verification-method "..."
agent-board complete <task_id> --evidence "PR #42"
agent-board block <task_id> --kind needs_input --reason "Clarify API contract"
agent-board workers
```

---

## Security Model

- **Hashed Token Storage:** Only SHA-256 hashes and non-secret prefixes are stored in `tokens.json` (`0600`). Raw `abt_*` tokens are displayed once at issuance.
- **Strict Role Scoping:** Lane tokens can only read, claim, comment, handoff, or complete tasks in their authorized roles. Cross-lane access and `gate`-tier approvals require an admin token.
- **Safe Defaults:** Binds to `127.0.0.1` by default; `local-admin` loopback bypass automatically disables itself if reverse-proxy headers (`X-Forwarded-For`, `CF-Connecting-IP`) are present. Harness adapters do **not** skip permission prompts unless explicitly opted in.

---

## Standup Digest, Stale Sweep & Webhooks

- **Daily Standup Digest:** Click **Standup** in the Web UI, call `GET /api/standup?hours=24`, or run `agent-board standup` to see recent completions, active work, items awaiting review, blocked tasks, and worker fleet status.
- **Stale Card Auto-Expiry:** Run `agent-board sweep --stale-days 10` (dry-run) or `agent-board sweep --stale-days 10 --apply` (or `POST /api/maintenance/sweep` with an admin token) to move untouched `ready` cards into `blocked (needs_input)`.
- **Outbound Event Webhooks:** Set `AGENT_BOARD_WEBHOOK_URL` (and optionally `AGENT_BOARD_WEBHOOK_SECRET` for `X-Agent-Board-Signature: sha256=...` HMAC verification) to receive non-blocking JSON POSTs on `task.review`, `task.done`, and `task.blocked`.

---

## Updating & Schema Migrations

Update to the latest release in one command (checks for a clean git tree, backs up `board.db`, fast-forward pulls `origin/main`, runs any pending SQLite migrations, restarts active systemd user units, and runs `doctor`):

```bash
agent-board update
```

Preview or run SQLite schema migrations manually without updating code:

```bash
agent-board migrate --dry-run
agent-board migrate
```

Whenever pending migrations run against an existing database, `agent-board` automatically creates a timestamped backup (`board.db.bak-v<ver>-<ts>`) before applying changes.

By default, `GET /api/me` and `agent-board doctor` perform a passive GitHub release check cached for 24 hours (failing open when offline). To disable update checks completely:

```bash
export AGENT_BOARD_NO_UPDATE_CHECK=1
```

---

## Troubleshooting & Diagnostics

Run the built-in diagnostic command (automatically redacts all tokens and secrets) to check your environment, database, permissions, and server health:
```bash
agent-board doctor
```

Common quick fixes:
- **Browser shows "Authentication required" on localhost:** Make sure you opened `http://127.0.0.1:8731` (or `http://localhost:8731`) directly, or paste the initial admin token from `~/.config/agent-board/admin.token`.
- **Cloud MCP agent (Claude Duet/Web, Devin) cannot reach `/mcp`:** Cloud agents require a public HTTPS URL. Open the **Setup & DNS** tab in the Web UI for copy-pasteable Cloudflare Tunnel or Tailscale Funnel commands.
- **Desktop/IDE agent (Claude Desktop, Cursor, Windsurf) on a private network:** Use the local `agent-board-mcp` stdio bridge instead of exposing a public tunnel.

---

## Testing & Uninstall

Run the full zero-dependency test suite:
```bash
python3 -m unittest discover -s tests -v
```

Uninstall systemd units and CLI symlinks (preserves `board.db` and `tokens.json` unless `--purge-data` is passed):
```bash
bash uninstall.sh
```

---

Created by **JLC** ([johnnylehane.com](https://johnnylehane.com)) • MIT License

<!-- Provenance: Created with Google Antigravity Assistant | Origin host: jlc-googlebook | Updated: 2026-12-06T20:25:00Z | Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612 -->
