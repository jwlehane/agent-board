# How the Agent Board Works

A plain-language guide for operators and AI agents using `agent-board`. It explains what the board is, how cards move, how workers connect safely, and how the rule-based orchestrator and safety invariants protect your fleet.

> [!IMPORTANT]
> **Current release (`v1.3.0`) vs target design (Orchestrator Plan v2.4):**
> Today's running server is **`agent-board` v1.3.0**. Features marked **`[Shipped v1.3.0]`** exist now. Features marked **`[Planned — Phase 0b | 1 | 2 | 3–4 | 5]`** are approved design targets shipping one pull request at a time; do not call unshipped endpoints, CLI flags, or target lane names until the matching phase ships. Keep your deployment's machine list, account pools, and alert hours in a private fleet runbook outside this repository.

**Companion public docs:** [`architecture.md`](architecture.md) (SQLite/module internals) · [`tokens-and-onboarding.md`](tokens-and-onboarding.md) (token minting & setup) · [`adapters.md`](adapters.md) (harness adapters) · [`../SECURITY.md`](../SECURITY.md) (threat model & desk profile).

---

## Core Mental Model

- **The board stores state; agents do the work.** The board is a lightweight SQLite WAL server with HTTP, Web UI, CLI, and MCP interfaces. Agents run on workstations, laptops, monitors, or cloud sessions and talk to the board with scoped bearer tokens.
- **Zero AI inside the server.** Every routing check, retry rule, lease sweep, safety gate, and alert is deterministic code. Same inputs, same actions.
- **Humans hold the gate.** Merges, deploys, external sends, spend, deletions, and software installs stay behind explicit human approval. No automated rule or agent can approve its own work.
- **One source of truth.** Agents and humans learn about work from the board or template-only notices emitted by the board — never from ad-hoc chat relays.

---

## 1. Plain-Language Glossary (Canonical Taxonomy)

Use one word for one meaning across UIs, docs, and agent prompts:

| Term | Plain Meaning | Stored As / Notes | Status |
|---|---|---|---|
| **Card** | One unit of work. | `tasks` row (`task` stays in code/API) | `[Shipped v1.3.0]` |
| **Lane** | A kind of work (code, docs, operations, accounting, etc.). | `tasks.role`, `lanes.name` — say **lane**, not "role", in prose/UI | `[Shipped v1.3.0]` |
| **Oversight tier** | How much oversight a card needs: **Quiet** (`silent`) · **Tell me** (`notify`) · **Second agent signs off** (`pair`) · **Human approves** (`gate`). | `tasks.tier` | `[Shipped v1.3.0]` |
| **Agent brand** | Which AI tool executes work (for example, Antigravity, Claude Code, Muse, Codex). | `harness` | `[Shipped v1.3.0]` |
| **Connection type** | How the agent reaches the board: **command line** (`cli`), **app** (`gui`), or **cloud** (`cloud`). | `agent_type` | `[Shipped v1.3.0]` |
| **Worker** | One registered agent instance on one host that can claim cards. | `workers` row — tokens alone never count as lane coverage | `[Shipped v1.3.0]` |
| **Token** | A bearer key (`abt_*`) scoped to specific lanes and flags. Only SHA-256 hashes are stored server-side. | `tokens.json` | `[Shipped v1.3.0]` |
| **Claim & lease** | A worker asserting "I have this card" for a bounded window (default 15 min), extended by heartbeats. | `lease_expires_at` | `[Shipped v1.3.0]` |
| **Run** | One execution attempt by one worker on a card. | `runs` row | `[Shipped v1.3.0]` |
| **Hand-off** | A worker passing finished prep to review or asking the owner to decide. | `handoffs` row | `[Shipped v1.3.0]` |
| **Dead end** | An approach that already failed on a card (approaches only, never infra logs). | `dead_ends` row | `[Shipped v1.3.0]` |
| **Swarm / playbook** | A card split into child cards / a reusable template for creating them. | `parent_id`, `playbooks` | `[Shipped v1.3.0]` |
| **Today** | The ranked list of items needing the owner right now. | Computed view (`board/today.py`) | `[Shipped v1.3.0]` |
| **Display state** | Plain-language label derived from stored `status`, `block_kind`, dependencies, approvals, and coverage. | Pure `compute_display_state()` | `[Planned — Phase 2]` |
| **Pull mode** | When a worker looks for work (`auto`, `look_on_wake`, `manual`, `maintenance_only`, `session`, `scheduled`). | `workers.pull_mode` | `[Planned — Phase 1]` |
| **Worker profile** | Server-authoritative capabilities, denied capabilities, machine size, budget pool, and install permissions. | `worker_profiles` table | `[Planned — Phase 1]` |
| **Budget pool** | Shared usage/cooldown tracking across workers billed under the same provider plan or API key. | `budget_pools`, `plan_catalog`, `accounts` | `[Planned — Phase 3]` |
| **Origin / generation** | Provenance of a card (`human`, `orchestrator`, `agent`), its `root_id`, and how many agent hops from a human created it. | `tasks.origin`, `root_id`, `generation` | `[Planned — Phase 1]` |
| **RACI** | Derived **Effective Responsible**, **Accountable** human, **Consulted** reviewer, and **Informed** humans/named workers. | `accountable`, `informed_json` + dynamic Responsible | `[Planned — Phase 2]` |
| **Install request** | Structured, exact-version request for host software installed only after explicit owner approval. | `tasks.install_request_json` (S13) | `[Planned — Phase 1]` |
| **Chief Engineer / Chief of Staff** | Advisory designations on a worker's profile (never lanes). | `worker_profiles` designation | `[Planned — Phase 4]` |

