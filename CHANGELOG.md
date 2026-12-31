# Changelog

All notable changes to `agent-board` are documented in this file.

## v1.4.0 — 2026-12-31

**Zero-theatre cross-agent collaboration, Calm Focus UI, Schema v18–v19 security foundation & HANDOFF-01 worker reliability:** delivers portable upstream dossiers and git patch proof across machines/vendors, introduces the 5-step oversight ladder (`review` — *Review Result*) and harness-agnostic `orchestrator` Lead tokens, hardens worker sandboxing and `S1`–`S14` security controls, adds pre-claim capability/ACL/auth/disk reliability guardrails, and ships the calm 4-tab Focus & Playbooks workflow UI.

### Added
- **Universal Upstream Dossiers & Portable Git Review Proof (`board/collaboration.py`, `board/schema_v19.py`, `scripts/worker-worktree.sh`, Migration 19):**
  - Persists structured `result_summary` and `verification_summary` across both `complete` and `handoff` transitions, automatically injecting upstream outputs inside the untrusted-data prompt fence for downstream `depends_on` steps and MCP `claim_context`.
  - Auto-captures `head_sha`, `changed_files`, `diff_stat`, and a 32 KiB secret-redacted `patch_snapshot` into `handoffs.evidence_json`; cross-machine pull-workers replay patches in detached worktrees without clobbering `branch_name`, and `pair` reviews reject empty rubber-stamp approvals.
- **5-Step Oversight Ladder (`tier='review'`) & Lead Delegation (`board/lead_policy.py`, `board/playbook_guards.py`, `board/mcp_extra.py`):**
  - Adds **`review` (*Review Result*)** between `pair` and `gate` (*Ask Before Starting*) so drafts, PRs, and research start immediately without pre-start friction and pause at `Focus` for one human decision on the finished output; `start_approved_by` prevents approved single-step `gate` cards from double-gating.
  - Adds non-admin `orchestrator=True` Lead token capability plus MCP `board_playbook_save`, `board_lead_context`, and `board_task_heartbeat` while enforcing **Origin-Meet** policy boundaries, generation depth (`<= 3`), and root fan-out caps.
- **Worker Reliability & Dispatch Guardrails — HANDOFF-01 Specs 1–4 (`board/reliability.py`, `board/reliability_routes.py`, `scripts/worker-health.sh`):**
  - **Incomplete-Exit Quarantine:** Tracks repeated non-terminal adapter exits in `worker_card_quarantine`, automatically quarantining a `(worker_id, task_id)` pair after 3 strikes and surfacing `incomplete_exit_limit` after multi-worker exhaustion.
  - **Capability & Token ACL Pre-Claim Filtering:** Filters `/api/tasks/next` against the caller's bearer token lane scope and declared worker `capabilities` versus task `required_capabilities`.
  - **CLI Auth Preflight & Disk Space Gate:** Probes harness auth readiness before claiming (`auth_state`, exit-78 deferral without burning retry budget) and enforces `min_free_disk_mb` with optional `pre_claim_cleanup_hook`.
- **Security & Autonomy Foundation (`board/migrations.py`, `board/installs.py`, `scripts/worker-sandbox.sh`, `scripts/adapter-timeout.sh`, Migration 18):**
  - Adds `worker_profiles` (`pull_mode`, `cost_model`), `S1` origin trails, `S11` `bound_worker_id` & `run_id` lease ownership enforcement, `S12` `NoNewPrivileges` worker sandboxing, `S13` canonical full-card hash pre-LLM install gates, `S14` `needs_admin` audit trails, lane alias transforms, internal 10-day server stale-card sweeper, session names, and bounded process-group timeouts across all 8 adapters.
- **Calm Focus & ScrollPulse-Inspired Workflow UI (`board/web/focus.css`, `board/web/workflow.css`, `board/web/decision-modal.js`, `board/web/playbook-editor.js`, `board/playbook_builtins.py`):**
  - 4-destination top navigation (**`Focus`**, **`Playbooks`**, **`All Work`**, **`Team & Settings`**) with stepped Focus switcher, single-pane Team & Settings sub-tabs, searchable Agent Type combobox, clear human approver team roster & one-time invite link UX, atomic feedback-preserving decision modal, and 8 built-in Starter Playbooks (including `first-handoff`).

### Changed
- Bumped PWA shell cache to `CACHE_VERSION = 16` in `board/web/sw.js`, precaching `/focus.css`, `/workflow.css`, `/decision-modal.js`, and `/playbook-editor.js`.

## v1.3.0 — 2026-12-25

**Effortless updates, version drift visibility & zero-git distribution:** upgrades `update.sh` with WAL-safe SQLite backups, multi-unit discovery, `--tagged` releases, and automatic `/health`-checked rollback; replaces the external update pill with an in-app **"What's New"** modal; adds worker version drift badges + opt-in auto-update; and ships a one-line curl bootstrapper, Docker/Compose image, `pyproject.toml`, and GitHub Release asset workflow.

### Added
- **WAL-Safe, Unit-Aware `update.sh` & `--tagged` / `--dry-run` CLI Flags (`update.sh`, `board/cli.py`):**
  - Uses `sqlite3.Connection.backup()` (`0600`) instead of `cp -p` for safe hot backups under WAL mode.
  - Auto-discovers active `agent-board*.service` / `agent-board-worker*.timer` user units (including custom `AGENT_BOARD_DB` and host/port settings).
  - Probes `/health` after restart and automatically rolls back git `HEAD` and SQLite backup(s) if the health check fails (`--no-rollback` to opt out).
- **In-App "What's New & How to Update" Modal (`board/updater.py`, `board/web/recap-docs.js`, `board/web/index.html`, `board/web/app.js`):**
  - Caches GitHub Release titles and notes alongside `update_check.json`, detects install mode (`docker`, `desk`, `pipx`, `git`), and opens a plain-English modal with a 1-click copyable update command and alternate instructions.
- **Worker Version Drift Detection & Opt-In Auto-Update (`scripts/agent-worker.sh`, `scripts/worker-autoupdate.sh`, `board/web/ui-utils.js`, `board/web/workers-ui.js`):**
  - Workers include `worker_version` in heartbeats; outdated workers display a warning pill (`vX.Y.Z · update`) in the **Workers** tab.
  - Opt-in `"auto_update": true` in `worker.json` fast-forwards clean checkouts to the latest semver tag (throttled to every 6 hours, skipping dirty trees safely).
