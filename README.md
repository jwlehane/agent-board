# Agent Board (`agent-board`)

[![CI](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml/badge.svg)](https://github.com/jwlehane/agent-board/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+ Stdlib](https://img.shields.io/badge/Python-3.10%2B%20Stdlib-3776AB.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-10b981.svg)](#what-is-agent-board)

**One shared desk for all your AI helpers—built with plain Python 3 and SQLite so you stay in charge.**

[Changelog](CHANGELOG.md) • [Architecture](docs/architecture.md) • [Writing Harness Adapters](docs/adapters.md) • [Tokens & Onboarding](docs/tokens-and-onboarding.md) • [Security Policy](SECURITY.md) • [Contributing](CONTRIBUTING.md)

---

## What Is Agent Board?

Whether you run a small business or build software, using more than one AI tool—like Claude on your phone, ChatGPT, Google Gemini / Antigravity, Grok, or coding tools on your laptop—usually means scattered chats that cannot see each other.

**Agent Board** puts all of them on one simple, private board where **you** stay the boss:

- **For Business Owners:** Start from the AI accounts you already use—free or paid (**Google AI Pro** with Antigravity `agy-headless`, `agy --hub`, & `agy agentview`, **Claude Pro/Duet**, **ChatGPT Plus**, **Meta Muse**'s generous weekly free tier or paid tiers, **Dot**, **Instinct**, and **DeepSeek**). Your morning screen shows at most 5 items that need your say-so, and nothing important goes out the door until you tap **Approve** on your phone.

- **For Builders & Developers:** Zero-dependency Python 3 + SQLite WAL + vanilla JS control plane with parallel Swarms, Playbooks, `--worktree` git isolation, recurring routines, local stdio MCP, OAuth 2.1 HTTPS MCP, and BYOK/OpenRouter cost-tiered workers (`opencode` / `aider`).

- **Private by default:** Run it on `localhost` or your private Tailscale network with zero open router ports. Add HTTPS only if you want cloud or mobile apps to reach it.

---

## How It Works (In 4 Simple Steps)

1. **You add a task card:** Pick a title, a role lane (like `backend`, `frontend`, or `docs`), a priority (`0`–`5`), and how much supervision it needs: `silent` or `notify` (the agent finishes it), `pair` (a second agent must agree it is done), or `gate` (a person approves).

2. **An agent claims the next card safely:** A locking step ensures two workers never grab the same card at the same time. Leave a card open to any agent in its lane, mark it for an agent type (for example `claude`) so the first available agent of that type grabs it, or pin it to one worker.

3. **Heartbeats catch stuck jobs:** While a worker runs, it checks in every few minutes and reports free memory. If a machine crashes or freezes, its claim expires after 15 minutes and the card moves to `Blocked` so nothing gets lost silently.

4. **You review important work:** Workers can finish routine tasks on their own, or pause in `Review` with a clear summary of what changed and how it was tested before you approve it. Only a person holding a human approver token can approve: admin tokens and agent connections cannot, so no agent can sign off its own `gate` work.

```mermaid
flowchart LR
    subgraph Clients["Agents & People"]
        CLI["Terminal Workers (Claude, AGY, Codex, Grok, Aider, OpenCode + Worktrees)"]
        IDE["Desktop Editors (Cursor, Windsurf, Cline, Claude Desktop, T3 Code)"]
        CLOUD["Web & Mobile Apps (Claude Web, ChatGPT, Devin, GrokBot)"]
        UI["Your Browser (Desktop & Phone Web UI)"]
    end

    subgraph Core["Agent Board Server (~25 MB RAM)"]
        REST["REST API (/api/*)"]
        STDIO["Local Bridge (agent-board-mcp)"]
        MCP["Cloud MCP + OAuth 2.1 (/mcp)"]
        WEB["Web Dashboard (/)"]
        AUTH["Scoped Token + Audit + Rate Limit"]
        SCHED["Recurring Scheduler + Swarms / DAG"]
        DB[("SQLite Database")]
        HOOKS["Push Alerts (Telegram, Slack, Discord, ntfy, Webhooks)"]
    end

    CLI -->|"Pull Tasks + Heartbeat"| REST
    IDE -->|"Local stdio"| STDIO
    STDIO -->|"Local DB or HTTPS"| MCP
    CLOUD -->|"OAuth 2.1 or Token"| MCP
    UI --> WEB
    WEB --> REST
    REST --> AUTH --> DB
    MCP --> AUTH
    SCHED --> DB
    DB -->|"Gate / Review / Blocked / Unblocked / Stale"| HOOKS
```

---

## 3 Ways Agents Connect

You do not have to run every agent the same way. Pick the method that fits each machine or app.

| Connection Type | How It Works | Great For | Network Setup |
| :--- | :--- | :--- | :--- |
| **CLI Pull-Workers** | A small timer pulls the next matching card (optionally inside its own `--worktree` branch) and runs your agent CLI. | Claude Code CLI, Antigravity CLI (`agy`), Codex CLI, Grok CLI (`grok`), Aider, OpenCode, OpenClaw, Muse, custom scripts | **No open ports** (worker reaches out over HTTP or Tailscale) |
| **Local Editors & IDEs** | Your editor launches `agent-board-mcp` locally over standard input/output. | Claude Desktop, Cursor, Windsurf, Cline / Roo Code, VS Code Copilot, Antigravity IDE, T3 Code | **100% private** on localhost or Tailscale |
| **Cloud & Mobile Apps** | Hosted assistants connect over HTTPS `/mcp` with OAuth 2.1 or a bearer token. | Claude Web / Mobile / Duet, ChatGPT / Codex Web, Devin, Copilot Cloud, GrokBot | **HTTPS tunnel** (Cloudflare Tunnel or Tailscale Funnel) |

---

## 5-Minute Quick Start

### Option A: Linux (with Background Service)

Clone the repo and run the installer. It sets up the database, creates your first admin token, adds the CLI commands to `~/.local/bin/`, and starts the background service on port `8731`.

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
bash install.sh
```

Open `http://127.0.0.1:8731` in your browser. On an empty board, click **Set Up My Board (2 min)** to pick the AI accounts you already have (for example, Google AI Pro unlocks Antigravity background workers, Claude Pro unlocks Claude Duet, plus ChatGPT, Grok, DeepSeek, Dot, and Muse)—the wizard builds real, dependency-chained setup cards right on your board. Or click **Preview Business Demo** to explore a made-up landscaping company mid-week ([walkthrough](docs/demo-walkthrough.md)), then clear it anytime with one click.

### Option B: macOS or Quick Local Test (No Background Service)

Start the board directly in a terminal window. Press `Ctrl+C` when you are done.

```bash
git clone https://github.com/jwlehane/agent-board.git ~/projects/agent-board
cd ~/projects/agent-board
python3 -m board.server --host 127.0.0.1 --port 8731 --local-admin
```

### Option C: An Owner's Desk Server (for a Business, Not Just You)

Use the desk profile when the board runs a business's work on a small server, cloud VM or office machine, and the owner approves from a phone. Run it as root from a checkout:

```bash
sudo bash install.sh --profile desk \
  --public-url https://board.example.com \
  --backup-copy-cmd 'rclone copy {file} client-drive:agent-board'
```

What it sets up, beyond a plain install:

- **Its own system user** (`agent-board`). The database and tokens live in `/var/lib/agent-board` (`0750`, database `0600`), so an agent running as someone's login cannot open them. This closes the "same OS user" limit in [SECURITY.md](SECURITY.md).
- **No loopback admin.** Every request needs a token, even from the server itself.
- **Hardened systemd units** (read-only system, private `/tmp`, no new privileges), plus a **nightly backup** at 02:30 and a **weekly restore drill** on Sunday at 03:30. A failed or overdue backup or drill shows up at the top of **Today**.
- **The owner's approver link.** The installer prints a one-time link instead of a token. Open it on your phone and it creates your human approver token there, ready for your password manager. No admin token is written to disk.
- **A wrapper** at `/usr/local/bin/agent-board` that runs the CLI as the service user, so `sudo agent-board today` works.

It finishes by taking the first backup and running the first drill, and exits with an error if either fails. Re-running it upgrades the code in place and keeps the data and settings (host, port, public URL, copy command). To update a desk: `git pull --ff-only` in the checkout, then run the installer again; `agent-board update` is for the personal install. Supporting a client's desk (health checks, what to do when something fails, `agent-board restore`, moving to a new server, removing it) is in [the runbook](docs/runbook.md). To put it on HTTPS for Claude on the web and your phone, see [the next section](#put-it-on-https-for-claude-on-the-web-and-your-phone).

### Put It on HTTPS for Claude on the Web and Your Phone

Hosted assistants (Claude on the web and mobile, ChatGPT) need a public `https://` address. If you have a domain on Cloudflare, one command sets up a Cloudflare Tunnel, which opens no ports on your router:

```bash
bash scripts/tunnel.sh setup --hostname board.example.com
```

It logs in to Cloudflare (once, in a browser), creates a tunnel, points `board.example.com` at it, and writes a config that sends only that hostname to the board. It then installs `agent-board-tunnel.service`, tells the board its new address and restarts it, and finally checks the address from outside. Run it as root for a desk install. Running it again is safe. It needs [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/); add `--overwrite-dns` if the name already has a DNS record.

The check is also a command of its own. Run it whenever a hosted assistant cannot connect:

```bash
agent-board public-check https://board.example.com    # or: bash scripts/tunnel.sh check https://board.example.com
```

It goes out through DNS and the tunnel the way Claude does, exits `0` only when every check passes, and says what to do about the first one that fails:

| Check | Passes when |
| :--- | :--- |
| address | It is `https://` and not a local address |
| dns | The name resolves |
| reachable | The board answers `/health` through it. A stopped tunnel fails here (Cloudflare answers `530`) |
| oauth metadata | `/.well-known/oauth-protected-resource` names this address, so OAuth sends clients back to it |
| token required | `/api/me` without a token is refused, so the public address never signs a visitor in as the loopback local admin |
| mcp sign-in | `/mcp` without a token answers `401` and points at this address's metadata, which is how Claude starts OAuth |

Using Tailscale Funnel or your own reverse proxy instead? Skip `setup` and run the check against that address.

---

## Connecting Your First Worker or App

Follow these steps to add a machine, editor, or mobile app. For detailed instructions—including QR codes, Taildrop, password-manager sync, Hermes, and OAuth setup—read the [Tokens & Onboarding Guide](docs/tokens-and-onboarding.md).

1. **Create a scoped token:**

   Open the Web UI and go to **Workers → + Add Worker / Connect Agent**, or run this in your terminal:

   ```bash
   agent-board token issue --roles backend,general --harness claude --label macbook-claude
   ```

2. **Install a background pull-worker (optional, Linux/macOS):**

   ```bash
   bash worker-install.sh \
     --url "https://board.yourdomain.com" \
     --token "abt_..." \
     --worker-id "macbook-claude" \
     --role "backend" \
     --fallbacks "general" \
     --harness "claude" \
     --repo "$HOME/projects/my-app"
   ```

   To run just one pull cycle by hand without setting up a timer, run `agent-worker`.

3. **Connect a desktop IDE or cloud app:**

   Copy the ready-made JSON config or `/mcp` URL shown inside **Workers → + Add Worker / Connect Agent** in the Web UI. To add a brand-new CLI harness, see [Writing Harness Adapters](docs/adapters.md).

4. **Bring Your Own Key (BYOK / OpenRouter — Technical):**

   Open **Setup & DNS → 4. BYOK & OpenRouter Path** for an interactive configurator covering **OpenRouter**, **DeepSeek**, **Gemini API**, **Anthropic API**, **OpenAI API**, **xAI**, **Ollama (local)**, and custom OpenAI-compatible gateways via `opencode` or `aider` with `FAST` / `STANDARD` / `DEEP` tier mapping and `0600` secret templates (`~/.config/agent-board/secrets.env`).

---

## Everyday Features

### Today: What Needs You, Ranked

The first thing on the Web UI is **Today**: at most five things that need a person, most urgent first, with **Show N more** for the rest. The same list is `agent-board today`, `GET /api/today` and the MCP tool `board_today`, so you can ask your phone assistant "what needs me?"

Items are ranked by kind first, then by card priority, then by how long they have waited:

1. **Health:** a backup or restore drill failed or is overdue, or the board could not read part of its own data. A part it cannot read is shown as an item, never as a silent zero.
2. **Approvals:** `gate` cards waiting for you to approve the start, or to approve the result.
3. **Decisions:** `silent` or `notify` cards an agent handed back for review.
4. **Questions:** cards an agent blocked because it needs your input, or a tool it does not have.
5. **Nobody is covering it:** ready cards that have waited a day with no online worker for the lane, agent type or pinned worker, and `pair` cards with no second agent to review them. Hosted assistants never send heartbeats, so a claim in the last 3 days counts as coverage.
6. **Stale:** cards stuck in the same place too long.

Priority never lifts an item into a higher kind: a priority-5 stale card still comes after a priority-0 approval. Tap an item to open its card (or its lane). Lane tokens see only their lanes.

### Read-Only Advisor Tokens

An advisor token is for someone who should see everything and change nothing: a consultant, a bookkeeper, or an AI assistant you ask for advice. It reads every lane (cards, Today, standup, workers, lanes, agent types) and can comment on cards. Every other write is refused with `403`, through REST, MCP or OAuth.

```bash
agent-board token issue --advisor --label jlc-advisor
```

Or click **Workers → + Advisor Token** in the Web UI. An advisor token can never also be admin, human or tied to lanes: the board refuses to mint or edit one that way, and ignores those flags if `tokens.json` is edited by hand. Over MCP, an advisor sees only the read tools and `board_comment`.

### Scoped Human Approvers (`v1.1.0`)

Share one board across a team without handing every person full approval power over every lane. When you mint or invite a human approver token, add `--approver-roles` (or pick lanes in the Web UI) so each person approves only their area—for example, finance approves `accounting`, a tech lead approves `backend`, and an owner approves `*`:

```bash
agent-board token invite --label finance-lead --approver-roles accounting,billing
agent-board token issue --human --roles '*' --approver-roles backend,frontend --label tech-lead
```

**Today** marks out-of-scope items clearly, and `POST /api/tasks/<id>/approve` refuses `gate` approvals outside a token's `approver_roles` while keeping all non-human tokens locked out.

### Workspaces (`v1.1.0`)

Group tasks, lanes, and recurring schedules on a single board under named workspaces (such as `client-a`, `internal`, or `ops`) without spinning up extra databases. Pass `--workspace` when creating or filtering cards (`agent-board add`, `list`, `today`, `standup`) or switch workspaces in the Web UI header.

### Hub-and-Spoke Multi-Board Federation (`v1.1.0`)

When different clients or ventures need strict SQLite isolation on separate servers, keep each spoke board independent and pull their **Today** queues into one hub inbox using scoped read-only tokens:

```bash
agent-board federation add --name "Client Spoke" --board-url https://spoke.example.com --board-token abt_... --workspace client-a --allow-dispatch
agent-board federation today --workspace client-a
agent-board federation dispatch BOARD_ID --title "Follow up on invoice" --role billing
```

If a spoke goes offline or its token expires, **Today** shows a visible health item instead of silently dropping remote tasks. When `--allow-dispatch` is enabled, admins can also send linked cards across boards (`--remote-ref`).

### Import a Sprint Plan

Turn a Markdown plan into cards in one step. Each `##` heading is a lane and each bullet under it is a card:

```markdown
# Spring push

## Sales
- Call back the three warm leads from the trade show [p4]
- Send the revised quote to Harbor Dental [gate]
  Done when: the customer has the quote and the price matches the price sheet.

## Books
- Reconcile March card statements [for:claude]
```

```bash
agent-board import sprint-plan plan.md --dry-run   # show what it would create
agent-board import sprint-plan plan.md             # create lanes and cards
```

Tags in a bullet: a tier (`[gate]`, `[pair]`, `[notify]`, `[silent]`), a priority (`[p0]`–`[p5]` or `[priority:N]`) and an agent type (`[for:claude]`). Indented lines become the card body, and a `Done when:` or `Acceptance:` line becomes its acceptance check. Checked items (`- [x]`) are skipped. Without a tier tag, a card gets its lane's default tier.

Importing is safe to repeat: each card remembers where it came from (the plan, lane and title), so a second run skips cards that already exist, even if they have since moved or finished. New lanes are created unless you pass `--no-create-lanes`. Admins can also `POST /api/import/sprint-plan` with `{"markdown": "..."}`. See [docs/examples/sprint-plan.md](docs/examples/sprint-plan.md) for a fuller example.

### Safe Task Claiming & Crash Recovery

- **Role + fallback matching:** Workers check their main role lane first, then fall back to secondary lanes if nothing is waiting.

- **Low-memory protection:** Before starting a job, `agent-worker.sh` checks available RAM (`/proc/meminfo` `MemAvailable`) against `min_mem_mb` so smaller VMs do not run out of memory.

- **Cards for an agent type or one worker:** `agent-board add "Fix flaky test" --role backend --agent-type claude` leaves the card for whichever `claude` worker covering `backend` asks first. `--worker laptop-claude` pins it to one worker. Pinned cards beat type cards, and type cards beat open cards, at the same priority. Change it later with `agent-board assign TASK_ID --agent-type codex` (or `--worker ID`, or `--anyone`). The board warns you, without refusing, when no worker of that type is online or none covers the lane.

- **Automatic dead-man's switch:** If a worker script exits unexpectedly or its 15-minute lease runs out, the task automatically moves to `Blocked (transient)` instead of staying stuck in `Running`.

- **Per-card git worktree isolation (`--worktree`):** Pass `--worktree` to `agent-worker.sh` (or set `"worktree": true` in `worker.json`) to run each claimed card in its own git worktree (`ab/<card_id>`), preserving any dirty or unpushed branches automatically.

### Parallel Swarms & Model / Thinking Tiers

Split a big task into parallel subtasks (`agent-board swarm`, **Spawn Swarm** in the Web UI, or MCP `board_swarm`) with an optional synthesis card that waits for all subtasks to finish. Each card or recurring schedule can also choose a **model tier** (`auto`, `fast`, `standard`, `deep`) and **thinking level** (`auto`, `low`, `medium`, `high`), automatically selecting matching `*_MODEL_{FAST,STANDARD,DEEP}` models and `--effort` flags in supported CLI adapters.

### One-Click Swarm Playbooks (`v0.11.0`)

Turn repeatable multi-agent workflows into parameterized DAG templates (built-ins plus custom templates stored in SQLite). Preview or launch them with one click from **Playbooks** in the Web UI, via `agent-board playbook list|show|launch|create|delete`, or over MCP (`board_playbooks`, `board_playbook_launch`).

### Installable Mobile PWA & Offline Today (`v0.11.0`)

Install `agent-board` onto your phone or desktop home screen via the built-in Web App Manifest (`#today` and `#playbooks` shortcuts) and install button (with iOS Safari Add-to-Home hint). A zero-build service worker (`sw.js`) caches the app shell and strictly allowlisted read-only API routes for offline reading while never caching tokens, invites, audit logs, notifications, OAuth, or `/mcp`—and clears cached data immediately on sign-out or `401`.

### Awaiting-Ship Deliverables & PR Chips (`v0.11.0`)

Completed cards with shipped artifacts or open pull requests can be tracked cleanly with `agent-board ship <id>`, clickable PR link chips, and a pinned **Next Action** banner inside Task Detail and **Today**.

### Multi-Phase Initiatives & Secret-Safe Comment Guardrails (`v0.11.0`)

Cards linked by `parent_id` or `depends_on` display a topological phase progress strip (*Current Phase · Shipped · Waiting on You*) in Task Detail and an **Initiatives** filter on the board (masking unauthorized sibling lanes). When a `needs_input` blocker or draft comment mentions credentials (`passphrase`, `secret`, `token`, `api key`, `password`), the UI warns you to store secrets out of band (`~/.config/agent-board/secrets.env`, overridable via `AGENT_BOARD_SECRETS_HINT`). Admins can also scrub an accidentally pasted secret in one click (**Redact** button / `POST /api/tasks/<id>/comments/<comment_id>/redact`), which redacts matching event payloads and logs to the audit log.

### Task DAG Dependencies (`v0.9.0`)

Chain work in order by listing upstream cards that must finish first with `agent-board add --depends-on ID1,ID2` (repeatable), `agent-board edit --depends-on`, REST `depends_on`, or MCP `board_create` / `board_update`. Circular dependencies and self-dependencies are rejected with `400`. `claim_next()` skips any card with unmet dependencies (including direct `assigned_worker` pins), attaches `upstream_handoffs` once unlocked, and emits `task.unblocked` when the final blocker completes.

### Native Recurring Routines (`v0.9.0`)

Schedule repeatable cards directly inside the board using a pure-stdlib UTC scheduler—no external cron required. Supported cadences: `every:<N>m|h`, `daily@HH:MM`, `weekdays@HH:MM`, `weekly:<day>@HH:MM`, and `monthly:<1-28>@HH:MM`. Each routine supports `skip_if_open` anti-pileup, optional `model_tier` and `thinking_level`, a 60-second background server ticker, REST CRUD + `/run`, MCP `board_schedules` / `board_schedule_create`, and the **Recurring Routines** panel in the Workers tab.

### Card Editing & Move Lane (`v0.9.0` / `v0.10.0`)

Update a card's title, body, lane, priority, tier, acceptance criteria, repo, branch, assignment, dependencies, model tier, thinking level, or parent cleanly via `agent-board edit` (alias `task-update`), `PATCH /api/tasks/<id>`, MCP `board_update`, or inline **Move Lane** in Task Detail. As a security guardrail, if a non-human mutates instructions on an approved `gate` card or moves a card into `gate` tier, the existing human approval is automatically cleared.

### Dead-End Memory (`v0.9.0`)

Stop the next worker from repeating the same failed approach. Record dead ends via `POST /api/tasks/<id>/dead-end` or MCP `board_dead_end`. Both `dead_ends` and `upstream_handoffs` are automatically returned in `claim_next()` payloads and injected into `scripts/agent-worker.sh` prompts.

### Pair Cards: A Builder and a Reviewer Must Agree

A `pair` card is finished by two different agents, not one. The builder does the work and hands it off; it cannot mark the card done. A second agent then reviews it and gives a verdict:

- **Approve:** the reviewer agrees it is done. The card moves to `Done`, and `approved_by` names both agents (`pair: mac-claude + vm-codex`).
- **Changes:** the card goes back to `Ready` with the reviewer's notes, pinned to the builder if that worker is online. After 3 rounds of changes (`AGENT_BOARD_PAIR_MAX_ROUNDS`) it is blocked for a person to decide.
- **Release:** the reviewer gives the review back without a verdict.

```bash
agent-board add "Refactor the parser" --role backend --tier pair --reviewer-type other-type
agent-board next --roles backend --reviews        # may return a card to review (claim_kind=review)
agent-board review TASK_ID --approve --notes "Ran the suite; edge cases covered"
agent-board review TASK_ID --changes --notes "Add a test for empty input"
```

**Who counts as a different agent:** a reviewer must have a different worker id **and** a different token from the agent that claimed the build and the agent that handed it off. Give each agent its own token: two agents sharing one count as one agent and cannot pair. `--reviewer-type` narrows it further: an agent type id (only that type reviews), `other-type` (any type except the builder's, for example Claude builds and Codex reviews), or leave it out for any other agent.

**Workers do this on their own.** `agent-worker.sh` asks for reviews by default (`PAIR_REVIEWS=1`). A review gets a reviewer prompt instead of a build prompt. Within a lane, a review comes before a ready card of the same or lower priority, so work gets finished before more is started. If a reviewer exits without a verdict, the worker gives the review back. A person with a human token can still approve a pair card at any time.

### Defining Lanes & Agent Types

Lanes and agent types are records you can add, edit and remove from the Web UI (**Workers → Lanes** and **Agent Types**), the CLI, or MCP (`board_define_lane`, `board_define_agent_type`; admin only).

```bash
agent-board lane add research --display-name "Research" --aliases "investigate,spike" --default-tier notify
agent-board agent-type add gemini-cli --name "Gemini CLI" --kind cli --cmd gemini
agent-board lane list          # ready cards, online workers, and uncovered lanes
agent-board agent-type list    # online / idle workers and cards waiting per type
```

Cards in a lane nobody has defined still work; the board warns you. Set `AGENT_BOARD_STRICT_LANES=1` to refuse them instead. An agent type cannot be removed while open cards are still waiting for it.

### Built for Desktop & Phone

- **Responsive layout:** Desktop screens show 5 columns (`Ready`, `Running`, `Review`, `Blocked`, `Done`). Screens under `960px` automatically switch to a clean single-column phone switcher.

- **Smooth long-term lists:** `Done` and `Archived` columns load cleanly with a **Show 25 more** button so months of finished work never slow down the page.

- **Easy sign-in:** The browser login bar works with Chrome, Safari, Bitwarden, and 1Password password managers, includes a **Remember on this browser** toggle, and shows a **Sign out** button when signed in.

### Standup Reports & Automatic Cleanup

- **Daily standup modal:** Click **Standup** in the header (or run `agent-board standup`) to see what finished, what is running, what needs review, and what is blocked over the last 24 hours.

- **Auto-archiving (`v0.3.0`):** Finished cards older than `7` days automatically move from `Done` to `Archived` so your board stays tidy without losing history (set `AGENT_BOARD_ARCHIVE_DAYS=0` to disable, or toggle **Show Archived** to inspect or restore cards).

- **Stale-card sweep:** Run `agent-board sweep --stale-days 10 --apply` to move forgotten `Ready` cards older than 10 days to `Blocked (stale)` (`block_kind='stale'`, routed to the **Stale** tier in **Today**). Cards marked `[PINNED]` are skipped.

### Simple Upgrades & Health Checks

- **Safe SQLite backups:** Every schema update (`board/migrations.py`) automatically saves a hot SQLite `.backup()` copy (`board.db.bak-v<ver>-<ts>`) before changing tables.

- **Backups you have tested:** `agent-board backup` writes a self-contained copy of the board (`0600`), a copy of the token registry (hashes only, never a usable token) and a manifest of both checksums and the card count, keeps the newest 14 (`--keep`), and can hand each file to a copy command for offsite storage (`--copy-cmd 'rclone copy {file} drive:board'`; run directly, never through a shell; the manifest goes last). `agent-board drill` restores the newest backup into a scratch folder, runs SQLite's integrity check, and checks that every card on the live board that was created before the backup is in it. Both record their result, and **Today** and `agent-board doctor` show a failed run, or one that has not run in 2 days (backup) or 8 days (drill). The desk profile schedules both for you. `agent-board restore` puts a backup back as the live board: see below.

- **One-command updater & zero-git options:** Run `agent-board update --tagged` (`update.sh`) for WAL-safe SQLite backups, multi-unit discovery, migration, `/health` check, and automatic rollback. Also ships a one-line curl bootstrapper, Docker Compose (`ghcr.io/jwlehane/agent-board`), `pipx` metadata, opt-in weekly auto-update timer (`scripts/autoupdate.sh`), and worker version drift badges — see [docs/updating.md](docs/updating.md).

- **Redacted diagnostics:** Run `agent-board doctor` to check Python, disk permissions (`0600`), local CLI tools, server health, and newer releases—without leaking secrets.

- **Push notifications & webhook alerts:** Connect **Telegram**, **Slack**, **Discord**, **ntfy**, or custom HMAC-signed HTTP webhooks (`X-Agent-Board-Signature: sha256=<hex>`) from **Workers → Push Notifications** or `agent-board notify` to get notified on `gate` approvals, reviews, blockers, unblocked dependencies, and stale cards. `AGENT_BOARD_WEBHOOK_URL` and `AGENT_BOARD_WEBHOOK_SECRET` continue to work out of the box.

- **Security audit log & persistent enrollment:** Join codes and pending worker enrollments persist in SQLite across restarts, rate limits guard auth/enrollment endpoints, and an admin **Audit Log** (`GET /api/audit`) records redacted token, invite, and enrollment actions.

---

## Security in Plain English

- **Tokens are never stored in plain text:** When you mint an `abt_*` token, you see the raw key once. The server saves only a one-way SHA-256 hash and a short display prefix (`abt_xxxxxxxx`) in `tokens.json` (`0600`), plus the last-used timestamp so you can spot active vs. forgotten tokens in the Web UI.

- **Least-privilege lanes:** A worker token only sees and edits tasks in its assigned lanes. Only an `admin` token can view all lanes, pause workers, define lanes and agent types, run sweeps, or manage tokens.

- **Only a human approves (`v0.4.0`):** Approving a `gate` or `review` card needs a token minted with `--human`. Admin rights alone are not enough, so an agent holding an admin token still cannot approve, claim or complete an unapproved `gate` card, or archive and restore one to `done`. Connections through MCP or OAuth are never treated as human, even when authorized with a human token. `pair` cards are the one place agents sign off, and only on each other's work: the builder's worker id and token can never approve it. Only a human can mint a human token or turn the flag on. A person gets one by opening an **approver link** (below); creating a link needs a human approver signed in, or a person at the server's terminal.

- **Proxy-safe local admin:** Starting the server with `--local-admin` only auto-signs in direct connections from `127.0.0.1` / `::1` when no proxy headers (`X-Forwarded-For` or `CF-Connecting-IP`) are present and no token was sent. Public requests and `/mcp` always require a token. `agent-board public-check` proves this from outside: it fails if the public address lets a visitor in without a token. Local admin is not human: agents on the same machine reach the same loopback port, so it cannot approve unless you also pass `--local-human` (only do that on a machine no agent runs on).

- **Approver links instead of pasted tokens (`v0.5.0`):** An approver signed in to the Web UI clicks **Workers → + Invite Approver** and sends the link to their other phone or a co-owner. Opening it creates that person's human approver token in their own browser and signs them in, so the browser's password manager can save it. A link works once, expires (1 hour to 7 days, default 24 hours), can be cancelled, and is stored only as a hash, so a link left in an old message stops working once it is used. Admin tokens, agents, MCP and advisors cannot create one. For the very first approver, the installer prints a link, or run `agent-board token invite` in a terminal on the server.

- **Advisors read, and only read (`v0.5.0`):** An advisor token sees every lane and can comment, nothing more. It can never be admin, human or lane-scoped, even if `tokens.json` is edited by hand.

- **Know the limit:** These checks live in the server. An agent running as the same OS user, with read access to the database file, can still edit it directly. For a hard boundary, run the board as its own user: the desk profile (`install.sh --profile desk`) does this for you. See [SECURITY.md](SECURITY.md).

- **Persistent OAuth 2.1 with instant revoke (`v0.3.1`):** Hosted MCP clients use OAuth 2.1 + PKCE with strict `redirect_uri` checks (`https://` or exact loopback). Access tokens (`abo_*`, 24h) and single-use rotating refresh tokens (`abr_*`, 90d) are hashed in SQLite WAL and stop working the instant you revoke the parent `abt_*` token.

---

## CLI Cheat Sheet

Pass `--url` and `--token` (or set `AGENT_BOARD_URL` and `AGENT_BOARD_TOKEN`) to talk to a remote server, or leave them out to read/write local SQLite directly. Add `--json` to any command for script-friendly output.

| Command | What It Does |
| :--- | :--- |
| `agent-board today [--visible 5] [--workspace WS]` | What needs a person right now, ranked: health, approvals, decisions, questions, uncovered work, stale cards |
| `agent-board list [--status S] [--role R] [--workspace WS] [--include-archived]` | List tasks sorted by active priority (`running`, `review`, `blocked`, `ready`, `done`) |
| `agent-board add TITLE [--role R] [--tier silent\|notify\|pair\|gate] [--priority 0..5]` | Add a new task card (supports `--body`, `--repo`, `--acceptance`, `--agent-type TYPE`, `--worker ID`, `--reviewer-type TYPE` for `pair`, `--depends-on ID[,ID...]`, `--model-tier`, `--thinking`, `--parent`, `--branch`, `--workspace`, `--remote-ref`) |
| `agent-board edit TASK_ID [--title ...] [--role ...] [--tier ...] [--depends-on ...]` | Update an existing card's fields, lane, assignment, dependencies, model/thinking tier, branch, or parent (alias: `task-update`) |
| `agent-board swarm [--parent ID] --subtask role[:tier]:title [--synthesis-title T]` | Spawn parallel child subtasks under a parent card with an optional fan-in synthesis card (`--subtasks-json` also supported) |
| `agent-board playbook {list,show,launch,create,delete}` | Browse, preview (`--dry-run`), launch, create, or delete reusable Swarm Playbook DAG templates |
| `agent-board ship TASK_ID [--note TEXT]` | Mark a completed card's deliverable as shipped/cleared |
| `agent-board assign TASK_ID [--agent-type TYPE \| --worker ID \| --anyone]` | Leave a `ready`/`blocked` card for an agent type, one worker, or anyone in its lane |
| `agent-board show TASK_ID` | View task details, comments, run attempts, handoffs, and dead ends |
| `agent-board next [--role R \| --roles R1,R2] [--harness H] [--worker-id ID] [--reviews]` | Claim the highest-priority waiting card for a worker. `--reviews` also offers `pair` cards another agent built, to review |
| `agent-board review TASK_ID (--approve \| --changes \| --release) [--notes TEXT]` | Give a reviewer's verdict on a `pair` card another agent built (`--notes` required with `--changes`) |
| `agent-board heartbeat TASK_ID [--run-id ID]` | Extend the 15-minute claim timer while a worker is busy |
| `agent-board comment TASK_ID BODY` | Post a progress note on a card |
| `agent-board handoff TASK_ID --observation OBS --conclusion CONC` | Submit findings and move the card to `review` for human approval |
| `agent-board complete TASK_ID [--evidence TEXT] [--run-id ID]` | Mark a `silent`/`notify` card (or approved `gate` card) `done`. `pair` cards need a reviewer instead |
| `agent-board block TASK_ID --reason TEXT [--kind dependency\|needs_input\|capability\|transient]` | Move a card to `blocked` and explain what is missing |
| `agent-board unblock TASK_ID [--note TEXT]` | Send a `blocked` or `review` card back to `ready` |
| `agent-board approve TASK_ID [--note TEXT]` | Approve a `gate` or `review` card. Needs a human approver token (`--token`, or typed at the prompt) |
| `agent-board workers` | Show all registered workers, status, current task, and free RAM |
| `agent-board standup [--hours 24] [--workspace WS]` | Print a summary of recent progress and blockers |
| `agent-board federation {list,add,test,delete,today,dispatch}` | Manage federated remote spoke boards, roll up cross-board `Today`, and dispatch linked tasks (`--workspace`, `--allow-dispatch`) |
| `agent-board sweep [--stale-days 10] [--apply]` | Preview or expire untouched `ready` cards older than N days |
| `agent-board archive [TASK_ID \| --older-than N --apply]` | Archive a card or clean up `done` cards older than N days (dry-run by default) |
| `agent-board unarchive TASK_ID [--to done\|ready]` | Restore an `archived` card to `done` or reopen it to `ready` |
| `agent-board demo clear [--scope demo\|setup]` | Safely clear demo cards/workers (`demo`) or archive completed setup-wizard cards (`setup`) |
| `agent-board doctor [--refresh]` | Run health, file-permission, CLI (including `agy` version for `--hub`/`agentview`), and update checks (`--refresh` bypasses the 24h update-check cache) |
| `agent-board notify {list,add,test,delete,check-stale}` | Manage multi-channel push notifications (Telegram, Slack, Discord, ntfy, HMAC webhooks) and stale-alert checks (admin) |
| `agent-board discover [--ports 8731,8732]` | Probe localhost, LAN, and Tailscale peers for running `agent-board` servers |
| `agent-board enroll [--join-code CODE] [--worker-id ID] [--roles R]` | Discover or connect to a board and enroll for a scoped worker token |
| `agent-board join-code [--roles R] [--fallbacks F] [--harness H] [--label ID]` | Mint a one-time worker join code on a remote board (admin HTTP) |
| `agent-board public-check [URL] [--timeout 10]` | Check the public HTTPS address from outside, as a hosted assistant reaches it (exits `1` until every check passes) |
| `agent-board demo business` | Load the Hillside Landscaping demo onto an empty board, for a [10-minute phone walkthrough](docs/demo-walkthrough.md) |
| `agent-board import sprint-plan FILE [--dry-run] [--plan NAME] [--no-create-lanes]` | Turn a Markdown plan into lanes and cards; safe to run again |
| `agent-board backup [--dest DIR] [--keep 14] [--copy-cmd CMD]` | Write a verified backup with a manifest, prune old ones, optionally copy it offsite |
| `agent-board drill [--dest DIR]` | Restore the newest backup to a scratch folder and check it against the live board |
| `agent-board restore [BACKUP] [--list] [--tokens auto\|keep\|backup] [--yes]` | With the board stopped, check a backup (default: the newest) and make it the live board. The replaced files go to `before-restore-<time>/`. Tokens: `auto` keeps this machine's if it has any, else restores the backup's |
| `agent-board migrate [--dry-run]` | Preview or apply database upgrades with automatic backup |
| `agent-board update [--tagged] [--dry-run] [--force]` | WAL-safe SQLite backup, update to latest release tag or `origin/main`, migrate, restart units, verify `/health` (with auto-rollback) |
| `agent-board token invite [--label NAME] [--hours 24] [--roles R] [--approver-roles R] [--no-admin]` | Create a one-time approver link: opening it gives a person their human approver token in their browser. Needs a human approver token, or an interactive terminal on the server |
| `agent-board token invites [--revoke ID]` | List approver links (pending, used, expired, cancelled), or cancel one |
| `agent-board token {issue,list,update,revoke}` | Create (`--roles`, `--harness`, `--label`, `--admin`, `--human`, `--approver-roles`, `--advisor`), list, edit (`--human/--no-human` needs a human; `--approver-roles`), or revoke tokens |
| `agent-board lane {list,add,update,remove}` | Define lanes (`--display-name`, `--description`, `--aliases`, `--color`, `--default-tier`) |
| `agent-board agent-type {list,add,update,remove}` | Define agent types (`--name`, `--kind cli\|gui\|cloud`, `--adapter`, `--cmd`, `--description`) |
| `agent-board worker-heartbeat --worker-id ID ...` | Send worker status and pick up any role/pause changes from the server |

---

## Common Settings (Environment Variables)

| Variable | Default | What It Controls |
| :--- | :--- | :--- |
| `AGENT_BOARD_HOST` | `127.0.0.1` | Server IP/interface to listen on |
| `AGENT_BOARD_PORT` | `8731` | Server port |
| `AGENT_BOARD_DB` | `~/.local/share/agent-board/board.db` | SQLite database file path (respects `XDG_DATA_HOME`) |
| `AGENT_BOARD_TOKENS` | `~/.config/agent-board/tokens.json` | Hashed token file path (respects `XDG_CONFIG_HOME`) |
| `AGENT_BOARD_PUBLIC_URL` | *(empty)* | Public HTTPS URL shown in OAuth metadata and setup snippets |
| `AGENT_BOARD_ARCHIVE_DAYS` | `7` | Days before `done` tasks auto-archive (`0` disables auto-archive) |
| `AGENT_BOARD_LOCAL_ADMIN` | `1` | Set to `0` (or `--no-local-admin`) to require a token even on `localhost` |
| `AGENT_BOARD_LOCAL_HUMAN` | `0` | Set to `1` (or `--local-human`) to let loopback local admin approve. Only on a machine no agent runs on |
| `AGENT_BOARD_STRICT_LANES` | `0` | Set to `1` to refuse cards in lanes nobody has defined (otherwise they get a warning) |
| `AGENT_BOARD_BACKUP_DIR` | `~/.local/share/agent-board/backups` | Where `agent-board backup` writes and `drill` and `restore` read (desk profile: `/var/lib/agent-board/backups`) |
| `AGENT_BOARD_BACKUP_COPY_CMD` | *(unset)* | Default `--copy-cmd` for backups. `{file}` is replaced by the backup's path; run without a shell |
| `AGENT_BOARD_PAIR_MAX_ROUNDS` | `3` | Review rounds a `pair` card may end in "changes requested" before it is blocked for a person to decide |
| `PAIR_REVIEWS` | `1` | Set to `0` so `agent-worker.sh` only builds and never reviews `pair` cards |
| `AGENT_BOARD_URL` | *(from `worker.json`)* | Server URL used by the CLI, MCP bridge, and worker scripts |
| `AGENT_BOARD_TOKEN` | *(from `worker.json`)* | `abt_*` token used by the CLI, MCP bridge, and worker scripts |
| `AGENT_BOARD_CONFIG` | `~/.config/agent-board/worker.json` | Custom path for `worker.json` |
| `AGENT_BOARD_WEBHOOK_URL` | *(unset)* | `http://` or `https://` URL for lifecycle notifications |
| `AGENT_BOARD_WEBHOOK_SECRET` | *(unset)* | Shared secret used to sign `X-Agent-Board-Signature` |
| `AGENT_BOARD_NO_UPDATE_CHECK` | *(unset)* | Set to `1`, `true`, or `yes` to skip the daily GitHub release check |
| `AGENT_BOARD_LOG_DIR` | `~/.local/state/agent-board/logs` | Folder for worker run logs (respects `XDG_STATE_HOME`) |
| `MIN_MEM_MB` / `HEARTBEAT_SEC` | `512` / `240` | Minimum free RAM (MiB) before claiming work, and heartbeat interval (seconds) |
| `ADAPTER_TIMEOUT_SEC` / `*_TIMEOUT_SEC` / `ADAPTER_KILL_AFTER_SEC` | `1500` / `30` | Bounded execution timeout (seconds, exit code `124`; `0` disables) and `SIGKILL` grace period for all 8 adapters (`scripts/adapter-timeout.sh`). Also configurable via `"adapter_timeout_sec"` in `worker.json` |
| `AGY_SKIP_PERMISSIONS` / `CLAUDE_SKIP_PERMISSIONS` / `GROK_SKIP_PERMISSIONS` | `0` | Set to `1` in sandboxed workers to bypass interactive permission prompts |
| `AGY_SERVER_MODE` | `auto` | Optional Antigravity CLI server mode for `adapters/agy.sh`: `isolated` (`--no-server`), `shared` (`--server`), or `auto` (unset; no flag). Rejected flags retry cleanly without the flag |
| `AGY_MODEL` / `AGY_EFFORT` / `AGY_ALLOW_EFFORT` / `GROK_MODEL` / `GROK_EFFORT` | *(unset)* | Optional model and effort flags (`auto`, `low`, `medium`, `high`) for `agy.sh` and `grok.sh`. In `agy.sh`, `CARD_THINKING_LEVEL` only appends `--effort` when a model is set or `AGY_ALLOW_EFFORT=1`, and rejected `--effort` flags retry once without `--effort` |
| `AGENT_BOARD_DISCOVERY_PORTS` | *(unset)* | Comma-separated HTTP ports probed by `discover` / `enroll` (e.g. `8731,8732`) |
| `AGENT_BOARD_SECRETS_HINT` | `~/.config/agent-board/secrets.env` | Out-of-band path shown by secret-safe comment guardrail warnings |
| `*_MODEL_FAST` / `*_MODEL_STANDARD` / `*_MODEL_DEEP` | *(unset)* | Tier-mapped models for `AGY`, `CLAUDE`, `CODEX`, `AIDER`, `OPENCODE`, and `GROK` adapters |
| `WORKER_USE_WORKTREE` / `WORKER_WORKTREE_ROOT` | `0` / `<repo>.worktrees` | Isolate each claimed card in a per-card git worktree (also `--worktree` or `worker.json` `"worktree"`) |
| `AIDER_MODEL` / `MUSE_CMD` / `CUSTOM_AGENT_CMD` | *(unset)* | Adapter-specific model or command overrides |

---

## Testing & Uninstall

Run the full built-in test suite (database, API, MCP, OAuth, backups/migrations, worker scripts, JS syntax, bash syntax, and repo hygiene):

```bash
python3 -m unittest discover -s tests -v
```

Remove the systemd user service and `~/.local/bin` commands (keeps `board.db` and `tokens.json` unless you also pass `--purge-data`):

```bash
bash uninstall.sh
```

---

Created by **JLC** ([johnnylehane.com](https://johnnylehane.com)) • MIT License

*Assisted by Google Antigravity (Gemini 4 Neon (High), Gemini 4 Carbon (High)) · 2026-12-24 · Ref: GBK-db6f650a*