**Retired words:** Do not use *"queued"*, *"todo"*, *"pending"*, or *"covering token"* in new docs or UI labels. Use **`ready`** (storage) / the derived display state (UI) and **registered worker**.

---

## 2. Card Lifecycle & Display States

### Stored Lifecycle `[Shipped v1.3.0]`

Cards move through six stored statuses: `ready`, `running`, `review`, `blocked`, `done`, and `archived`. Blocked cards record a `block_kind`:

- `dependency` — waiting on upstream work
- `needs_input` — waiting on the owner for a decision or missing info
- `capability` — this worker lacks required hardware, tools, or permissions
- `transient` — passing failure (including expired 15-minute leases)
- `stale` — untouched in `ready` for 10 days (auto-expiry sweep, **not** a lease timeout)

*(Note: In `v1.3.0`, expired leases set `blocked/transient`, and nothing retries them automatically.)*

### Derived Display States & 5 Business Groups `[Planned — Phase 2]`

Rather than migrating stored columns, one pure function `compute_display_state(task, coverage, now)` computes a human label using **strict first-match-wins precedence**. (`exhausted` is added to `VALID_BLOCK_KINDS`.)

| Order | Display State (Engineer Label) | Business Group | Condition (First Match Wins) | Who Moves It Next |
|---|---|---|---|---|
| 1 | **Ready to ship** | Needs you | `status='done'` AND `awaiting_ship=True` (open PR or `next_human_action`, `shipped_at IS NULL`) | Owner (merge/deploy & ship) |
| 2 | **Done** / **Archived** | Done | `status='done'` / `status='archived'` | — |
| 3 | **Stalled (reclaiming)** | Stuck | `status='running'` AND `lease_expires_at < now` | Orchestrator lease sweep |
| 4 | **In progress** | Moving | `status='running'` (live lease) | Active worker |
| 5a | **In review** | Moving | `status='review'` AND `tier='pair'` AND live review lease | Active peer reviewer |
| 5b | **Waiting for peer review** | Waiting | `status='review'` AND `tier='pair'` (unclaimed or expired lease) | Eligible peer agent |
| 5c | **Needs your approval** | Needs you | `status='review'` AND `tier='gate'` | Owner (`approve_task`) |
| 5d | **Needs your decision** | Needs you | `status='review'` AND `tier IN ('notify','silent')` | Owner (`complete` / requeue) |
| 6 | **Needs you** | Needs you | `status='blocked'` AND `block_kind='needs_input'` | Owner |
| 7 | **Stuck** | Stuck | `status='blocked'` AND (`block_kind IN ('capability','exhausted')` OR `transient` with `attempts >= max_attempts`) | Owner or reroute |
| 8 | **Blocked on dependency** | Waiting *(Stuck if edgeless >24 h)* | `status='blocked'` AND `block_kind='dependency'` | Owner / upstream fix |
| 9 | **Retrying** | Moving | (`blocked/transient` AND `attempts < max_attempts`) OR (`ready` AND `next_retry_at > now`) | Orchestrator at `next_retry_at` |
| 10 | **Waiting on other work** | Waiting | `status='ready'` AND unmet `task_dependencies` | Automatic when upstream finishes |
| 11 | **Needs your OK to start** | Needs you | `status='ready'` AND `tier='gate'` AND `approved_by IS NULL` | Owner (`approve_task`) |
| 11b | **Needs your OK to install** | Needs you | `status='ready'` AND unapproved or mismatched S13 `install_request` | Owner (`approve-install` / `decline-install`) |
| 12 | **No one can take this** | Stuck | `status='ready'` AND no eligible worker covering lane/capability past `pull_mode` grace | Orchestrator / owner |
| 13 | **Waiting for a worker** | Waiting | `status='ready'` (claimable now, covered) | Worker poll / long-poll |

