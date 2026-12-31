# Worker Reliability Guardrails, Capabilities & Host Health

`agent-board` pull-workers (`scripts/agent-worker.sh`) enforce four deterministic, zero-LLM guardrails so unattended headless hosts never spin in silent retry loops, claim tasks requiring interactive capabilities they lack, or crash mid-run on full disks.

## 1. Per-Host Worker Configuration (`~/.config/agent-board/worker.json`)

All host-specific capabilities and disk safety thresholds live in `worker.json` (or environment variables), keeping repository code portable across machines:

```json
{
  "board_url": "https://board.example.com",
  "token": "abt_replace_with_scoped_worker_token",
  "worker_id": "node-headless-agy",
  "harness": "agy",
  "roles": ["code", "general"],
  "fallbacks": ["docs-research"],
  "capabilities": ["docker"],
  "min_mem_mb": 512,
  "min_free_disk_mb": 500,
  "max_disk_used_pct": 90,
  "pre_claim_cleanup_hook": "find /tmp -maxdepth 1 -name 'ab-scratch-*' -mtime +1 -exec rm -rf {} +",
  "max_auto_retries": 2,
  "max_cards_per_run": 1,
  "worktree": true
}
```

For a desktop or laptop worker with an active browser or OAuth session, declare those capabilities explicitly:

```json
{
  "worker_id": "workstation-gui",
  "harness": "agy",
  "roles": ["general", "ops-light"],
  "capabilities": ["interactive_oauth", "browser_session"]
}
```

| `worker.json` Key | Env Override | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `capabilities` | `WORKER_CAPABILITIES` | `[]` | Comma-separated or JSON array of host/session capabilities advertised on enrollment, heartbeats, and `/claim` |
| `min_free_disk_mb` | `MIN_FREE_DISK_MB` | `500` | Minimum free disk space (MiB) required before polling `/api/tasks/next` (`0` disables) |
| `max_disk_used_pct` | `MAX_DISK_USED_PCT` | `90` | Maximum filesystem usage percentage allowed before polling `/api/tasks/next` (`0` or `100` disables) |
| `pre_claim_cleanup_hook` | `PRE_CLAIM_CLEANUP_HOOK` | `""` | Optional shell command executed at most once per worker run (60s timeout, token-scrubbed, `flock` FD `200` closed) when disk thresholds breach |
| `max_auto_retries` | `WORKER_MAX_AUTO_RETRIES` | `2` | Maximum automatic retries when a headless subprocess exits `0` without transitioning its claimed card (`incomplete_exit`) |

Server-side environment toggle:
- `AGENT_BOARD_AUTO_UNBLOCK_ON_COMMENT=1` (default `0`): when enabled on `agent-board-server` (or local CLI), a new comment posted by a **human** (`abt_*` human token, local Web UI admin, or local SQLite CLI) automatically unlocks a sticky `needs_input` card and returns it to `ready`. Agent comments never auto-unblock.

---

## 2. The Four Guardrails & How They Integrate

### A. Single-Session Headless Prompt Contract & `incomplete_exit` Cap
- **Problem prevented:** In single-turn headless CLIs (`agy -p`), yielding a turn while a background test or build command is still running terminates the subprocess with exit code `0`, stranding the card in `running`.
- **How it works:**
  - `scripts/worker-sandbox.sh` and `adapters/agy.sh` inject a critical single-session rule instructing the agent never to yield a turn with active background tasks and always to transition the card (`complete`, `handoff`, or `block`) before exiting (preserving line-1 `SESSION_NAME`).
  - If an adapter exits `0` while the card is still `running`, `scripts/worker-health.sh` calls `agent-board incomplete-exit` (`POST /api/tasks/<id>/incomplete-exit`).
  - `board/reliability.py` records `runs.outcome = 'incomplete_exit'` with active background-task count and S9-redacted last output, requeues the card with `claim_context.prior_incomplete_exit` injected into the next retry prompt, and blocks the card after `max_auto_retries` (`2`) with `failure_class = 'incomplete_exit_limit'`.

### B. Token Scope Filtering & HTTP `401`/`403` Worker-Card Quarantine
- **Problem prevented:** A worker whose token lacks permission for a card's lane claiming or repeatedly re-claiming that card across timer ticks.
- **How it works:**
  - `/api/tasks/next` and MCP `board_claim_next` verify every requested role (including wildcard `*`) against the token's authorized lanes and skip out-of-scope pinned cards for bound pull-worker tokens before issuing a lease.
  - If a worker hits HTTP `401` or `403` while executing or updating a card, `scripts/worker-health.sh` records a local `.quarantine_<worker_id>.json` entry and calls `POST /api/tasks/<id>/quarantine` (`worker_card_quarantine` table), moving held build leases to `blocked` (`block_kind = 'auth_blocked'`, `failure_class = 'auth_mismatch'`).
  - Quarantined `(task_id, worker_id)` pairs are skipped on future claims by that worker (while remaining claimable by other authorized workers) and **auto-clear** as soon as the card is moved to an authorized lane or the worker's token scopes are updated.

### C. Capability Preflight (`card.requires ⊆ worker.capabilities`) & Sticky `needs_input`
- **Routing by capability:** Tag cards that need special host features at creation or edit time:

```bash
agent-board add "Export Drive audit report" --role ops-light --requires interactive_oauth,browser_session
agent-board edit t_a1b2c3d4e5 --requires gpu
```

- Only workers advertising a superset of `card.requires` (via `worker-heartbeat`, `enroll`, `worker.json`, or inline `next --capabilities` / MCP `board_claim_next(capabilities=[...])`) can claim the card for build or pair review.
- **Sticky `needs_input_locked`:** Whenever a card blocks with `kind = 'needs_input'`, `tasks.needs_input_locked = 1` prevents headless pull-workers from auto-claiming or calling `unblock` / `unarchive --to ready` (`HTTP 403`) until a human explicitly unblocks it in the Web UI, runs `agent-board unblock`, or posts a human comment when `AGENT_BOARD_AUTO_UNBLOCK_ON_COMMENT=1`.

### D. Pre-Claim Host Disk Gate & Zero-LLM Supervision
- Before polling `/api/tasks/next`, `scripts/worker-health.sh` probes host filesystem space via `os.statvfs`.
- If free space is `< min_free_disk_mb` (`500` MiB) or usage is `> max_disk_used_pct` (`90%`), it runs `pre_claim_cleanup_hook` at most once and re-probes.
- If still breached, the worker skips `/claim` (`0` LLM tokens spent) and reports `degraded_reason = "disk_low"` and `defer_reason = "disk_low"` on its heartbeat, surfacing a `Degraded (Disk Low)` badge in **Workers** and a `worker_disk_low` alert at the top of **Today**.

---

## 3. Useful CLI Commands

```bash
agent-board add "Run browser visual check" --role code --requires browser_session
agent-board worker-heartbeat --worker-id node-1 --harness agy --roles code --capabilities docker,gpu
agent-board quarantine t_a1b2c3d4e5 --worker-id node-1 --http-status 403 --reason "lane mismatch"
agent-board quarantine t_a1b2c3d4e5 --worker-id node-1 --clear
```

---
*Assisted by Google Antigravity (Gemini Carbon (High)) · 2026-12-31 · Ref: GBK-b9830292*
