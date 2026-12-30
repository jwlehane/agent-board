# AGENTS.md — Working in `agent-board`

Instructions for any coding agent or human contributor working in this repository.

## Core Design Rules (Non-Negotiable)

1. **Zero third-party runtime dependencies.** Everything in `board/` runs on the Python 3.10+ standard library only (SQLite, `http.server`, `urllib`, `hmac`, `socket`). Do not add `pip` runtime dependencies.
2. **Public-repo hygiene.** This repository is public. Never commit personal hostnames, private Tailscale/LAN IPs, real user emails, API keys, bearer tokens (`abt_*`, `abw_*`, `abo_*`, `abr_*`), or local workspace paths.
3. **Human approval boundary.** Only human approver tokens (`abt_*`) can approve `gate`-tier cards. Agents cannot approve their own work; `pair`-tier cards require a different agent to review.
4. **CWD-safe CLI.** `scripts/agent-board` strips `""` and the caller's working directory from `sys.path` before running `board.cli`, so running from another repository that also has a `board/` package never shadows `agent-board`.
5. **Shell scripts must pass `bash -n`.** Adapters and worker scripts close inherited `flock` file descriptors (`200>&-`) so long-lived children never wedge single-instance locks.

## Test & Verification Commands

```bash
bash -n scripts/*.sh adapters/*.sh
pytest -q
```

## Module Layout & File-Size Budgets

See `LINT_BUDGET.md` for current line counts and refactor ceilings.

| Path | Role |
|---|---|
| `board/store.py` | SQLite task store, claiming, lanes, reviews, workers, stale sweep |
| `board/server.py` | HTTP REST API, OAuth 2.1 + PKCE, static UI |
| `board/cli.py` | CLI client (local SQLite or remote HTTP) |
| `board/discovery.py` | LAN UDP beacon, Tailscale & multi-port discovery, enrollment |
| `board/today.py` | Ranked owner decision queue (`health`, `approval`, `decision`, `input`, `uncovered`, `stale`) |
| `board/webhooks.py` | Non-blocking HMAC-signed outbound lifecycle webhooks |
| `board/web/index.html` | Zero-build SPA UI |
| `scripts/agent-worker.sh` | Fault-tolerant pull-worker loop with dead-man's switch |
| `adapters/*.sh` | Per-harness CLI runners (`agy`, `claude`, `codex`, `aider`, `opencode`, `muse`, `custom`) |

## Key Invariants

- Direct `assigned_worker` claims cross lane boundaries in `claim_next()` so reassigned cards are never stranded.
- Creating an unapproved `gate`-tier task emits `task.gate_pending` so webhook listeners can notify immediately.
- `sweep_stale_tasks()` skips `[PINNED]` cards and marks expired cards `block_kind='stale'` (never `needs_input`).
- All 8 `adapters/*.sh` (via `scripts/adapter-timeout.sh`) run under a bounded `timeout` (default `1500s`, exit code `124`; `0` disables) below typical systemd `TimeoutSec=1800` so the heartbeat loop never extends leases forever and the dead-man's switch records diagnostics reliably.
- Pull-based worker runs drain up to `WORKER_MAX_CARDS_PER_RUN` (default `1` for backwards compatibility; set `max_cards_per_run` in `worker.json` e.g. `3` to drain backlogs) while re-checking RAM, admission, and remote pause between cards.