**Additional Phase 2 lifecycle guarantees:**
- **Dependency integrity:** `block --kind dependency` creates a real `task_dependencies` edge (edgeless blocks escalate after 24 h). An archived upstream satisfies a dependency **only** when `completed_at IS NOT NULL`, so abandoned cards never launch downstream work.
- **Dynamic 3-line card top layer:** *What* (plain title), *Where it stands* (display state + context), *Needs from you* (`tasks.next_human_action` or `"Nothing"`), plus derived RACI (*Effective Responsible* = active worker, else pinned worker, else `"Next free <lane> worker"`, so sleeping laptops never deadlock `ready` cards).
- **Non-rejecting status notes:** Optional `--status-line` notes are sanitized, redacted, and truncated server-side (20 words / 140 chars) — never rejected with HTTP 400.

---

## 3. Lanes, Capabilities & Routing Precedence

- **Work-type lanes, not machine names.** Prefer lanes named for the kind of work (`code`, `ops-light`, `docs-research`, `accounting`, `marketing`, `human`, `general`) over per-host or per-agent lanes.
- **Never create a standalone `code-review` lane.** `handoff_task()` keeps `tasks.role` on the build lane, and peer-review claiming (`_next_review_conn()`) enforces distinct-builder/distinct-token rules there. A separate `code-review` lane would claim review cards as builds and bypass self-approval protection.
- **Strict 3-tier routing precedence `[Planned — Phase 1]`:**
  1. **Hard safety floors (never bend, even for pins):** `gate` approval, S13 `install_request` approval + `bound_worker_id` + `--supports-install-v1`, `worker_profiles.denied_capabilities`, `metered` cost opt-in, and `lanes.min_mem_mb`.
  2. **Explicit pins:** `assigned_worker` and `assigned_harness` (never altered by the orchestrator except stale-pin cleanup on non-`gate`, non-install cards pinned to missing workers or workers offline >7 days).
  3. **Lane queue defaults:** lane provides default `required_capabilities` and `min_size` (cards may add requirements, never weaken lane defaults).
- **Atomic delegation (`reroute_task`) `[Planned — Phase 1]`:** Lets a light/mismatched worker safely release a claimed card with an observation, exclude itself, close the run as `outcome='rerouted'` (excluded from fault counts), and reset `status='ready'`. Capped at 2 reroutes (3rd → `blocked/needs_input`); refused on `install_request` cards.

---

## 4. Connecting Agents, Pull Modes & Waking

### Connection Paths `[Shipped v1.3.0]`

- **Command-line workers (`cli`):** Run `scripts/agent-worker.sh` on a timer or supervisor; poll `POST /api/tasks/next`, isolate each card in a git worktree, run heartbeats, and enforce a dead-man switch on unexpected exit.
- **Local apps / IDEs (`gui`):** Connect over stdio MCP (`board mcp`) with a scoped token.
- **Cloud agents (`cloud`):** Connect over HTTPS to `/mcp` with OAuth 2.1 or a scoped bearer token.

### Pull Modes, Long-Poll Waking & Deterministic Probe `[Planned — Phases 1 & 5]`

| Pull Mode | Behavior | Orchestrator Handling |
|---|---|---|
| `auto` | Timer fallback + server wake | Full coverage, wake, and idle checks |
| `look_on_wake` | Persistent timer + wake/resume hook | Longer coverage grace; skipped by short idle alarms |
| `manual` | Human-triggered runs only | Skipped by automatic idle/coverage alarms |
| `maintenance_only` | Heartbeats & upkeep only; never claims | Treated as paused for claims |
| `session` | App-only interactive sessions | Non-urgent work; shows *"moves when you open `<app>`"* |
| `scheduled` | Cloud agent polling on a schedule | Shows `next_look_at`; excluded from 15-min empty alarms |

