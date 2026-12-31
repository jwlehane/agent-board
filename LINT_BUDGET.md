# LINT_BUDGET.md — File-Size & Modularity Guardrails

This file tracks current size baselines and soft ceilings so `agent-board` stays maintainable and easy for both humans and agents to navigate without a build step.

## Rules

- Do not grow any file listed under **Refactor Watch** without either splitting a cohesive module out or justifying why in the PR description.
- New modules should stay under **600 lines** (Python / JS) or **350 lines** (shell / CSS).
- Zero third-party runtime dependencies; keep `board/` stdlib-only.

## Current Baseline & Ceilings (2026-12-30)

### Backend (`board/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `board/cli.py` | 1,862 | 1,900 | Watch (extracted `board/doctor.py`) |
| `board/store.py` | 1,727 | 1,800 | OK (delegates to `collaboration`, `lead_policy`, `reviews_store`, `workers_store`, `maintenance_store`) |
| `board/server.py` | 1,467 | 1,500 | OK (declarative `STATIC_WEB_ASSETS` + route modules; hard test `< 1,501`) |
| `board/discovery.py` | 1,080 | 1,100 | OK |
| `board/mcp.py` | 923 | 960 | OK (delegates extra tools to `board/mcp_extra.py`) |
| `board/tokens.py` | 744 | 750 | Watch (`orchestrator` & `lead_persona` scopes) |
| `board/installs.py` | 599 | 600 | Hard ceiling `< 600` |
| `board/profiles.py` | 597 | 600 | OK (`card.requires` <-> `worker.capabilities` subset preflight) |
| `board/reliability.py` | 594 | 600 | OK (`incomplete_exit` 2-retry cap, sticky `needs_input`, auth quarantine rules) |
| `board/admin_cards.py` | 592 | 600 | OK |
| `board/playbooks.py` | 582 | 600 | OK (`step_key`, worker/harness templates, 5-tier DAG & Origin-Meet) |
| `board/initiatives.py` | 574 | 600 | OK |
| `board/mcp_extra.py` | 571 | 600 | OK (`board_lead_context`, `board_playbook_save`, heartbeat/reroute parity) |
| `board/today.py` | 569 | 600 | OK (`approve_start` vs `approve_result` & dependency suppression) |
| `board/hygiene_and_reroute.py` | 565 | 600 | OK |
| `board/catalog_store.py` | 563 | 600 | OK (`BUILTIN_HARNESSES` & `review` lane defaults) |
| `board/routing.py` | 554 | 600 | OK (ghost-worker dedup & review coverage) |
| `board/workflows.py` | 546 | 600 | OK |
| `board/workers_store.py` | 537 | 600 | OK |
| `board/swarms.py` | 518 | 600 | OK (goal parent container dependency guard & `step_key`) |
| `board/admin_routes.py` | 496 | 600 | OK |
| `board/reliability_routes.py` | 497 | 600 | OK (quarantine/incomplete-exit routes, mixin, Today health & CLI) |
| `board/backup.py` | 487 | 600 | OK |
| `board/migrations.py` | 486 | 500 | Hard ceiling `< 500` (v19 extracted to `board/schema_v19.py`) |
| `board/federation.py` | 478 | 600 | OK |
| `board/schedules.py` | 457 | 600 | OK |
| `board/reviews_store.py` | 453 | 600 | OK (git SHA verification & anti-rubber-stamp review guard) |
| `board/onboarding.py` | 453 | 600 | OK |
| `board/install_routes.py` | 446 | 450 | Hard ceiling `< 450` |
| `board/sessions.py` | 419 | 600 | OK |
| `board/notification_adapters.py` | 409 | 600 | OK |
| `board/notifications.py` | 408 | 600 | OK |
| `board/schema.sql` | 396 | 450 | OK |
| `board/security.py` | 394 | 600 | OK |
| `board/worker_auth.py` | 393 | 600 | OK |
| `board/onboarding_catalog.py` | 377 | 600 | OK |
| `board/playbook_builtins.py` | 413 | 450 | OK (8 starter playbooks including `first-handoff` cross-worker draft & review) |
| `board/maintenance_store.py` | 362 | 600 | OK |
| `board/collaboration.py` | 358 | 600 | OK (universal upstream dossier, claim context & git proof capture) |
| `board/auth_guards.py` | 337 | 600 | OK |
| `board/oauth.py` | 332 | 450 | OK |
| `board/lead_policy.py` | 318 | 600 | OK (5-tier ladder, Lead delegation & orthogonal S13/S14 caps) |
| `board/playbook_routes.py` | 309 | 450 | OK (human `/approve` route & author guards) |
| `board/importer.py` | 294 | 450 | OK |
| `board/deliverables.py` | 267 | 600 | OK |
| `board/federation_routes.py` | 247 | 450 | OK |
| `board/updater.py` | 246 | 350 | OK |
| `board/playbook_guards.py` | 236 | 600 | OK (Origin-Meet anti-laundering & agent playbook guards) |
| `board/oauth_store.py` | 200 | 350 | OK |
| `board/schema_v18.py` | 196 | 350 | OK |
| `board/doctor.py` | 194 | 600 | OK |
| `board/public_check.py` | 189 | 350 | OK |
| `board/demo.py` | 180 | 350 | OK |
| `board/notification_routes.py` | 179 | 350 | OK |
| `board/mcp_stdio.py` | 148 | 300 | OK |
| `board/schema_v19.py` | 119 | 350 | OK (schema v19 migration) |
| `board/webhooks.py` | 119 | 250 | OK |
| `board/onboarding_routes.py` | 55 | 250 | OK |
| `board/__init__.py` | 3 | 50 | OK |

