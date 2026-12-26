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
| `board/cli.py` | 1,828 | 1,900 | OK (extracted `board/doctor.py`) |
| `board/store.py` | 1,637 | 1,800 | OK (split `reviews`, `workers`, `maintenance`, `catalog`, `oauth` mixins) |
| `board/server.py` | 1,496 | 1,550 | OK (declarative `STATIC_WEB_ASSETS` + route modules) |
| `board/discovery.py` | 1,038 | 1,100 | OK |
| `board/mcp.py` | 956 | 960 | Watch (extracted `board/mcp_extra.py`) |
| `board/tokens.py` | 695 | 750 | OK |
| `board/playbooks.py` | 576 | 600 | OK |
| `board/initiatives.py` | 574 | 600 | OK |
| `board/catalog_store.py` | 552 | 600 | OK (includes `BUILTIN_HARNESSES`) |
| `board/today.py` | 529 | 600 | OK |
| `board/backup.py` | 487 | 600 | OK |
| `board/federation.py` | 476 | 600 | OK |
| `board/swarms.py` | 476 | 600 | OK |
| `board/migrations.py` | 482 | 500 | OK (hard test ceiling `< 500`) |
| `board/onboarding.py` | 452 | 600 | OK (wizard plan builder & demo cleanup) |
| `board/onboarding_catalog.py` | 377 | 600 | OK (style, account-reveal & BYOK presets) |
| `board/doctor.py` | 194 | 600 | OK (CLI version probe & redacted diagnostics) |
| `board/mcp_extra.py` | 79 | 600 | OK (`board_standup` & `board_unblock` parity tools) |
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
| `board/updater.py` | 246 | 350 | OK (release notes cache & install-mode detection) |
| `board/mcp_stdio.py` | 120 | 300 | OK |
| `board/webhooks.py` | 119 | 250 | OK |
| `board/onboarding_routes.py` | 55 | 250 | OK |
| `board/__init__.py` | 3 | 50 | OK |

### Frontend (`board/web/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `board/web/index.html` | 1,424 | 1,500 | OK |
| `board/web/app.js` | 1,470 | 1,600 | OK (split `ui-utils`, `card-ui`, `recap-docs`, `workers-ui`, `tokens-ui`, `federation`, `onboarding`, `byok`) |
| `board/web/app.css` | 576 | 600 | OK |
| `board/web/workers-ui.js` | 554 | 600 | OK |
| `board/web/onboarding.js` | 499 | 600 | OK |
| `board/web/tokens-ui.js` | 461 | 600 | OK |
| `board/web/playbooks.js` | 592 | 600 | Watch (two-view editor, edit/duplicate, reorder & dep picker) |
| `board/web/federation.js` | 337 | 600 | OK |
| `board/web/notifications.js` | 333 | 600 | OK |
| `board/web/initiatives.js` | 309 | 600 | OK |
| `board/web/byok.js` | 279 | 600 | OK |
| `board/web/onboarding.css` | 305 | 350 | OK |
| `board/web/card-ui.js` | 327 | 600 | OK (Owner/Engineer view, human cards, smart dropdowns & Antigravity helper) |
| `board/web/recap-docs.js` | 312 | 600 | OK (modern Recap dialog, 5-tab Docs & What's New update modal) |
| `board/web/cards.css` | 280 | 350 | OK |
| `board/web/swarms.js` | 262 | 600 | OK |
| `board/web/ui-utils.js` | 290 | 600 | OK |
| `board/web/sw.js` | 205 | 350 | OK |
| `board/web/pwa.js` | 148 | 350 | OK |
| `board/web/playbooks.css` | 247 | 350 | OK |
| `board/web/deliverables.js` | 127 | 600 | OK |
| `board/web/manifest.webmanifest` | 49 | 150 | OK |
| `board/web/icon.svg` | 17 | 100 | OK |
| `board/web/icon-192.png` | 10 | — | Binary PNG asset |
| `board/web/icon-512.png` | 10 | — | Binary PNG asset |

### Scripts (`scripts/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `scripts/agent-worker.sh` | 573 | 600 | Watch |
| `scripts/install-desk.sh` | 351 | 400 | OK |
| `scripts/tunnel.sh` | 296 | 350 | OK |
| `scripts/bootstrap.sh` | 118 | 350 | OK (zero-git tarball installer/updater) |
| `scripts/autoupdate.sh` | 98 | 350 | OK (opt-in weekly/daily systemd timer) |
| `scripts/worker-autoupdate.sh` | 68 | 350 | OK (opt-in throttled worker updater) |
| `scripts/worker-worktree.sh` | 99 | 200 | OK |
| `scripts/agent-board` | 15 | 60 | OK |
| `scripts/agent-board-mcp` | 8 | 60 | OK |

### Adapters (`adapters/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `adapters/agy.sh` | 117 | 120 | OK |
| `adapters/grok.sh` | 63 | 120 | OK |
| `adapters/claude.sh` | 26 | 120 | OK |
| `adapters/aider.sh` | 22 | 120 | OK |
| `adapters/codex.sh` | 22 | 120 | OK |
| `adapters/opencode.sh` | 22 | 120 | OK |
| `adapters/muse.sh` | 12 | 120 | OK |
| `adapters/custom.sh` | 11 | 120 | OK |
