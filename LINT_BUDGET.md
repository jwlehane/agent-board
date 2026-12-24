# LINT_BUDGET.md — File-Size & Modularity Guardrails

This file tracks current size baselines and soft ceilings so `agent-board` stays maintainable and easy for both humans and agents to navigate without a build step.

## Rules

- Do not grow any file listed under **Refactor Watch** without either splitting a cohesive module out or justifying why in the PR description.
- New modules should stay under **600 lines** (Python) or **350 lines** (shell).
- Zero third-party runtime dependencies; keep `board/` stdlib-only.

## Current Baseline & Ceilings (2026-12-24)

### Backend (`board/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `board/cli.py` | 1,885 | 1,950 | Watch |
| `board/store.py` | 1,637 | 1,800 | OK (split `reviews`, `workers`, `maintenance`, `catalog`, `oauth` mixins) |
| `board/server.py` | 1,479 | 1,550 | OK (declarative `STATIC_WEB_ASSETS` + route modules) |
| `board/discovery.py` | 1,038 | 1,100 | OK |
| `board/mcp.py` | 947 | 960 | Watch |
| `board/tokens.py` | 695 | 750 | OK |
| `board/playbooks.py` | 576 | 600 | OK |
| `board/initiatives.py` | 574 | 600 | OK |
| `board/catalog_store.py` | 549 | 600 | OK (includes `BUILTIN_HARNESSES`) |
| `board/today.py` | 529 | 600 | OK |
| `board/backup.py` | 487 | 600 | OK |
| `board/federation.py` | 476 | 600 | OK |
| `board/swarms.py` | 476 | 600 | OK |
| `board/migrations.py` | 472 | 500 | OK (hard test ceiling `< 500`) |
| `board/workflows.py` | 466 | 600 | OK |
| `board/schedules.py` | 450 | 600 | OK |
| `board/admin_routes.py` | 447 | 600 | OK |
| `board/notification_adapters.py` | 409 | 600 | OK |
| `board/notifications.py` | 408 | 600 | OK |
| `board/security.py` | 394 | 600 | OK |
| `board/workers_store.py` | 393 | 600 | OK |
| `board/reviews_store.py` | 363 | 600 | OK |
| `board/schema.sql` | 356 | 450 | OK |
| `board/oauth.py` | 304 | 450 | OK |
| `board/importer.py` | 291 | 450 | OK |
| `board/playbook_routes.py` | 278 | 450 | OK |
| `board/deliverables.py` | 267 | 600 | OK |
| `board/maintenance_store.py` | 267 | 600 | OK |
| `board/federation_routes.py` | 236 | 450 | OK |
| `board/playbook_builtins.py` | 216 | 350 | OK |
| `board/oauth_store.py` | 200 | 350 | OK |
| `board/public_check.py` | 189 | 350 | OK |
| `board/demo.py` | 180 | 350 | OK |
| `board/notification_routes.py` | 179 | 350 | OK |
| `board/updater.py` | 174 | 350 | OK |
| `board/mcp_stdio.py` | 120 | 300 | OK |
| `board/webhooks.py` | 119 | 250 | OK |
| `board/__init__.py` | 3 | 50 | OK |

### Frontend (`board/web/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `board/web/index.html` | 1,425 | 1,500 | OK |
| `board/web/app.js` | 1,400 | 1,600 | OK (split `ui-utils`, `workers-ui`, `tokens-ui`, `federation` modules) |
| `board/web/app.css` | 576 | 600 | OK |
| `board/web/workers-ui.js` | 529 | 600 | OK |
| `board/web/tokens-ui.js` | 442 | 600 | OK |
| `board/web/playbooks.js` | 343 | 600 | OK |
| `board/web/federation.js` | 337 | 600 | OK |
| `board/web/notifications.js` | 333 | 600 | OK |
| `board/web/initiatives.js` | 309 | 600 | OK |
| `board/web/swarms.js` | 262 | 600 | OK |
| `board/web/ui-utils.js` | 262 | 600 | OK |
| `board/web/sw.js` | 199 | 350 | OK |
| `board/web/pwa.js` | 148 | 350 | OK |
| `board/web/playbooks.css` | 146 | 350 | OK |
| `board/web/deliverables.js` | 127 | 600 | OK |
| `board/web/manifest.webmanifest` | 49 | 150 | OK |
| `board/web/icon.svg` | 17 | 100 | OK |
| `board/web/icon-192.png` | 10 | — | Binary PNG asset |
| `board/web/icon-512.png` | 10 | — | Binary PNG asset |

### Scripts (`scripts/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `scripts/agent-worker.sh` | 558 | 600 | Watch |
| `scripts/install-desk.sh` | 351 | 400 | OK |
| `scripts/tunnel.sh` | 296 | 350 | OK |
| `scripts/worker-worktree.sh` | 99 | 200 | OK |
| `scripts/agent-board` | 15 | 60 | OK |
| `scripts/agent-board-mcp` | 8 | 60 | OK |

### Adapters (`adapters/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `adapters/agy.sh` | 83 | 120 | OK |
| `adapters/grok.sh` | 63 | 120 | OK |
| `adapters/claude.sh` | 26 | 120 | OK |
| `adapters/aider.sh` | 22 | 120 | OK |
| `adapters/codex.sh` | 22 | 120 | OK |
| `adapters/opencode.sh` | 22 | 120 | OK |
| `adapters/muse.sh` | 12 | 120 | OK |
| `adapters/custom.sh` | 11 | 120 | OK |