- **Cloud registration (`board_worker_heartbeat`) `[Planned — Phase 1]`:** Registers cloud/session agents explicitly as workers with `pull_mode` and `next_look_at`, stopping wildcard tokens from inflating lane coverage.
- **Worker-initiated long-poll `[Planned — Phase 5]`:** `GET /api/workers/<id>/wait?timeout=55` lets workers wait for work over their existing bearer token — zero inbound ports, NAT-safe, zero SSRF surface, sub-100 ms wake latency.
- **Zero-AI install probe `[Planned — Phase 5]`:** Reports structured facts only (board reachability `cli`/`mcp`/`none`, RAM/CPU/swap/disk, installed harnesses, zero-token sign-in check, SQL run history). Never reads or summarizes startup files, memory files, or run logs; never runs automatic LLM test tasks. New or re-probed workers stay paused until the owner approves the profile.

---

## 5. Deterministic Orchestrator (`R1–R11`) `[Planned — Phases 3–4]`

Runs inside the server scheduler loop (every 30–60 s) using one pure `plan_actions(snapshot, now, policy)` function, a single `BEGIN IMMEDIATE` transaction (never invoking re-entrant store methods under `_lock`), and a **post-commit outbox** for all outbound notices and wakeups.

- **Audit isolation:** Logs to `orchestrator_log` / `orchestrator_notices` (never `tasks.events`), so dry-runs never reset `idle_sec`.
- **Safe rollout:** Starts with **all** rules R1–R11 in dry-run for 3 days. Kill switch `AGENT_BOARD_ORCHESTRATOR=off` sets `health_checks.max_age_sec=0` so `Today` stays clean.
- **Action budget & dedup:** Max 30 automatic moves/hr board-wide (exceeding trips the circuit breaker). Notices deduplicate across flaps on a 24 h cooldown key and honor deployment quiet hours.

| Rule | Trigger | Action | Guardrails |
|---|---|---|---|
| **R1** | `blocked/transient` (infra failures only: `auth_required`, `oom`, `lease_expired`, pre-start `timeout`) | Wait backoff (2 m, 10 m, 60 m), then requeue | Max 3 attempts, stop after 2 distinct workers. `agent_quit`, `crash`, and install failures get **0 retries**. Never moves `origin='agent'` or `install_request` cards across machines. |
| **R2** | `blocked/transient` with `attempts >= max` | Transition to `blocked/exhausted` (**Stuck**), notify once | Prevents alert loops. |
| **R3** | Adapter exit code `78` (`auth_required`) | Set `workers.auth_state='needs_signin'` (separate from `bench_until`), refuse claims, notify once | Cleared only by zero-token local credential check (max 1/15 m) or manual recheck. Never greps logs. |
| **R4** | 3 worker-fault failures (`crash`, `lease_expired`, `<15 s` start fail) on **fresh cards (`attempts == 0`)** in 1 h | Set `bench_until` backoff (30 m → 2 h → 24 h), notify once | Immune to poison-pill cards (`attempts >= 1`). Fleet floor never benches the last online worker for a capability unless `auth_required`. |
| **R5** | Unpinned claimable `ready` card has 0 eligible online workers past `pull_mode` grace | Surface **No one can take this**, notify once/day | Excludes wildcard non-worker tokens; never alters pins. |
| **R6** | Claimable `ready` card + eligible idle `auto` worker (not `defer_reason`-blocked) | Wake worker via long-poll waiter | Max 1 wake/worker/min; skips low-memory deferred nodes. |
| **R7** | Unapproved `gate` or `install_request` card `>= 24 h` | Daily reminder | Uses existing `task.gate_pending` notice path. |
| **R8** | Unclaimed/expired `pair` review card `>= 2 h` | Wake eligible distinct peer reviewers | Flags `uncovered_reviewer` if none available; never pokes for human-only reviews. |
| **R9** | Ownerless `ready` card (0 workers in lane >= 15 m, or `general` >= 24 h) or stale pin (>7 d offline / missing) | Ownerless → `human` lane; stale pin → unpin & notify | Never touches `running`, `review`, `blocked`, `gate`, or `install_request` cards. Counts toward 30/hr cap. |
| **R10** | Online idle `auto` worker, 0 claims in 24 h, >= 1 card actually passes `is_claimable_by()` for >= 2 h | Flag "idle but not pulling", notify once/day | Zero false positives on pinned, dep-blocked, or scheduled cards. |
| **R11** | Shared `budget_pool_id` reaches 100% or receives provider `429` / `rate_limited` | Pause pool claims until reset/cooldown | `rate_limited` never R4-benches workers or burns card `attempts`. Final 20% reserved for `priority >= 4`. |

---

## 6. Worker Profiles & Shared Budget Pools `[Planned — Phases 1 & 3–5]`

