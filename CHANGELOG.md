# Changelog

## v0.1.0 — 2026-12-05
- Initial public release of `agent-board`.
- Zero-dependency SQLite WAL board engine with atomic claiming, lease heartbeats, automatic stale-lease recovery, structured handoffs, and gate-tier approvals.
- Scoped per-lane and admin bearer tokens (`abt_*`) stored as SHA-256 hashes (`0600`).
- Streamable HTTP MCP (`/mcp`) + OAuth 2.1 with PKCE for hosted/web/mobile agents.
- Lightweight single-file Web UI with 5-column Kanban board, live Worker Fleet Monitor (uptime, status, last action, RAM, remote Pause/Resume & role editing), Add Worker token/command generator, 1-click Sample Board seeder, and DNS/Tunnel setup helper.
- Generic pull-worker (`scripts/agent-worker.sh`) with pluggable harness adapters (`agy`, `claude`, `codex`, `gemini`, `custom`), `install.sh`, `worker-install.sh`, and `uninstall.sh`.
- Zero-dependency `unittest` suite and GitHub Actions CI.