- **Opt-In Safe Auto-Update Timer (`scripts/autoupdate.sh`):**
  - Installs/manages `agent-board-autoupdate.timer` (`--schedule weekly|daily`) running `update.sh --tagged`.
- **Zero-Git Distribution Channels (`scripts/bootstrap.sh`, `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `pyproject.toml`, `.github/workflows/release.yml`, `docs/updating.md`):**
  - One-line curl bootstrapper verifying SHA-256 `checksums.txt` when published.
  - Non-root Python 3.12 Docker image with built-in `/health` check and GHCR release workflow (`amd64`/`arm64`).
  - Zero-dependency PEP 621 `pyproject.toml` (`dependencies = []`) for `pipx` / packaged installs.

### Changed
- Bumped PWA shell cache to `CACHE_VERSION = 11` in `board/web/sw.js`.

## v1.2.0 — 2026-12-24

**Account-first onboarding, actionable setup cards, BYOK/OpenRouter configurator & owner UX polish:** replaces throwaway-only onboarding with a 3-step guided setup wizard that reveals recommended helpers from the AI accounts a user already owns (with a 1-click technical exact-tool mode), adds `dot` and `gemini-cli` built-in presets (Migration 17), adds one-click demo cleanup and setup-card archiving, and ships an interactive technical BYOK / OpenRouter configurator in **Setup & DNS**.

### Added
- **Account-First Guided Setup Wizard (`board/onboarding.py`, `board/onboarding_routes.py`, `board/web/onboarding.js`, `board/web/onboarding.css`):**
  - 3-step modal wizard (**Style & Lanes → Your AI Accounts → Lead & Scopes**) supporting both **Guided Mode** (maps Google, Anthropic, OpenAI, xAI, DeepSeek, Dot/Muse/Hermes/OpenClaw, OpenRouter, and Ollama free/paid/API accounts to plain-English recommendations, e.g. Google AI Pro/Ultra → `agy-headless`) and **Technical Mode** (direct harness catalog picker).
  - Generates real, dependency-chained setup cards (`created_by='setup-wizard'`) with 1-click pre-filled modal actions (`setup:invite`, `setup:https`, `setup:connect:<harness>`, `setup:byok`, `setup:notifications`) and a final milestone card unlocked once earlier steps finish.
- **Technical BYOK & OpenRouter Explainer & Config UI (`board/web/byok.js`):**
  - Interactive configurator inside **Setup & DNS** for `OpenRouter`, `DeepSeek API`, `Google Gemini API`, `Anthropic API`, `OpenAI API`, `xAI Grok API`, `Ollama (Local)`, and custom OpenAI-compatible gateways via `opencode` and `aider`, generating `0600` `~/.config/agent-board/secrets.env` templates, `*_MODEL_{FAST,STANDARD,DEEP}` mappings, `worker-install.sh` commands, smoke tests, and downloadable files.
- **Built-in `dot`, `gemini-cli`, and `instinct` Presets + `agy --hub` & Meta Muse Tiers (`board/catalog_store.py`, `board/onboarding_catalog.py`, Migration 17):**
  - Migration 17 (`seed_v120_onboarding_harnesses`) adds `dot` (cloud MCP assistant), `gemini-cli` (Google Gemini terminal CLI), and `instinct` (personal iMessage/RCS assistant via Connected Apps where enabled or direct prompt with a scoped Bearer token) idempotently to upgraded databases.
  - Highlights `agy --hub` (Antigravity CLI v1.6.2+ browser workspace on `localhost:4400` for headless Linux/WSL) and `agy agentview` + `agy server` (v1.6.1+ persistent split-terminal cockpit with `--needs-you` and `--remote-agent`) alongside `agy-headless` for Google AI Pro/Ultra, and splits **Meta Muse** into `muse_free` (strong weekly free tier) and `muse_paid` (Power/Max or Muse Code CLI).
- **Antigravity `--hub` / `agentview` Helpers & Adapter Guard (`board/web/card-ui.js`, `board/web/ui-utils.js`, `adapters/agy.sh`, `board/doctor.py`):**
  - **Connect Agent** snippets for `agy-ide` keep `stdioSnippet` pure JSON and include ready-to-copy `agy --hub` (`ssh -L 4400:localhost:4400 <host>` / `--remote-control`) and `agy agentview --needs-you` / `--remote-agent` launch commands.
  - Task Detail Engineer View adds 1-click copy buttons for `agy --hub`, `agy agentview --needs-you`, and SSH port-forwarding whenever a card has a `repo` or `branch_name`.
  - `adapters/agy.sh` adds optional `AGY_SERVER_MODE=auto|isolated|shared` (`--no-server` / `--server`) with automatic unsupported-flag retry fallback.
  - Extracted `board/doctor.py` out of `board/cli.py` and added `agy` version probing (`>= 1.6.1` for `agentview`, `>= 1.6.2` for `--hub`) plus `gemini` and `grok` binary detection.
- **MCP & CLI Parity (`board/mcp_extra.py`, `board/cli.py`):**
  - Added MCP `board_standup` (read-only/advisor-safe daily/weekly recap) and `board_unblock` (lane-scoped requeue to `ready`, blocked for advisor tokens).
  - Added `agent-board demo clear [--scope demo|setup]` for both HTTP and local SQLite modes.
- **Safe Demo Clear & Setup Card Archive (`POST /api/demo/clear`):**
  - One-click **Clear Demo & Run Setup Wizard** / **Clear Demo Only** banner removes only `business-demo`/`demo-seed` tasks and mock demo workers while preserving real user work; **Archive Setup Cards** tidies completed `setup-wizard` cards.

### Changed
- **`install.sh` Approver Prompt Default:** Changed interactive prompt from `[y/N]` to `[Y/n]` so personal installs guide owners into creating their human approver link immediately.
- **Plain-English Owner UX (`board/web/index.html`, `board/web/app.js`, `board/web/tokens-ui.js`, `board/web/sw.js`):** Updated header subtitle and empty-board welcome flow, exported pre-filled `openAddWorkerDialog` / `openInviteDialog` helpers, added clearer human-gate guidance on non-human approve attempts, and bumped PWA shell cache (`CACHE_VERSION = 10`, precaching `/onboarding.css`, `/onboarding.js`, `/byok.js`, `/card-ui.js`, `/cards.css`, `/recap-docs.js`).

## v1.1.0 — 2026-12-24

**Team governance & multi-board scale:** shipped **Option A (Scoped Human Approvers + Workspaces)** and **Option B (Hub-and-Spoke Multi-Board Federation)** backed by Migration 16 (`workspaces_and_federation`), zero-build `/federation.js`, CLI/MCP parity, and strict service-worker bypass rules.

### Added
- **Scoped Human Approvers (`board/tokens.py`, `board/today.py`, `board/server.py`, `board/web/tokens-ui.js`, `board/web/app.js`):**
  - Added optional `approver_roles` scoping to `--human` tokens and one-time approver invites (`agent-board token issue --human --approver-roles ...`, `token invite --approver-roles ...`, `token update --approver-roles ...`, plus Web UI approver/invite controls).
  - Enforced lane-level approval checks (`can_approve_role`) across `POST /api/tasks/<id>/approve` and `Today` (`can_approve` annotation), letting co-owners or team leads approve only their designated lanes while keeping human-only cryptographic gates intact.
- **Workspaces (`board/store.py`, `board/federation.py`, `board/cli.py`, Migration 16):**
  - Migration 16 (`workspaces_and_federation`) adds `workspace` columns (and `idx_tasks_workspace`) to `tasks`, `lanes`, and `schedules`, plus `GET /api/workspaces` and `--workspace` filtering across `agent-board add`, `list`, `today`, and `standup`.
- **Hub-and-Spoke Multi-Board Federation (`board/federation.py`, `board/federation_routes.py`, `board/web/federation.js`, `board/mcp.py`, `board/web/sw.js`, Migration 16):**
  - Migration 16 adds `remote_ref` on `tasks` and the `remote_boards` SQLite table to register isolated spoke boards with SSRF-checked URLs (`is_valid_webhook_url`), redacted tokens, and opt-in dispatch controls.
  - Concurrent `GET /api/federation/today` rollup (`agent-board federation today`, MCP `board_federation_today`) merges local and remote `Today` items with `#task/<id>` deep links and surfaces a visible health alert if any spoke is unreachable.
  - Opt-in cross-board dispatch (`POST /api/federation/boards/<id>/dispatch`, `agent-board federation dispatch`, MCP `board_federation_dispatch`, `--remote-ref`) creates linked tasks across boards with bidirectional `remote_ref` notes and audit logging.
  - Added the zero-build `/federation.js` UI module (`CACHE_VERSION = 3` in `board/web/sw.js`, caching `/federation.js` while explicitly bypassing `/api/federation`).

## v1.0.0 — 2026-12-24

**General Availability (GA) milestone:** modularized core backend store (`board/store.py` reduced from `2,552` → `1,590` lines) and zero-build frontend (`board/web/app.js` reduced from `2,757` → `1,311` lines), consolidated static asset routing (`STATIC_WEB_ASSETS`), moved `BUILTIN_HARNESSES` out of `migrations.py` (`468` lines), and bumped the PWA shell cache cleanly.

### Changed
- **Backend Store Mixin Split:** Extracted `board/reviews_store.py` (`ReviewsStoreMixin`, 363 lines), `board/workers_store.py` (`WorkersStoreMixin`, 388 lines), and `board/maintenance_store.py` (`MaintenanceStoreMixin`, 267 lines) out of `board/store.py` (1,590 lines); moved `BUILTIN_HARNESSES` to `board/catalog_store.py` (re-exported by `board/migrations.py`, now 468 lines).
- **Frontend ES Module Split:** Extracted `board/web/ui-utils.js` (262 lines), `board/web/workers-ui.js` (529 lines), and `board/web/tokens-ui.js` (419 lines) out of `board/web/app.js` (1,311 lines); updated `board/web/sw.js` (`CACHE_VERSION = 2`) and replaced repetitive static route branches in `board/server.py` with `STATIC_WEB_ASSETS`.

## v0.11.0 — 2026-12-23

One-click Swarm Playbooks, installable mobile PWA with offline read mode, awaiting-ship deliverables & PR chips, multi-phase initiative progress strips, secret-safe comment guardrails with admin redaction, `agy.sh --effort` hardening, CLI polish, and complete documentation sync.

### Added
- **Awaiting-Ship Deliverables, Pinned Status Banner & PR Chips (`board/deliverables.py`, `board/web/deliverables.js`, Migration 14):** Extracts GitHub PR and HTTPS deliverable URLs from `handoff`/`complete` (plus explicit `--deliverable` / `--next-action` flags across REST, CLI, and MCP `board_ship`), keeps unshipped `done` cards surfaced in **Today** (`kind='awaiting_ship'`, `tier='decision'`) and protected from auto-archival until cleared via **Mark Shipped / Cleared** (`POST /api/tasks/<id>/ship`), and pins a unified **Current Status & Next Action** banner with clickable PR/deliverable chips at the top of Task Detail.

### Fixed
- **AGY Adapter `--effort` Guard & Fallback (`adapters/agy.sh`):** Only append `--effort` from `CARD_THINKING_LEVEL` when `MODEL` is non-empty or `AGY_ALLOW_EFFORT=1`, preventing crashes on models/CLIs that reject `--effort` with no explicit model. If `agy`/`agy-headless` still rejects `--effort` as unsupported/unknown, retry once cleanly without `--effort` and log a warning.

### Added
- **Swarm Playbooks (`board/playbooks.py`, `board/playbook_builtins.py`, `board/playbook_routes.py`, `board/web/playbooks.js`, Migration 14):** Reusable parameterized DAG templates with built-in workflows (`code-feature`: Plan → Build → Pair Review, `outreach-batch`: Draft → Human Gate → Log, `bug-triage`: Reproduce → Fix → Verify, `parallel-research`: Multi-Track Explore → Synthesize), Kahn topological sorting & cycle detection, safe `{{param}}` substitution, REST CRUD/preview/launch (`/api/playbooks*`), CLI (`agent-board playbook list|show|launch|create|delete`), MCP (`board_playbooks`, `board_playbook_launch`), and a 1-click **Playbooks** modal with custom template builder.
- **Installable Mobile PWA & Offline Today/Read Mode (`board/web/manifest.webmanifest`, `board/web/sw.js`, `board/web/pwa.js`, `board/web/icon.svg`, `icon-192.png`, `icon-512.png`):** Standards-based Web App Manifest with `#today` and `#playbooks` app shortcuts, crisp stdlib-generated icons, versioned service worker caching the app shell and strictly allowlisted read-only API routes (never caching `/api/tokens`, `/api/invites`, `/api/audit`, `/api/notifications`, `/oauth/*`, or `/mcp`), offline read-only banner, cache clearing on sign-out/401, and feature-detected install button (`beforeinstallprompt` + iOS Safari Add-to-Home hint).
- **Multi-Phase Initiative Progress Strip (`board/initiatives.py`, `board/web/initiatives.js`):** Compute topological phase layers from `parent_id` trees and `task_dependencies` chains and render an at-a-glance phase stepper in Task Detail with a 3-line rollup (*Current Phase · Shipped · Waiting on You*), lane-scoped masking for unauthorized sibling lanes, and an optional **Initiatives** toolbar filter + overview panel on the Board tab.
- **Secret-Safe Comment Guardrails & Admin Comment Redaction (`board/initiatives.py`, `board/server.py`, `board/store.py`, `board/web/initiatives.js`):** Detect `passphrase`/`secret`/`token`/`api key`/`password` keywords in `needs_input` block reasons (and secret-like draft text), show an inline warning banner advising out-of-band storage in `~/.config/agent-board/secrets.env` (configurable via `AGENT_BOARD_SECRETS_HINT`), and require explicit confirmation before posting. Added admin-only `POST /api/tasks/<id>/comments/<comment_id>/redact` with a 1-click Web UI **Redact** button that replaces the comment text, scrubs matching SQLite `events.payload` rows (including truncated `reason`/`note` payloads), and records a redacted `credential_audit_log` entry.
- **CLI Polish (`board/cli.py`):** Added `--refresh` to `agent-board doctor` (bypasses the 24h update-check cache) and `--depends-on` (comma-separated or repeatable) to `agent-board add` for both HTTP and local SQLite modes.

### Fixed
- **Public-Repo Hygiene (`board/initiatives.py`, `board/web/initiatives.js`, `board/web/app.js`):** Replaced the hardcoded secret-storage hint path with `~/.config/agent-board/secrets.env` (overridable via `AGENT_BOARD_SECRETS_HINT`) and added a hygiene test guard against internal path regressions.

### Docs
- **Full `v0.11.0` Documentation Sync (`README.md`, `docs/architecture.md`, `docs/adapters.md`, `docs/runbook.md`, `docs/tokens-and-onboarding.md`, `LINT_BUDGET.md`):** Documented Swarm Playbooks (Migration 15), Installable Mobile PWA & offline cache allowlist, Awaiting-Ship Deliverables (Migration 14), Multi-Phase Initiatives, Secret-Safe Comment Guardrails & admin redaction, `AGY_ALLOW_EFFORT` fallback, and current security status.

## v0.10.1 — 2026-12-20

Mobile task detail modal layout hardening and `#task/<id>` deep-link routing fix.

### Fixed
- **Mobile Task Detail Overflow (`board/web/app.css`, `board/web/app.js`, `board/web/swarms.js`):** Prevented CSS Grid `minmax(auto, 1fr)` blowout inside task detail modals, comments (`.comment-body`), handoffs, callout banners, Markdown lists/code blocks, and swarm subtask rows (`.swm-row`) so long URLs, unbroken paths, and wrapped footers fit cleanly on 360px–412px phone screens.
  - Added full-width mobile modal sizing under `@media (max-width: 600px)`, wrapping `.modal-head`/`.modal-foot`, responsive `.comment-compose`, and `min-inline-size: 0` / `max-inline-size: 100%` containment on form controls and pills.
- **Deep-Link Hash Routing (`board/web/app.js`):** Added `parseTaskHash()` matching both `#task/<id>` and `#task=<id>` across all task ID prefixes (not just `t_*`), plus a `hashchange` listener and hash cleanup when closing the task modal.

## v0.10.0 — 2026-12-20

Multi-channel push notifications, parallel subagent swarms with model/thinking tiers, SQLite-backed enrollment & security hardening, per-card git worktree isolation, new agent harnesses, and modular backend/frontend splits.

### Added
- **Multi-Channel Proactive Push Notifications (`board/notifications.py`, `board/notification_adapters.py`, `board/notification_routes.py`, `board/web/notifications.js`):** Zero-dependency outbound adapters for **Telegram Bot API**, **Slack incoming webhooks**, **Discord webhooks**, **ntfy topics**, and **custom HMAC-SHA256 webhooks** with custom header support.
  - Migration 12 adds `notification_channels` and `notification_deliveries` tables (delivery history capped at 100 entries per channel).
  - Wired to `task.gate_pending`, `task.review`, `task.blocked`, `task.unblocked` (dependency completion + manual unblock/requeue), and `task.stale` (cooldown-deduplicated stale alert sweep + `sweep_stale_tasks`).
  - Role and minimum-priority filtering, secret redaction in API/UI responses, secret preservation on `PATCH`, SSRF/scheme/CRLF validation, and full backwards compatibility with `AGENT_BOARD_WEBHOOK_URL` / `AGENT_BOARD_WEBHOOK_SECRET`.
  - Admin REST API (`/api/notifications*`), CLI (`agent-board notify list|add|test|delete|check-stale`), MCP tools (`board_notifications`, `board_notification_test`), `#task=<id>` UI deep-links, and the **Push Notifications & Webhooks** management card in the Workers tab.
- **Parallel Swarms & Model/Thinking Tiers (`board/swarms.py`, `board/web/swarms.js`):** Fan out parallel subtasks under a parent card (`POST /api/swarms`, `POST /api/tasks/<id>/swarm`, MCP `board_swarm`, CLI `agent-board swarm`, and **Spawn Swarm** modal in the Web UI), with optional automatic fan-in synthesis card (`depends_on` all subtasks) and `parent_id` tracking (up to 16 subtasks per call).
  - Added `model_tier` (`auto`, `fast`, `standard`, `deep`) and `thinking_level` (`auto`, `low`, `medium`, `high`) to tasks and recurring schedules, resolved dynamically at claim time (`effective_model_tier`, `effective_thinking_level`) and exported as `CARD_MODEL_TIER`, `EFFECTIVE_MODEL_TIER`, `CARD_THINKING_LEVEL`, and `EFFECTIVE_THINKING_LEVEL` to adapters.
  - Added CLI `agent-board edit` / `task-update` and `POST /api/tasks/<id>` / `PATCH /api/tasks/<id>` support for `model_tier`, `thinking_level`, `branch`, and `parent_id`.
- **SQLite Join Codes, Enrollment Persistence, Rate Limits & Audit Log (`board/security.py`, Migration 13):**
  - Migration 13 (`swarms_tiers_and_security`) adds `worker_join_codes`, `enrollment_requests`, and `credential_audit_log` tables, plus `parent_id`, `model_tier`, `thinking_level` on `tasks` and `model_tier`, `thinking_level` on `schedules`.
  - Worker join codes and pending enrollment requests persist across server restarts in SQLite (plaintext handoff tokens are never written to disk).
  - Thread-safe `SlidingRateLimiter` protects token auth, join/enrollment endpoints, and OAuth flows; `credential_audit_log` records redacted credential/token/invite/enrollment events (`GET /api/audit` and **Audit Log** modal in the Web UI).
- **Per-Card Git Worktree Isolation (`scripts/worker-worktree.sh`, `scripts/agent-worker.sh`):** Enable `--worktree` (or `worktree: true` / `WORKER_USE_WORKTREE=1` and optional `worktree_root` / `WORKER_WORKTREE_ROOT`) to give each claimed card its own isolated git worktree (`ab/<card_id>` or `CARD_BRANCH`), automatically recording the branch on the card and preserving worktrees that retain uncommitted or unpushed commits on teardown.
- **New Agent Harnesses & Tier-Aware Adapter Routing (`adapters/grok.sh`, `board/migrations.py`):** Added built-in support for `grok` (Grok Build CLI via `adapters/grok.sh`), `openclaw` (OpenClaw CLI), `t3-code` (T3 Code GUI/orchestrator), and `grokbot` (Grok Bot cloud VM), plus `*_MODEL_{FAST,STANDARD,DEEP}` tier routing across `agy`, `claude`, `codex`, `aider`, `opencode`, and `grok` adapters.

### Changed
- **Modular Backend & Frontend Splits:**
  - Extracted `board/catalog_store.py` (`CatalogStoreMixin`), `board/oauth_store.py` (`OAuthStoreMixin`), `board/oauth.py`, `board/admin_routes.py`, `board/swarms.py`, and `board/security.py` out of `store.py`, `server.py`, `mcp.py`, and `discovery.py`.
  - Extracted zero-build ES modules `board/web/app.js`, `board/web/swarms.js`, and `board/web/notifications.js` from `board/web/index.html`, bringing every core file back under `LINT_BUDGET.md` ceilings.

## v0.9.0 — 2026-12-19

Proactive multi-agent chaining, native recurring routines, first-class card editing, dead-end memory, and zero-build CSS modularization.

### Added
- **Task DAG Dependencies (`task_dependencies`, `board/workflows.py`):** Tasks accept `depends_on` (REST, MCP `board_create`/`board_update`, New Task modal). Circular dependencies and self-dependencies are rejected (HTTP 400). `claim_next()` skips cards with unmet dependencies (including direct `assigned_worker` pins), enriches downstream cards with `upstream_handoffs`, and emits `task.unblocked` when the final blocker finishes.
- **Native Recurring Routines (`schedules`, `board/schedules.py`):** Pure-stdlib UTC cadence scheduler (`every:<N>m|h`, `daily@HH:MM`, `weekdays@HH:MM`, `weekly:<day>@HH:MM`, `monthly:<1-28>@HH:MM`) with `skip_if_open` anti-pileup, background 60s server ticker, REST CRUD + `/run`, MCP `board_schedules`/`board_schedule_create`, and a mobile-friendly **Recurring Routines** card in the Workers tab.
- **First-Class Card Editing & Move Lane (`PATCH /api/tasks/<id>`, MCP `board_update`):** Edit title, body, priority, tier, acceptance criteria, repo, lane, assignment, and `depends_on` cleanly via API/MCP and inline **Move Lane** in Task Detail. Security guard clears human `gate` approval if a non-human mutates gated instructions or moves a card into `gate` tier.
- **Dead-End Memory (`POST /api/tasks/<id>/dead-end`, MCP `board_dead_end`):** Record failed approaches directly via REST/MCP and inject both `dead_ends` and `upstream_handoffs` into `claim_next()` payloads and `scripts/agent-worker.sh` prompts.
- **Zero-Build CSS Split (`board/web/app.css`):** Extracted the inline `<style>` block from `board/web/index.html` into `/app.css`, dropping `index.html` back comfortably under `LINT_BUDGET.md` ceilings.

## v0.8.0 — 2026-12-16

A backup is now enough to rebuild a desk on a new server, and putting one back is one command.

### Added
- **`agent-board restore [BACKUP]`** (`board/backup.py: restore`): makes a backup the live board.
  - The default is the newest backup; or name a file in the backup directory, or give a path.
  - It checks the backup against its manifest and runs SQLite's integrity check before it changes anything.
  - It refuses while the board answers at `AGENT_BOARD_HOST:PORT`, and asks first unless `--yes`.
  - The replaced database, with its `-wal` and `-shm` files, is moved to `before-restore-<UTC>/` (`0700`), never deleted. A failure partway puts it back.
  - As root, the new files get the data directory's owner, so the board's own user can open them.
  - Tokens (`--tokens`): `auto` keeps this machine's tokens if it has any, so a token revoked since the backup stays revoked, and otherwise (a new server) restores the backup's. `keep` never touches them. `backup` replaces them and names each revoked token it brings back.
  - `--list` shows every backup with its time, cards and tokens, and marks one that no longer matches its manifest as NOT USABLE.
- **Token registry in backups**: `backup` writes `board-<UTC>.tokens.json` (`0600`) next to the database, with its checksum and token count in the manifest.
  - The registry stores hashes and short prefixes only, never a usable token.
  - A registry that cannot be read fails the backup before anything is written.
  - `drill` checks the copy against the manifest, and pruning removes it with its backup.

### Changed
- The offsite copy command now runs once per file: the database, the token registry, then the manifest last. The offsite copy alone is enough to check and restore a backup.
- Re-running the desk installer stops `agent-board.service` before it replaces the code and migrates, and starts it again at the end. With `--no-start` it warns that a running board stays on the old code.
- The runbook's restore and move sections use `restore`. The move was rehearsed as a test: two desk installs, the backup's files copied across, restore by name, and the old owner token signing in to the new board as an approver.

### Fixed
- `doctor` checked `127.0.0.1:8731` whatever the board's configured address. It now checks `AGENT_BOARD_HOST:AGENT_BOARD_PORT`, so a desk on another port no longer reports UNREACHABLE.

### Also in v0.8.0 (PR #9)
- **Cross-lane direct `assigned_worker` claims (`board/store.py`):** `claim_next()` checks explicitly assigned cards for the calling worker before lane scans while keeping unapproved `gate`-tier cards strictly unclaimable.
- **Proactive `task.gate_pending` webhook (`board/store.py`):** Creating an unapproved `gate`-tier card emits `task.gate_pending` for immediate notification.
- **Stale-sweep hygiene (`board/store.py`, `board/schema.sql`, `board/today.py`):** `sweep_stale_tasks()` skips `[PINNED]` cards and marks expired cards with `block_kind='stale'` (routed to the `stale` tier in `Today` instead of `needs_input`).
- **Multi-port discovery (`board/discovery.py`, `board/cli.py`):** Added `parse_discovery_ports()` supporting comma-separated `AGENT_BOARD_DISCOVERY_PORTS` / `--ports` (e.g. `8731,8732`).
- **CWD-safe CLI wrapper (`scripts/agent-board`):** Strips `""` and CWD from `sys.path` before running `board.cli` so unrelated local `board/` packages never shadow `agent-board`.
- **Bounded multi-card AGY workers (`scripts/agent-worker.sh`, `adapters/agy.sh`):** Added `max_cards_per_run` (`WORKER_MAX_CARDS_PER_RUN`, default `1` for backwards compatibility) with RAM/admission/pause checks between cards, bounded `timeout` in `adapters/agy.sh`, and exit-code/empty-log diagnostics in the dead-man's switch.
- **Repository guardrails (`AGENTS.md`, `LINT_BUDGET.md`):** Documented zero-dependency rules, public hygiene, test commands, and file-size ceilings.

## v0.7.0 — 2026-12-15

### Added
- **Existing-Worker Join Codes (`POST /api/workers/<worker_id>/join-code`):** Admins can mint a 15-minute single-use join code pre-populated with an existing worker's harness, primary lanes, and fallback lanes (`#join-code-dialog` via 1-tap `Join Code` button per worker row), with optional automatic revocation of older tokens for that worker on redemption (`replace_tokens=true`).
- **Lane Coverage Attribution (`covering_workers`):** `GET /api/lanes` now includes each covering worker/agent (`id`, `kind`, `wildcard`) so operators can see which agents cover a lane and distinguish dedicated workers from `*` wildcards.
- **Unified Connected Fleet & Live Setup Status:** Merged heartbeat workers and active non-system MCP/CLI agent tokens in **Connected Fleet & Agents** with clearer state pills (`Live`, `Active (MCP)`, `Recent (MCP)`, `Awaiting check-in`, `Scheduled`, `Paused`, `Offline`), fleet summary counters, and a live **Board Connection Status** card at the top of **Setup & DNS**.

### Changed
- **Mobile-First Workers Tab (`board/web/index.html`):** Added container-query stacked-card layouts (`@container (width < 720px)`) across Pending Workers, Connected Fleet, Lanes, Agent Types, Issued Tokens, and Approver Links tables, plus `40px` coarse-pointer touch targets and collapsible Agent Types templates (`Show all templates`).
- **Tappable Multi-Select Lane Chip Pickers:** Replaced `<input list="lanes-datalist">` fields across Edit Worker, Edit Token, Add Worker / Connect Agent, One-Time Join Code, and Approve Worker modals with multi-select lane chip grids, `* All lanes` toggle where supported, and inline `+ add custom lane` entry.
- **Re-Enrollment Lane Sync:** Redeeming a join code for an existing worker now syncs server-side primary/fallback lanes (`update_worker_config`) even if an admin previously edited them remotely.

## v0.6.2 — 2026-12-15

### Fixed
- **Unified Agent Types Across Enrollment, Worker Script & Web UI:**
  - Replaced free-text harness inputs in **One-Time Worker Join Code** (`#jc-harness`) and **Approve Pending Worker** (`#ae-harness`) with dropdowns populated from the live `harnesses` table, and standardized **Workers** tab terminology on **Lanes** and **Agent Types**.
  - Added `BoardStore.resolve_harness()` and case-insensitive harness normalization + `agent_type` derivation across `board/discovery.py` and `BoardStore.worker_heartbeat()`.
  - Returned `harness_adapter` and `harness_default_cmd` in `worker-heartbeat` responses and wired `scripts/agent-worker.sh` + `buildConnectionSnippets()` so custom UI-created agent types run using their configured adapter/command.
- **Automatic Worker-to-Token Role Sync:** `POST /api/workers/<id>/config` now syncs updated primary + fallback roles to matching non-admin, non-human, non-advisor worker tokens by default (`sync_token_roles=true` toggle in **Edit Worker Routing**), preventing silent `403` drift.
- **Active MCP Agent Coverage in `Today`, Lanes & Agent Types:** Recently active non-advisor MCP/agent tokens (`claude`, `claude-duet`, etc.) now count toward lane and agent-type coverage across `GET /api/today`, `GET /api/lanes`, and `GET /api/harnesses`, eliminating false "uncovered lane" alerts.
- **Test Hygiene:** Closed SQLite test connections explicitly in `test_today_and_advisor.py` and `test_plan_import.py` to eliminate `ResourceWarning` noise.

## v0.6.1 — 2026-12-15

Support for a client's desk install.

### Added
- **Runbook** (`docs/runbook.md`): one page for whoever supports a desk install: where everything is, how to tell it is healthy, what to do for each failure (tunnel `530`, board `502`, failed backup or drill, a lost phone or leaked token, a misbehaving agent), how to update, how to restore a backup on the same server (rehearsed on a staged desk install), how to move to a new server, and how to remove a desk.

### Fixed
- Re-running the desk installer without `--host` or `--port` reset them to `127.0.0.1:8731`, moving the board off the port its tunnel points at. It now keeps the last run's values, as it already did for the public URL and copy command.
- `agent-board update` on a desk install failed partway with a git error, and `doctor` suggested it there. `desk.env` now sets `AGENT_BOARD_PROFILE=desk`; on a desk, `update` refuses and prints the desk update steps, and `doctor` gives them instead.
- The desk installer's closing message points at `scripts/tunnel.sh setup` when no public URL is set.

## v0.6.0 — 2026-12-14

Reach the board from Claude on the web and your phone, and know it works before you try.

### Added
- **Tunnel helper** (`scripts/tunnel.sh`): `setup --hostname board.example.com` runs the Cloudflare Tunnel steps in order: login (once), create (credentials `0600`), DNS route, a config that sends only that hostname to `http://127.0.0.1:PORT` and answers `404` to anything else, and an `agent-board-tunnel.service` unit (a user unit, or a system unit as root). It then sets the board's public URL in `desk.env` or the user service, restarts the board, and checks the address from outside until it passes. A step already done is skipped, so running it again is safe. Also `run` (the tunnel in this terminal) and `check URL`. Flags: `--port`, `--name`, `--overwrite-dns`, `--no-service`, `--no-start`, `--no-board-update`, `--no-check`, `--config-dir`, `--prefix`.
- **`agent-board public-check [URL]`** (`board/public_check.py`): checks the public address the way a hosted assistant reaches it, through DNS and the tunnel: HTTPS and not a local address, DNS, `/health` answered by agent-board, `/.well-known/oauth-protected-resource` naming this address, `/api/me` refused without a token, and `/mcp` answering `401` with a `WWW-Authenticate` header that points at this address's metadata. Each failure says what to do: a Cloudflare `530` means the tunnel is not running, a `502` means it cannot reach the board, and a wrong address in the metadata names the `AGENT_BOARD_PUBLIC_URL` to set. Exits `1` until every check passes; `--json` for scripts. Uses `AGENT_BOARD_PUBLIC_URL` when no address is given.
- The Web UI's **Setup & DNS** tab shows the helper and the check instead of four raw `cloudflared` commands.

### Security
- `public-check` fails if the public address signs a visitor in without a token, which is what a proxy that drops `X-Forwarded-For` and `CF-Connecting-IP` would do while `--local-admin` is on.

## v0.5.0 — 2026-12-13

The Owner's Desk release: the board as one business's command center, run on its own server, with a first screen that says what needs the owner.

### Added
- **Today** (`board/today.py`): at most five things that need a person, ranked, with the rest behind **Show N more**. On the Web UI's first screen (including phones), and as `agent-board today`, `GET /api/today?visible=N` and the MCP tool `board_today`.
  - Tiers, in order: health (failed or overdue checks, unreadable sources), approvals (`gate` cards waiting to start, or with results to approve), decisions (`silent`/`notify` cards in review), questions (blocked `needs_input`/`capability`), uncovered work, stale cards. Within a tier: card priority, then days waited.
  - Uncovered: a ready card that has waited 24 hours with no online, unpaused worker for its lane, agent type or pinned worker, and no claim in that lane in the last 3 days (hosted assistants never heartbeat), grouped by lane, type or worker. `pair` cards waiting for a second agent count too.
  - A source the board cannot read is shown as a health item, never as an empty list.
- **Advisor tokens**: read every lane (cards, Today, standup, workers, lanes, agent types) and comment. Every other write is `403` over REST, MCP and OAuth. CLI `token issue --advisor`, REST `POST /api/tokens {"advisor": true}`, and **Workers → + Advisor Token** in the Web UI. Over MCP an advisor sees only the read tools and `board_comment`.
- **Sprint plan import**: `agent-board import sprint-plan FILE [--dry-run] [--plan NAME] [--no-create-lanes] [--lane-level N]` and admin `POST /api/import/sprint-plan`. `##` headings become lanes and bullets become cards, with `[gate|pair|notify|silent]`, `[p0-5]`/`[priority:N]` and `[for:agent-type]` tags, indented bodies and `Done when:` acceptance lines. Re-importing skips cards already imported (migration `v10`: `tasks.import_key`). Example: `docs/examples/sprint-plan.md`.
- **Backups and restore drills**: `agent-board backup [--dest] [--keep 14] [--copy-cmd]` writes a self-contained `0600` copy with a manifest and can hand it to an offsite copy command (run without a shell). `agent-board drill` restores the newest backup into a scratch folder, runs SQLite's integrity check, and checks that every live card created before the backup is in it. Both record a health check (migration `v9`: `health_checks`) that Today and `doctor` report when it fails, or when a backup is over 2 days old or a drill over 8 days old.
- **Desk install profile**: `sudo bash install.sh --profile desk [--public-url URL] [--backup-copy-cmd CMD]` (`scripts/install-desk.sh`) runs the board as its own system user with root-owned code in `/opt/agent-board`, private data in `/var/lib/agent-board`, loopback admin off, hardened systemd units, a nightly backup timer and a weekly drill timer, a CLI wrapper that runs as the service user, and the owner's human token minted on the terminal and never saved. It finishes with a first backup and drill.
- **Approver links: human tokens without a command line.** An approver signed in to the Web UI clicks **Workers → + Invite Approver** to create a one-time link for their other phone or a co-owner; opening it creates that person's human approver token in their own browser and signs them in. Links work once, expire (default 24 hours, up to 7 days), can be cancelled under **Approver links**, and are stored only as hashes. CLI `token invite` / `token invites [--revoke ID]`; REST `POST /api/invites`, `GET /api/invites`, `POST /api/invites/<id>/revoke`, and unauthenticated `POST /api/invites/redeem`. Only a human approver with admin, or a person at the server's terminal, can create one.
- **Business demo**: **Load Business Demo** on an empty board (or `agent-board demo business`, admin `POST /api/demo/business`) seeds a made-up 12-person landscaping company from the sample plan and works it through the normal store calls, so Today shows three approvals, a decision, a question and a pair card waiting for a second agent. No health result is faked. `docs/demo-walkthrough.md` is a 10-minute phone script for it.
- `agent-board doctor` lists the backup and drill checks.
- Env: `AGENT_BOARD_BACKUP_DIR`, `AGENT_BOARD_BACKUP_COPY_CMD`.

### Security
- Installers print a one-time approver link instead of a raw human token, so a token left in terminal scrollback no longer stays valid.
- Advisor tokens can never be admin, human or lane-scoped: minting or editing one that way is refused, and those flags are dropped if `tokens.json` is edited by hand.
- The desk profile closes the "agent running as the same OS user" limit in `SECURITY.md` for client installs.

### Changed
- Today's uncovered items read correctly for one card ("1 pair card ... waits").
- Standup, `GET /api/tasks`, `GET /api/tasks/<id>` and MCP `board_list`/`board_show` read every lane for admin and advisor tokens.
- `install.sh` takes `--profile personal|desk` (default `personal`, unchanged).

## v0.4.0 — 2026-12-13

### Security
- **Only a human can approve.** Tokens gain a `human` capability, separate from `admin`. Approving a `gate` or `review` card now needs a human token (`agent-board token issue --human`); admin alone gets `403` with `needs_human: true`.
- **No admin bypass of gate cards.** Admins can no longer claim or complete an unapproved `gate` card, and no one can archive one and restore it to `done` without approval.
- **Agents cannot promote themselves.** MCP and OAuth identities are always non-human, even when authorized with a human token. Only a human caller can mint a human token or change the flag. Minting one locally needs an interactive terminal and the typed word `human`.
- **Loopback is not human.** The `--local-admin` identity stays on by default but cannot approve. The new opt-in `--local-human` (`AGENT_BOARD_LOCAL_HUMAN=1`) is for machines with no agents on them.
- **Bad tokens get 401.** On loopback, a request that sends a wrong or revoked token is refused instead of falling back to local admin.
- **Local `agent-board approve`** needs a human token (`--token`, or typed at a hidden prompt) instead of working with no credentials.
- `SECURITY.md` gains a threat model: an agent running as the same OS user can still edit the database file, so run the board as its own user for a hard boundary.

### Added
- **`pair` tier: a builder and a different reviewer agent must agree** (migration `v8`). The builder hands off and cannot complete the card. Another agent reviews it and approves (the card is done, and `approved_by` names both agents), asks for changes (the card goes back to `ready`, pinned to the builder when online), or releases the review. After `AGENT_BOARD_PAIR_MAX_ROUNDS` (default 3) rounds of changes, the card is blocked for a person.
  - A reviewer must differ from the builder by worker id and by token (the token that claimed the build and the one that handed off). An optional `reviewer_type` requires a given agent type, or `other-type` for any type except the builder's.
  - Reviews are claimable work: `next --reviews` / REST `reviews: true` / MCP `include_reviews` may return a card with `claim_kind: "review"` and a renewable review lease. A review comes before a ready card of equal or lower priority in the same lane.
  - CLI `add --tier pair --reviewer-type`, `review TASK --approve|--changes|--release --notes`; REST `POST /api/tasks/<id>/review`; MCP `board_review`.
  - `agent-worker.sh` reviews by default (`PAIR_REVIEWS=0` to opt out), uses a reviewer prompt for review claims, and gives back a review its agent left without a verdict.
  - Web UI: `pair` tier and reviewer picker on new cards, "needs reviewer" / "reviewing" chips, and builder, reviewer and round in the card detail.
- **Cards for an agent type or one worker** (migration `v7`: `tasks.assigned_harness`, `tasks.assigned_worker`). Any available worker of the type may claim a type card; only the named worker may claim a pinned card. Matching is case-insensitive and sits on top of the lane filter. At equal priority, pinned cards beat type cards and type cards beat open cards.
  - CLI: `add --agent-type/--worker`, `assign TASK --agent-type/--worker/--anyone`. REST: `assigned_harness`/`assigned_worker` on `POST /api/tasks`, `POST /api/tasks/<id>/assign`. MCP: `board_create` takes `agent_type`/`assigned_worker`; new `board_assign`.
  - Creating or reassigning a card returns `warnings` when no worker of the type is online, the worker is offline or unregistered, or no online worker covers the lane. Unknown types are `400`; a worker of a different type is `409`.
- **Defined lanes and agent types from every surface.** CLI `lane {list,add,update,remove}` and `agent-type {list,add,update,remove}`; MCP `board_lanes`, `board_define_lane` and `board_define_agent_type` (admin only). `AGENT_BOARD_STRICT_LANES=1` refuses cards in undefined lanes (default: warn). An agent type with open cards waiting cannot be removed.
- **Availability at a glance.** Lanes report `ready_cards`, `online_workers` and `uncovered`; agent types report `online_workers`, `idle_workers` and `waiting_cards`.
- **Web UI:** agent-type and worker pickers on new cards, an assignment chip on each card, reassign in the card detail, availability columns and warnings in the Lanes and Agent Types tables, a human pill on tokens, a **Human approver** checkbox in token edit (humans only), **+ Human Approver Token** for humans, and an **Approve** dialog that asks for a human approver token when the signed-in token is not human. **Restore to Done** is hidden for unapproved gate cards.
- `install.sh` keeps the saved admin token non-human and offers, on a terminal, to mint your human approver token, shown once and never saved.

### Changed
- `BoardStore.claim_next()` drops `allow_gate`; `BoardStore.complete_task()` drops `is_admin`. Gate rules no longer depend on who is calling.
- `POST /api/tasks` returns `{"task": ..., "warnings": [...]}`.
- The demo seed defines its lanes and adds a card for the `claude` agent type.

### Fixed
- `install.sh` and `worker-install.sh` no longer fail under `set -u` when `$USER` is unset (`loginctl enable-linger`).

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