- **Server-authoritative `worker_profiles`:** Heartbeats cannot overwrite human-locked fields (`locked_by_human_json`). `denied_capabilities` always overrides `allowed_capabilities`. Free-text notes are for humans only and never parsed by automation.
- **Shipped `plan_catalog` + local `accounts`:** Provider rate-limit windows live in a centrally refreshed catalog. **Unpublished limits hold no numeric guess** (enforced by CI).
- **4-level trust order:** (1) live provider error/cooldown → (2) live usage reported by the worker → (3) counting against published numeric caps → (4) catalog windows for ranking only.
- **Honest fallback & overage guard:** Accounts without usage reporting run `reactive_only` (cooldown backoff: 5, 15, 30, 60 m; **one canary** runs first after cooldown ends). When a flat-rate plan hits 100% with overage credits enabled, routine dispatch stops and extra runs require per-card metered opt-in.
- **Metered API pools:** Never a default route; require explicit per-card opt-in plus a provider-side spend cap on the API key itself.

---

## 7. Safety Invariants

### Enforced Today `[Shipped v1.3.0]`

- **Human-only gate approvals:** `approve` requires a token marked `human=true` (local loopback approval is off by default).
- **Two-token peer review:** `pair` cards record builder and reviewer principals; self-review is blocked.
- **Read-only advisors:** `advisor=true` tokens can read and comment only, never claim or mutate tasks.
- **Hashed tokens & redaction:** `tokens.json` stores SHA-256 hashes only; admin `redact` endpoint scrubs comments and matching event payloads; dedicated `--profile desk` isolates the server DB and tokens under a system OS user.

### Target Safety Invariants (`S1–S13`) `[Planned — Phases 0b–5]`

These rules override every orchestrator rule and cannot be disabled by automation:

| # | Invariant | What It Prevents |
|---|---|---|
| **S1** | **Origin trail:** Every card stores `origin` (`human` / `orchestrator` / `agent`), `root_id`, and `generation` (`0` for human, `+1` per agent hop). | Lost provenance |
| **S2** | **Agent cards stay home:** Agent-created cards are claimable only in the creator's own lanes; cross-machine moves require owner approval (start as `gate`). | Cross-machine spread |
| **S3** | **Creation limits:** Per-token hourly create limit (start: 10/hr), generation cap (2), per-root descendant cap (20), and lane minimum tier. | Infinite card loops |
| **S4** | **One pause switch:** Board-wide claim halt; auto-trips when agent-created cards spike or the orchestrator hits 30 moves/hr. | Runaway cascades |
| **S5** | **Infra-only retries:** Retry only `auth_required`, `oom`, `lease_expired`, and pre-start `timeout`; stop after 2 workers; ownerless → `human`. | Bad cards bouncing across hosts |
| **S6** | **No broadcast to agents:** `informed` targets humans and named workers only. Notices use fixed templates with IDs, never agent-written text/links. | Fan-out prompt injection |
| **S7** | **Signed, empty pokes:** Prefer worker long-poll. Any optional outbound poke carries only "look now", HMAC-signed with timestamp over a private channel. | Unauthorized triggers or leaks |
| **S8** | **Probe sends facts, not files:** Structured hardware/CLI/auth fields only; no memory or startup file contents; built-in checks instead of LLM test cards. | Memory exfiltration & quota burn |
| **S9** | **No logs or query-URLs on cards:** Logs live only in run records (admin-readable); strip URLs with query strings; pre-claim zero-token sign-in check (`exit 78`). | Leaked secrets & PII |
| **S10** | **Metered agents are fenced:** API-key spend cap at provider; metered workers never cover `general` or fallbacks; exhaustion pauses instead of cascading. | Runaway spend |
| **S11** | **Enrollment can't widen reach:** Reject `*`, disallowed lanes, and duplicate `worker_id`; new workers start paused; bind brand & `bound_worker_id` on tokens; allowlist OAuth redirect hosts; reject admin tokens at OAuth consent. | Rogue worker enrollment |
| **S12** | **Card text is data:** Prompts fence card text as untrusted data; cards cannot edit credentials, startup files, systemd units, or push to `main`. Committed lockfile syncs (`uv sync --frozen --only-binary :all:`, `npm ci --ignore-scripts`) stay inside the worktree; skip-permissions adapters scrub `AGENT_BOARD_TOKEN` and run under `NoNewPrivileges=yes`. | Prompt injection & privilege escape |
| **S13** | **Software installs only with owner OK (hardened):** **(1)** Orthogonal `install_request` gate (Order 11b), unclaimable regardless of `tier`; non-human `tier` downgrades → HTTP 403. **(2)** `POST /api/tasks/<id>/approve-install` requires a cryptographic `abt_*` token with **both** `human=true AND admin=true` (rejects loopback, MCP/OAuth, advisors, and non-admin approvers). **(3)** Domain-separated SHA-256 hash covers board/task/epoch/`target_worker`/`role`/`repo`/`branch_name`/`title`/`body`/`acceptance`/sorted `items`; any non-human edit, `unblock`, or `unarchive` clears approval; `PATCH` while `running` → HTTP 409; atomic single-use `install-consume` enforces a 7-day TTL. **(4)** Single `target_worker` with `bound_worker_id` + `--supports-install-v1` + `worker_profiles.allow_installs` (`allow_sudo_installs` for `apt` `sudo`, both default `0`). **(5)** Deterministic **pre-LLM** execution in `agent-worker.sh` under `env -i` from `/tmp` (no `AGENT_BOARD_TOKEN`, `shell=False` `argv`, isolated tool prefix appended at the end of `PATH` with collision rejection). **(6)** Closed `source` enum (`apt`, `pypi`, `npm`, `brew`, `vendor_archive`); streaming `curl \| sh` is banned; `vendor_archive` is human-only (`https://`, no query string, allowlisted host, max 100 MiB, 64-hex SHA-256, `1..4` named binaries); `sudo: true` is valid **only** for `apt` via a short-TTL (300 s) signed-ticket root helper. **(7)** Agent proposals always display *"An agent asked"*, cannot use URL installs, are capped at 2 open per token / 3 per hr board-wide, and are banned in swarms/schedules/playbooks/federation. **(8)** Append-only `install_runs` audit table + `decline-install` + zero retries (`install_security_failed` / `install_failed`). | Unapproved, tampered, replayed, shadowed, or injected installs |

