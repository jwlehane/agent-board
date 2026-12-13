# Changelog

All notable changes to `agent-board` are documented in this file.

## v0.3.3 — 2026-12-12

### Added
- **Admin-Only In-Place Token Permission Editing & Live OAuth Resolution:**
  - Added `update_token()` and `get_token_by_prefix()` in `board/tokens.py` (with wildcard `roles: ["*"]` defaulting `identity["role"]` to `"general"` instead of literal `"*"`).
  - Added admin-only `PATCH /api/tokens/<prefix>` endpoint in `board/server.py`, `agent-board token update <prefix>` in `board/cli.py`, and an **Edit** modal in the Web UI's **Issued Scoped Tokens** table (`board/web/index.html`).
  - Updated OAuth 2.1 `abo_*` access token validation (`board/mcp.py`) to resolve live roles and admin flags from `tokens.json` by `parent_prefix`, so permission updates take effect immediately on active cloud/mobile MCP connectors without reconnecting.

## v0.3.2 — 2026-12-12

### Added
- **Token Last-Used Tracking & UI Recency Sorting:**
  - Added thread-safe `last_used_at` / `last_used_age_sec` tracking in `board/tokens.py` (immediate in-memory recency with 30s debounced persistence to `tokens.json`).
  - Rolled up OAuth 2.1 `abo_*` access token activity to the originating `abt_*` token prefix in `board/mcp.py`.
  - Added a **Last Used** column to the Web UI's **Issued Scoped Tokens** table (`board/web/index.html`) and sorted tokens by most recently used first (`Never` at the bottom).
- **Documentation & Onboarding:**
  - Added [docs/tokens-and-onboarding.md](docs/tokens-and-onboarding.md) covering token taxonomy, cross-device login methods, per-surface agent recipes, and UI/CLI onboarding roadmap.
  - Rewrote [README.md](README.md) in plain, approachable language with generous whitespace for readability.

## v0.3.1 — 2026-12-12

### Added
- **Persistent OAuth 2.1 + Refresh Token Rotation (`v4` migration):**
  - Persisted Dynamic Client Registrations (`oauth_clients`) and SHA-256 hashed access (`abo_*`, 24h) + refresh (`abr_*`, 90d rolling) tokens (`oauth_tokens`) in SQLite WAL so cloud MCP clients (Claude Web/Mobile/Duet) stay connected across server restarts and 24-hour token windows.
  - Added `grant_type=refresh_token` with single-use refresh rotation in `board/mcp.py` and advertised `refresh_token` in `/.well-known/oauth-authorization-server`.
  - Linked OAuth sessions to the originating `abt_*` token prefix so revoking a scoped token immediately invalidates all derived OAuth access and refresh tokens.

## v0.3.0 — 2026-12-12

### Added
- **Configurable `done` → `archived` Auto-Archive (`AGENT_BOARD_ARCHIVE_DAYS`, default `7`):** Added `tasks.archived_at` (migration `v3`), `AGENT_BOARD_ARCHIVE_DAYS` / `--archive-days` (`0` disables), and automatic background archival of `done` cards older than N days while preserving full history.
- **Archive & Unarchive Lifecycle Across All Surfaces:**
  - **Store & Migrations:** Added `BoardStore.archive_task()`, `BoardStore.unarchive_task()`, `BoardStore.archive_done_tasks()`, `include_archived` filtering on `list_tasks()`, and `archived` counts in `standup_summary()`.
  - **REST API:** Added `POST /api/tasks/<id>/archive`, `POST /api/tasks/<id>/unarchive`, admin-only `POST /api/maintenance/archive` (dry-run by default), `GET /api/tasks?include_archived=1`, and `archive_days` in `GET /api/me`.
  - **MCP Tools:** Added `board_archive`, `board_unarchive`, and `include_archived` / `status="archived"` support in `board_list`.
  - **CLI:** Added `agent-board list --include-archived`, `agent-board archive [<id> | --older-than N --apply]`, and `agent-board unarchive <id> [--to done|ready]`.
  - **Web UI:** Added **Show Archived** board toggle (6-column layout + mobile switcher + `Show 25 more` pagination), auto-archive policy badge, **Archive** / **Restore to Done** / **Reopen to Ready** buttons in card detail, and `Archived` count pill in Standup.

## v0.2.1 — 2026-12-12

### Fixed
- **Prevent `flock` deadlock across worker child processes (`scripts/agent-worker.sh`):** Close lock file descriptor `200>&-` when spawning the background lease-heartbeat loop and harness adapter so long-lived background subprocesses (e.g., MCP servers) cannot hold the worker lock after `agent-worker` exits.
- **Opt-in `--effort` and model support (`adapters/agy.sh`):** Omit `--effort` unless `AGY_EFFORT` is configured (`auto` or explicit level) and support optional `AGY_MODEL`, avoiding `invalid model selection` errors when the active `agy` default model does not accept `--effort`.
- **Hermetic CLI tests (`tests/test_migrations_and_updater.py`):** Isolate `AGENT_BOARD_CONFIG` and `XDG_CONFIG_HOME` in `test_cli_migrate_and_token_onboarding_output` so the test suite passes cleanly on hosts with an active `~/.config/agent-board/worker.json`.