### Frontend (`board/web/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `board/web/index.html` | 1,493 | 1,500 | OK (4-view shell, 7 single-pane settings tabs & 2-step Connect modal) |
| `board/web/app.js` | 1,516 | 1,600 | OK (ScrollPulse 3-step Focus workflow & single-pane settings tabs) |
| `board/web/app.css` | 578 | 600 | OK |
| `board/web/tokens-ui.js` | 596 | 600 | OK (searchable autocomplete combobox, 2-step Connect modal & human invites) |
| `board/web/workers-ui.js` | 554 | 600 | OK |
| `board/web/onboarding.js` | 510 | 600 | OK |
| `board/web/playbooks.js` | 475 | 600 | OK (smart worker A/B dropdowns, seasonal prompts, live coverage preflight) |
| `board/web/decision-modal.js` | 400 | 600 | OK (Action-First Decision Box, git proof badge & peer disagreement view) |
| `board/web/cards.css` | 344 | 350 | OK |
| `board/web/federation.js` | 337 | 600 | OK |
| `board/web/notifications.js` | 333 | 600 | OK |
| `board/web/card-ui.js` | 329 | 600 | OK (3-signal Owner cards & Engineer metadata disclosure) |
| `board/web/recap-docs.js` | 312 | 600 | OK |
| `board/web/initiatives.js` | 309 | 600 | OK |
| `board/web/onboarding.css` | 305 | 350 | OK |
| `board/web/ui-utils.js` | 290 | 600 | OK (5-tier plain-English labels) |
| `board/web/byok.js` | 279 | 600 | OK |
| `board/web/playbook-editor.js` | 275 | 600 | OK (visual Playbook step builder across all 5 tiers) |
| `board/web/focus.css` | 333 | 350 | OK (mobile topbar containment, 4-tab nav, Focus cockpit & Decision Box) |
| `board/web/swarms.js` | 262 | 600 | OK |
| `board/web/playbooks.css` | 247 | 350 | OK |
| `board/web/sw.js` | 210 | 350 | OK (`CACHE_VERSION = 16`) |
| `board/web/workflow.css` | 187 | 350 | OK (ScrollPulse step bars, searchable combobox & calm badge hierarchy) |
| `board/web/pwa.js` | 148 | 350 | OK |
| `board/web/deliverables.js` | 127 | 600 | OK |
| `board/web/manifest.webmanifest` | 49 | 150 | OK |
| `board/web/icon.svg` | 17 | 100 | OK |
| `board/web/icon-192.png` | 10 | — | Binary PNG asset |
| `board/web/icon-512.png` | 10 | — | Binary PNG asset |

### Scripts (`scripts/`)

| File | Current Lines | Soft Ceiling | Status |
|---|---|---|---|
| `scripts/agent-worker.sh` | 552 | 600 | OK (claim_context dossier, patch replay & review prompt fencing) |
| `scripts/install-desk.sh` | 351 | 400 | OK |
| `scripts/worker-sandbox.sh` | 325 | 350 | Hard ceiling `< 350` |
| `scripts/worker-auth-telemetry.sh` | 299 | 350 | OK |
| `scripts/tunnel.sh` | 296 | 350 | OK |
| `scripts/adapter-timeout.sh` | 274 | 350 | OK |
| `scripts/worker-health.sh` | 249 | 350 | OK (pre-claim disk gate, `agy -p` single-session rule & post-exit checks) |
| `scripts/adapter-session.sh` | 227 | 350 | OK |
| `scripts/adapter-auth.sh` | 210 | 350 | OK |
| `scripts/worker-worktree.sh` | 170 | 200 | OK (detached-HEAD review worktree & patch_snapshot replay) |
| `scripts/bootstrap.sh` | 118 | 350 | OK |
| `scripts/autoupdate.sh` | 98 | 350 | OK |
| `scripts/worker-autoupdate.sh` | 68 | 350 | OK |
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
