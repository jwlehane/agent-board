# LINT_BUDGET.md — File-Size & Modularity Guardrails

This file tracks current size baselines and soft ceilings so `agent-board` stays maintainable and easy for both humans and agents to navigate without a build step.

## Rules

- Do not grow any file listed under **Refactor Watch** without either splitting a cohesive module out or justifying why in the PR description.
- New modules should stay under **600 lines** (Python) or **350 lines** (shell).
- Zero third-party runtime dependencies; keep `board/` stdlib-only.

## Current Baseline & Ceilings (2026-12-19)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `board/web/index.html` | ~3,812 | 4,000 | Watch (`app.css` in v0.9.0; `notifications.js` in v0.10.0 P1) |
| `board/web/app.css` | ~445 | 600 | OK |
| `board/web/notifications.js` | ~333 | 600 | OK |
| `board/store.py` | ~3,084 | 3,100 | Refactor Watch (planned split by domain) |
| `board/cli.py` | ~1,816 | 1,850 | Watch |
| `board/server.py` | ~1,579 | 1,600 | Refactor Watch (split routes by domain in v0.10.0) |
| `board/discovery.py` | ~1,030 | 1,100 | OK |
| `board/mcp.py` | ~1,005 | 1,050 | Watch (split OAuth/tools in v0.10.0) |
| `board/tokens.py` | ~643 | 750 | OK |
| `board/today.py` | ~516 | 600 | OK |
| `scripts/agent-worker.sh` | ~545 | 580 | OK |
| `board/migrations.py` | ~470 | 500 | OK |
| `board/schedules.py` | ~419 | 600 | OK |
| `board/notification_adapters.py` | ~409 | 600 | OK |
| `board/notifications.py` | ~408 | 600 | OK |
| `board/workflows.py` | ~388 | 600 | OK |
| `board/importer.py` | ~291 | 450 | OK |
| `board/backup.py` | ~220 | 400 | OK |
| `board/public_check.py` | ~189 | 350 | OK |
| `board/demo.py` | ~180 | 350 | OK |
| `board/notification_routes.py` | ~179 | 350 | OK |
| `board/updater.py` | ~174 | 350 | OK |
| `board/mcp_stdio.py` | ~120 | 300 | OK |
| `board/webhooks.py` | ~119 | 250 | OK |
| `adapters/*.sh` | 9–45 each | 120 each | OK |