## v0.2.0 — 2026-12-07

### Added
- **Local stdio MCP Bridge (`agent-board-mcp` / `board/mcp_stdio.py`):** Zero-exposure JSON-RPC 2.0 stdio transport for desktop IDEs/GUIs (Claude Desktop, Cursor, Windsurf, Cline, Copilot IDE, Antigravity IDE) talking to local SQLite or private/Tailscale `/mcp`.
- **Expanded Agent Catalog & Adapters:** Added `adapters/aider.sh`, `adapters/opencode.sh`, and `adapters/muse.sh`; added `workers.agent_type` (`cli | gui | cloud`) and Web UI type filter chips; removed deprecated `adapters/gemini.sh`.
- **Standup Digest:** Added `BoardStore.standup_summary()`, role-scoped `GET /api/standup?hours=...`, `agent-board standup`, and the Web UI **Standup** digest modal.
- **Stale-Card Sweep:** Added `BoardStore.sweep_stale_tasks()`, admin-guarded `POST /api/maintenance/sweep`, and `agent-board sweep [--stale-days N] [--apply]`.
- **Outbound HMAC Webhooks (`board/webhooks.py`):** Added non-blocking `AGENT_BOARD_WEBHOOK_URL` dispatch with optional `AGENT_BOARD_WEBHOOK_SECRET` (`X-Agent-Board-Signature: sha256=<hex>`) across `task.review`, `task.done`, `task.blocked`, and `task.approved` events.
- **Versioned SQLite Migrations (`board/migrations.py`):** Added `schema_migrations` tracking, `agent-board migrate [--dry-run]`, and automatic consistent pre-migration SQLite backups (`board.db.bak-v<ver>-<ts>`).
- **24h Update Checker & Upgrader (`board/updater.py`, `update.sh`):** Added passive XDG-cached GitHub Release checking (opt-out via `AGENT_BOARD_NO_UPDATE_CHECK=1`), Web UI update notification pill, and `agent-board update` automation.
- **Diagnostics (`agent-board doctor`):** Added redacted environment, database, permissions (`0600`), CLI detection, `/health`, and update diagnostics.
- **Responsive Mobile Kanban & Done Pagination:** Added mobile column switcher (`< 960px`), active-status priority sorting (`running`, `review`, `blocked`, `ready`, `done`), `Show 25 more` pagination in `Done`, and vertical compression fix for multi-column desktop scrolling.
- **Browser Auth UX:** Added password-manager-friendly `<form>` (`autocomplete="current-password"`), **Remember on this browser** toggle (`localStorage` vs `sessionStorage`), and **Sign out** button.

### Fixed & Hardened
- Enforced strict `http://` / `https://` scheme + non-empty host validation in `AGENT_BOARD_WEBHOOK_URL` and `agent-board-mcp` HTTP forwarding (rejecting `file://` and other non-HTTP schemes).
- Emitted `task.blocked` and `task.approved` outbound webhooks from `BoardStore.block_task()` and `BoardStore.approve_task()`.
- Added strict integer and boolean query/body validation (`400 Bad Request` instead of `500`) across `/api/standup`, `/api/tasks`, `/api/maintenance/sweep`, and task/worker mutation endpoints.
- Hardened `/health` `local_admin` check to match `_require_auth` reverse-proxy header checks (`X-Forwarded-For` and `CF-Connecting-IP`), and tightened OAuth 2.1 `redirect_uri` hostname validation against prefix spoofing.
- Scoped `run_id` updates by `task_id` in `BoardStore`, made `run_migrations` thread-safe with SQLite `.backup()`, and scrubbed all personal/host strings across code, scripts, and docs.

## v0.1.0 — 2026-12-05

- Initial public release of `agent-board`.
- Zero-dependency SQLite WAL board engine with atomic claiming, lease heartbeats, automatic stale-lease recovery, structured handoffs, and gate-tier approvals.
- Scoped per-lane and admin bearer tokens (`abt_*`) stored as SHA-256 hashes (`0600`).
- Streamable HTTP MCP (`/mcp`) + OAuth 2.1 with PKCE for hosted/web/mobile agents.
- Lightweight single-file Web UI with 5-column Kanban board, live Worker Fleet Monitor (uptime, status, last action, RAM, remote Pause/Resume & role editing), Add Worker token/command generator, 1-click Sample Board seeder, and DNS/Tunnel setup helper.
- Generic pull-worker (`scripts/agent-worker.sh`) with pluggable harness adapters (`agy`, `claude`, `codex`, `custom`), `install.sh`, `worker-install.sh`, and `uninstall.sh`.
- Zero-dependency `unittest` suite and GitHub Actions CI.
