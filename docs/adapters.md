# Writing a Harness Adapter

`agent-board` is intentionally vendor-agnostic. Any CLI coding agent, autonomous bot, or custom script can act as a worker by dropping an executable shell script into `adapters/<name>.sh` (or setting `custom_cmd` in `worker.json`).

## Environment Variables Provided to Every Adapter

When `scripts/agent-worker.sh` claims a task, it exports:

| Variable | Description |
| :--- | :--- |
| `PROMPT_FILE` | Path to a temporary file containing the rendered task instructions & close-out commands |
| `CARD_ID` | Claimed task ID (e.g., `t_a1b2c3d4e5`) |
| `RUN_ID` | Numeric run ID for the current execution attempt |
| `CARD_ROLE` | Role/lane of the claimed task |
| `CARD_PRIORITY` | Priority (`0`–`5`) |
| `CARD_TIER` | Tier (`silent`, `notify`, or `gate`) |
| `RUN_LOG` | Log file path for this run |
| `BOARD_CLI` | Path to `scripts/agent-board` for closing out the task |
| `CARD_MODEL_TIER` / `EFFECTIVE_MODEL_TIER` | Card's configured `model_tier` (`auto`, `fast`, `standard`, `deep`) and resolved tier (`fast`, `standard`, `deep`) |
| `CARD_THINKING_LEVEL` / `EFFECTIVE_THINKING_LEVEL` | Card's configured `thinking_level` (`auto`, `low`, `medium`, `high`) and resolved effort (`low`, `medium`, `high`) |
| `CARD_PARENT_ID` / `CARD_BRANCH` / `CARD_WORK_DIR` | Parent swarm task ID, git branch name, and active worktree directory when `--worktree` is enabled |
| `SESSION_NAME` / `SESSION_DIR_SLUG` | Readable §18 plain-text session name (S9-sanitized) and safe single-segment working folder basename |

## Readable Session Names (§18)

`scripts/agent-worker.sh` builds `SESSION_NAME` (via `board/sessions.py` and `scripts/adapter-session.sh`) for every claimed run and persists it to `runs.session_name`:

- **Standard (one run per card):** `<card_id> · <first 40 chars of title> · <worker_id> · <lane>`
- **Child card (`parent_id` present):** `<parent_id> › <card_id> · <short title> · <worker_id>`
- **Standing long-lived session (`WORKER_SESSION_MODE=standing`):** `<worker_id> · <lane> · standing` (plus ` · <card_id>` while active)

Plain text only (S9): URLs, markdown links, email addresses, tokens/secrets, ANSI codes, and control characters are stripped before storage or invocation.

**Adapter delivery (`scripts/adapter-session.sh`):**

- **Native CLI flag:** `adapters/claude.sh` passes `--name "$SESSION_NAME"` by default (Claude Code `-n, --name <name>`). Override any harness with `<HARNESS>_SESSION_NAME_FLAG` (e.g., `AGY_SESSION_NAME_FLAG=--title`, or `CLAUDE_SESSION_NAME_FLAG=none` to force fallback mode).
- **Fallback mode** (`agy`, `codex`, `aider`, `opencode`, `grok`, `muse`, `custom`, or when `<HARNESS>_SESSION_NAME_FLAG=none`): prepends `SESSION_NAME` as line 1 of the prompt and runs inside a temporary symlinked working directory named `SESSION_DIR_SLUG` (cleaned up on exit via `rm -f`, never touching target repository files).

**API & CLI:** `runs.session_name` is included in `GET /api/tasks/<id>`, `GET /api/tasks/<id>/runs`, `GET /api/runs/<id>`, and `agent-board show` / `agent-board run-show`. Active runs can update their name via `POST /api/tasks/<id>/heartbeat`, `PATCH /api/tasks/<id>/runs/<run_id>`, `PATCH /api/runs/<run_id>`, or `agent-board run-session`.

## Built-in Harnesses & Adapters

`agent-board` includes built-in harness definitions (seeded in SQLite `harnesses`) and shell adapters in `adapters/`:

- **CLI pull-workers:** `claude` (`adapters/claude.sh`), `agy` (`adapters/agy.sh`), `codex` (`adapters/codex.sh`), `aider` (`adapters/aider.sh`), `opencode` (`adapters/opencode.sh`), `grok` (`adapters/grok.sh`), `muse` (`adapters/muse.sh`), `openclaw` (`adapters/custom.sh` with `openclaw`), `hermes` (`adapters/custom.sh` with `hermes`), and `custom` (`adapters/custom.sh`).
- **GUI / IDE MCP agents:** `claude-gui`, `cursor`, `windsurf`, `cline`, `copilot-ide`, `agy-ide` (Antigravity desktop App, `agy --hub` browser workspace on `localhost:4400`, and `agy agentview` persistent split-terminal cockpit), and `t3-code` (T3 Code GUI/orchestrator via local stdio or Streamable HTTP `/mcp`).
- **Cloud / hosted MCP agents:** `claude-duet`, `devin`, `codex-web`, `copilot-cloud`, and `grokbot` (Grok Bot cloud VM connecting over HTTPS `/mcp` with a scoped Bearer token).

## Model Tiers (`*_MODEL_{FAST,STANDARD,DEEP}`) & Thinking Effort

When a task (or schedule) specifies `model_tier` (`fast`, `standard`, `deep`, or `auto` resolved from priority/trust tier) and `thinking_level` (`low`, `medium`, `high`, or `auto`), `scripts/agent-worker.sh` exports `EFFECTIVE_MODEL_TIER` and `EFFECTIVE_THINKING_LEVEL`.

The built-in CLI adapters (`agy.sh`, `claude.sh`, `codex.sh`, `aider.sh`, `opencode.sh`, `grok.sh`) resolve the `--model` flag automatically in this order:
1. Explicit adapter override (e.g., `CLAUDE_MODEL`, `AGY_MODEL`, `CODEX_MODEL`, `AIDER_MODEL`, `OPENCODE_MODEL`, `GROK_MODEL`).
2. Tier-specific env vars matching `EFFECTIVE_MODEL_TIER`:
   - `CLAUDE_MODEL_FAST`, `CLAUDE_MODEL_STANDARD`, `CLAUDE_MODEL_DEEP`
   - `AGY_MODEL_FAST`, `AGY_MODEL_STANDARD`, `AGY_MODEL_DEEP`
   - `CODEX_MODEL_FAST`, `CODEX_MODEL_STANDARD`, `CODEX_MODEL_DEEP`
   - `AIDER_MODEL_FAST`, `AIDER_MODEL_STANDARD`, `AIDER_MODEL_DEEP`
   - `OPENCODE_MODEL_FAST`, `OPENCODE_MODEL_STANDARD`, `OPENCODE_MODEL_DEEP`
   - `GROK_MODEL_FAST`, `GROK_MODEL_STANDARD`, `GROK_MODEL_DEEP`

## Execution Timeouts (All 8 Adapters)

All 8 built-in adapters (`agy.sh`, `grok.sh`, `claude.sh`, `codex.sh`, `aider.sh`, `opencode.sh`, `muse.sh`, `custom.sh`) wrap execution via `scripts/adapter-timeout.sh` so a hung CLI prompt never holds a lease forever:

- **Precedence:** `<ADAPTER_UPPER>_TIMEOUT_SEC` (e.g., `CLAUDE_TIMEOUT_SEC`, `AGY_TIMEOUT_SEC`) → `ADAPTER_TIMEOUT_SEC` (or `"adapter_timeout_sec"` in `worker.json`) → default `1500`s. Set `0` to disable; empty strings fall through; invalid non-empty values log a warning and fall back to `1500`s.
- **Signals & exit codes:** Runs inside an isolated process-group supervisor (Python 3 stdlib `start_new_session=True` + `os.killpg`, falling back to `timeout -s TERM -k <grace> <sec>` / `gtimeout` if Python 3 is unavailable). On expiry, sends `SIGTERM` to the entire process group and escalates to `SIGKILL` on the entire process group after `ADAPTER_KILL_AFTER_SEC` (default `30`s, must be `> 0`) if the command or any descendant survives. Normal and escalated timeouts exit **`124`**; early `SIGKILL`/OOM kills remain `137`.
- `adapters/agy.sh` never retries on exit `124`, `137`, or `143`, even if prior output mentioned unsupported flags.

