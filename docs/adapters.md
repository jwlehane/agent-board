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

<!-- Provenance: Created with Google Antigravity Assistant | Origin host: jlc-googlebook | Updated: 2026-12-06T20:25:00Z | Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612 -->