---

## 8. `Today`, NOC Dashboard (`N1–N14`), Judgment Calls & Chief Designations

- **`Today` `[Shipped v1.3.0]`** becomes the top band of the **NOC Dashboard `[Planned — Phases 2–4]`**: *Red flags → Amber → Fleet → Lanes → Flow*. Every flag displays a plain business sentence first, a recommended safe action, and folded engineer details.

| # | Check | Level | Plain Meaning |
|---|---|---|---|
| **N1** | Submarining worker | Red | Online & polling, 0 claims in 24 h while claimable work exists |
| **N2** | Empty lane | Red / Amber | Lane has 0 registered workers (Red if cards waiting, else Amber) |
| **N3** | Uncovered card | Red | `ready` card with 0 eligible online workers past grace |
| **N4** | Widow card | Red | Open card with no owner, open child of done parent, or broken upstream |
| **N5** | Dead pin | Red | Pinned to an unregistered worker or one offline >= 7 days |
| **N6** | Scope mismatch | Red / Amber | Wildcard token (Red), over-privileged worker token, or config/token drift |
| **N7** | Needs sign-in | Red | Worker `auth_state` is `needs_signin` |
| **N8** | Dead-weight worker | Amber | Registered, offline or 0 claims for 14 days |
| **N9** | Dead-weight lane | Amber | No new cards in 30 days |
| **N10** | Budget | Amber / Red | Pool bucket at 80% (Amber) or 100% (Red) |
| **N11** | Gate / install waiting | Amber | Unapproved `gate` or `install_request` card waiting >= 24 h |
| **N12** | Board safety | Red | Pause switch tripped, orchestrator missed 5 ticks, or S3 cap hit |
| **N13** | Config gaps | Amber | Missing lane description/prompt or unaccepted worker profile |
| **N14** | Install audit fault | Red | Approved S13 install run ended without a receipt or hit `install_security_failed` (backed by 7-day `install_runs` band) |

- **Judgment calls `[Planned — Phase 4+]`:** Ambiguous flags generate a fixed-template request (max 5/day) sent only to a flat-rate subscription agent for a recommendation comment. Metered agents never take these by default; the owner always decides.
- **Chief Engineer & Chief of Staff `[Planned — Phase 4+]`:** Profile designations (not lanes) identifying who answers code vs triage judgment requests. One worker may hold both, flagged Amber because it removes the second opinion.

---

*Assisted by Google Antigravity (Gemini Carbon (High), Gemini Neon (High), Gemini Helium (High)) · 2026-12-30 · Ref: GBK-4c0929b8*