`adapters/agy.sh` and `adapters/grok.sh` also map `EFFECTIVE_THINKING_LEVEL` / `CARD_THINKING_LEVEL` (`low`, `medium`, `high`) to `--effort` (or `$GROK_EFFORT_FLAG`) when `*_EFFORT` is `auto` or unset. In `adapters/agy.sh`:

- `CARD_THINKING_LEVEL` only appends `--effort` when an explicit model is configured or `AGY_ALLOW_EFFORT=1`; if the CLI rejects `--effort` (older/unsupported model builds), `agy.sh` automatically retries once without `--effort`.
- Optional `AGY_SERVER_MODE` controls interaction with the persistent Antigravity CLI server (`agy server` / `agy agentview`, CLI v1.6.1+):
  - `auto` (default, unset): passes no server flag (backwards-compatible).
  - `isolated`: passes `--no-server` so unattended pull-workers stay separate from your interactive `agy agentview` session list.
  - `shared`: opt-in `--server` so engineers can watch live runs inside `agy agentview` when supported.
  - If the installed `agy` build rejects `--no-server`/`--server` (unknown, unsupported, or incompatible with `-p`), `agy.sh` logs a warning and retries cleanly without the flag.

### Three Antigravity Modes (Google AI Pro / Ultra)

Antigravity CLI v1.6.1+/v1.6.2+ separates headless worker runs from interactive cockpits (`--hub` is incompatible with `-p`, `--effort`, and `--server`/`--no-server`):

- **Background pull-worker (`agy-headless` via `adapters/agy.sh`):** Claims ready cards unattended, works in isolated `--worktree` branches, and posts handoffs back to `agent-board`.
- **Browser workspace (`agy --hub`):** Serves Antigravity's visual workspace at `http://localhost:4400` on headless Linux/WSL for side-by-side diff review (connect remotely via `ssh -L 4400:localhost:4400 <host>` or `--remote-control`) paired with local `agent-board-mcp`.
- **Persistent split-terminal cockpit (`agy agentview` + `agy server`):** Run `agy agentview --needs-you` to triage parallel sessions across repos (survives `/detach` and SSH drops) or `agy agentview --remote-agent` to monitor cloud runs, paired with local `agent-board-mcp`.

Run `agent-board doctor` to verify your installed `agy` version (`>= 1.6.1` for `agentview`, `>= 1.6.2` for `--hub`).

## Per-Card Git Worktree Isolation (`--worktree`)

Pass `--worktree` to `scripts/agent-worker.sh` (or set `"worktree": true` in `~/.config/agent-board/worker.json` or `WORKER_USE_WORKTREE=1`) to run each claimed card inside its own git worktree (`scripts/worker-worktree.sh`):

- Creates a worktree under `WORKER_WORKTREE_ROOT` (or `<repo_dir>.worktrees/<worker_id>-<card_id>`, configurable via `worktree_root` in `worker.json`) on `CARD_BRANCH` (default `ab/<card_id>`), updates the card's `branch` field, and `cd`s into `CARD_WORK_DIR` before invoking the adapter.
- On teardown, worktrees with uncommitted changes or unpushed commits are preserved automatically so parallel agents never clobber each other's work; clean, unmodified worktrees are pruned.

## Example: Adding an Adapter for Aider or OpenCode

Create `adapters/aider.sh` and `chmod +x adapters/aider.sh`:

```bash
#!/usr/bin/env bash
set -euo pipefail

PROMPT="$(cat "$PROMPT_FILE")"
aider --message "$PROMPT" --yes-always 2>&1 | tee -a "$RUN_LOG"
```

Then configure your worker with `--harness aider` (or `"harness": "aider"` in `~/.config/agent-board/worker.json`).

## Example: Per-Role Repo Prompts

To add project-specific guardrails (like test commands, branch naming, or forbidden directories) without modifying `agent-worker.sh`, place a Markdown file inside your target repository at:

```text
.agent-board/prompts/<role>.md
```

When `repo_dir` is set in `worker.json`, `agent-worker.sh` automatically appends `.agent-board/prompts/<role>.md` to `PROMPT_FILE`.

---

Created by **JLC** ([johnnylehane.com](https://johnnylehane.com))
