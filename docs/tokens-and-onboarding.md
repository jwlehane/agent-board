# Tokens, Cross-Device Login & Agent Onboarding

`agent-board` authenticates every human operator, CLI pull-worker, IDE bridge, and cloud MCP agent with `abt_*` bearer tokens (plus OAuth 2.1 + PKCE tokens derived from them for cloud connectors). This guide covers token roles, transferring tokens cleanly to mobile or headless devices, per-surface setup, and planned UI/CLI onboarding improvements.

---

## 1. Token Taxonomy & Security Model

| Token Class | Mint Flag(s) | Typical Scope | Storage & Hygiene |
| :--- | :--- | :--- | :--- |
| **Human Approver (`owner`)** | Open an approver link: **Workers → + Invite Approver** in the Web UI (when signed in as an approver), or `agent-board token invite [--approver-roles LANES]` on the server's terminal for the first one. (`token issue --human --admin --roles '*' [--approver-roles LANES]` also works on a terminal.) | Everything an admin can do (or scoped lane approval via `--approver-roles`), plus approving `gate` and `review` cards | A person's password manager only. Never in `worker.json`, an MCP config, or `.env`. The installer offers to mint one and does not save it |
| **Web Admin (`web-admin`)** | `--admin --harness web-ui --label web-admin` | Full board, sweeps, worker, lane and agent-type controls, token management across desktop & mobile browsers. Cannot approve; the UI asks for a human approver token when you click **Approve** | Stored once in your password manager under `board.yourdomain.com` + browser `localStorage` (**Remember on this browser**) |
| **CLI / Automation Admin** | `--admin --harness cli --label <host>-cli` | Host automation scripts, standup digests, scheduled sweeps, CLI administration | Stored locally on the host with `chmod 600` (`~/.config/agent-board/cli.token`) |
| **Advisor (`v0.5.0`)** | `--advisor --label <name>` (or **Workers → + Advisor Token** in the Web UI) | Reads every lane (cards, Today, standup, workers, lanes, agent types) and comments on cards. Nothing else: every other write is `403`. Never admin, human or lane-scoped | Give it to a consultant, bookkeeper or AI assistant you want advice from. Safe in an MCP config: the worst it can do is comment |
| **Scoped Worker / Agent (`abt_*`)** | `--roles <lanes> --harness <harness> --label <id>` | Least-privilege lane access: can only read, claim, comment, hand off, block, or complete tasks matching its granted roles | Placed in `worker.json` (`0600`), IDE `mcp_config.json`, or a bot `.env` file (`0600`) |

### Security Guarantees
- **Hashed Token Registry:** Raw `abt_*` secrets are shown **once** at mint time and never written to the server registry. `tokens.json` (`0600`) stores only SHA-256 digests and non-secret prefixes (`abt_xxxxxxxx`), verified in constant time via `hmac.compare_digest`.
- **Per-Lane Isolation:** Scoped lane tokens cannot inspect other lanes, approve `gate`-tier tasks, pause/reconfigure workers, or mint/revoke tokens.
- **Advisors Only Read (`v0.5.0`):** An advisor token can be paired with no other capability. Over MCP it sees only `board_list`, `board_show`, `board_today`, `board_workers`, `board_lanes` and `board_comment`.
- **One Token per Agent:** `pair` cards tell builder and reviewer apart by token. Two agents sharing a token count as one agent and cannot review each other's work.
- **Human-Only Approval (`v0.4.0` / `v1.1.0`):** Only tokens minted `--human` can approve. A lane-scoped human token (`--roles`) or a token with `--approver-roles` approves only within its allowed lanes (`can_approve_role`), while keeping read/admin visibility independent if needed. MCP and OAuth sessions are never human, even when authorized with a human token, so connect agents with ordinary scoped tokens.
- **Persistent OAuth 2.1 & Cascading Revocation (`v0.3.1`):** Hosted MCP clients (such as Claude Web / Mobile / Duet) exchange the consent flow into SHA-256 hashed `abo_*` access tokens (24h) and single-use rotating `abr_*` refresh tokens (90d) persisted in SQLite WAL (`oauth_clients`, `oauth_tokens`). Revoking the parent `abt_*` token immediately invalidates all downstream OAuth sessions.

---

## 2. Getting a Token onto Another Device (Phone, Tablet, or Second Host)

**For a person's approver token, send an approver link (`v0.5.0`).** Signed in as an approver, open **Workers → + Invite Approver**, name the person or device, optionally set **Approver lanes** (`--approver-roles`), pick how long the link lasts, and tap **Create Link** (on a phone, **Share…** opens the share sheet). They open it, tap **Create My Token**, then **Sign In With It**: the token is created in their own browser and their password manager offers to save it. The link works once, so a copy left in a chat is useless after it is used. Cancel unused links under **Approver links**. From a terminal: `agent-board token invite --label jordan-phone --approver-roles accounting,billing`.

For agent and worker tokens, avoid pasting secrets into unencrypted chat logs or shared clipboards. Choose one of these four methods:

### A. Password Manager Sync (Recommended for Web UI)
The Web UI sign-in bar is a standard `<form>` with `autocomplete="current-password"`:
1. Open `https://board.yourdomain.com` in Chrome (or Firefox/Safari) on your primary workstation.
2. Paste your `web-admin` token into the token field and click **Connect**.
3. Click **Save** when your browser offers to save credentials for `board.yourdomain.com`.
4. Open `https://board.yourdomain.com` on your phone or tablet, tap the token field, autofill from your synced password manager (Google Password Manager, iCloud Keychain, Bitwarden, 1Password), check **Remember on this browser**, and tap **Connect**.

### B. Taildrop (Tailscale File Transfer)
When both machines share a tailnet, mint to a `umask 077` file, send directly over Tailscale, then delete the temporary file:

```bash
umask 077
agent-board --json token issue --admin --harness web-ui --label web-admin | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])" > /tmp/board.token
tailscale file cp /tmp/board.token <target-device-name>:
rm -f /tmp/board.token
```

Copy the `abt_...` string from the received file on the target device, paste it into the browser/config, and delete the received file.

### C. Terminal QR Code (Camera Scan)
Display a temporary QR code in a local terminal and scan it directly with your phone's camera or Google Lens:

```bash
agent-board --json token issue --admin --harness web-ui --label web-admin | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])" | qrencode -t ANSIUTF8
```

After scanning and tapping **Copy text**, run `clear` so the QR block does not linger in terminal scrollback.

### D. Encrypted SSH Copy (`scp`) for Headless Workers
Provision a headless Linux or macOS machine directly without echoing the secret locally:

```bash
umask 077
agent-board --json token issue --roles backend,general --harness claude --label worker-1 | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])" > /tmp/worker.token
scp /tmp/worker.token user@worker-host:~/.config/agent-board/worker.token
ssh user@worker-host 'chmod 600 ~/.config/agent-board/worker.token'
rm -f /tmp/worker.token
```

### E. Zero-Token LAN / Tailscale Discovery & One-Time Worker Join Codes (Recommended)
Workers can onboard without ever copying or pasting a raw `abt_*` token:

- **Same-net (localhost / LAN / Tailscale):** Start the worker in auto-enroll mode and approve it in **Workers → Pending Worker Requests**:
  ```bash
  agent-board discover
  agent-worker --enroll
  # Or install a systemd timer worker with no --url / --token:
  bash worker-install.sh --auto-enroll --worker-id "dev-agy" --role "backend" --harness "agy"
  ```
- **HTTPS / Cloudflare Tunnel boards (`https://board.yourdomain.com`):** In **Workers → + Worker Join Code** (or `agent-board join-code --roles backend,general --label gateway`), mint a single-use 15-minute `JOIN-XXXX-XXXX` code and run:
  ```bash
  agent-worker --enroll --url "https://board.yourdomain.com" --join-code "JOIN-XXXX-XXXX" --worker-id "gateway"
  ```
- **One-click config downloads:** When manually minting a token in **Workers → + Add Worker / Connect Agent**, use the client-side **Download `worker.json`**, **Download `mcp.json`**, or **Download `.env`** buttons.

> **Security guardrails:** Direct unauthenticated knocks are restricted to private/LAN/Tailscale peers (reverse-proxy headers rejected by default). Both pending approvals and join codes strictly mint **non-admin, non-human** scoped worker tokens; plaintext handoff secrets live in RAM only and are purged immediately on delivery.

---

## 3. Onboarding Matrix by Agent Surface

Mint a dedicated scoped token per machine or surface (`agent-board token issue --roles <lane> --harness <harness> --label <name>` or **Workers → + Add Worker / Connect Agent** in the Web UI).

### Web UI (Desktop & Mobile Browsers)
- **URL:** `https://board.yourdomain.com`
- **Auth:** Paste your `web-admin` token (or a lane token for read/lane-only view), check **Remember on this browser**, and click **Connect**.
- Below `960px`, the board switches automatically to the mobile column switcher with `Done` / `Archived` incremental pagination.

### Claude Code (CLI / TUI)
- **Autonomous Pull-Worker:**
  ```bash
  bash worker-install.sh \
    --url "https://board.yourdomain.com" \
    --token "abt_..." \
    --worker-id "dev-claude" \
    --role "backend" \
    --fallbacks "general" \
    --harness "claude" \
    --repo "$HOME/projects/your-repo"
  ```
- **Interactive TUI / CLI MCP Session:**
  ```bash
  claude mcp add --transport http agent-board "https://board.yourdomain.com/mcp" \
    --header "Authorization: Bearer abt_..."
  ```

### Claude Desktop / Claude Code (GUI)
Use the private local stdio bridge (`agent-board-mcp`) in your Claude Desktop config (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "agent-board": {
      "command": "agent-board-mcp",
      "env": {
        "AGENT_BOARD_URL": "https://board.yourdomain.com",
        "AGENT_BOARD_TOKEN": "abt_..."
      }
    }
  }
}
```

### Claude Web / Mobile / Duet (`claude.ai`)
1. Expose `/mcp` over HTTPS (Cloudflare Tunnel or Tailscale Funnel; see the **Setup & DNS** tab). With a domain on Cloudflare, `bash scripts/tunnel.sh setup --hostname board.example.com` does it in one step, then `agent-board public-check https://board.example.com` confirms Claude can reach it.
2. In `claude.ai` → **Settings → Connectors → Add Custom Connector**:
   - **Server URL:** `https://board.yourdomain.com/mcp`
   - **Sign-in method:** **OAuth** (Dynamic Client Registration + PKCE detected automatically via `/.well-known/oauth-authorization-server`)
3. Click **Add → Connect**, paste your scoped `abt_*` token on the `agent-board` OAuth consent screen, and approve. Rotating 90-day refresh tokens persist across server restarts.

### Google Antigravity CLI / TUI (`agy` / `agy-headless`)
Install an autonomous pull-worker backed by `adapters/agy.sh`:

```bash
bash worker-install.sh \
  --url "https://board.yourdomain.com" \
  --token "abt_..." \
  --worker-id "dev-agy" \
  --role "frontend" \
  --fallbacks "agy,antigravity" \
  --harness "agy" \
  --repo "$HOME/projects/your-repo"
```

Optional environment overrides for `adapters/agy.sh`: `AGY_MODEL`, `AGY_EFFORT`, and `AGY_SKIP_PERMISSIONS=1` (keep `0` unless sandboxed).

### Google Antigravity IDE / GUI
Add the local `agent-board-mcp` stdio bridge (or HTTPS `/mcp` with bearer header) to Antigravity's `mcp_config.json`:

```json
{
  "mcpServers": {
    "agent-board": {
      "command": "agent-board-mcp",
      "env": {
        "AGENT_BOARD_URL": "https://board.yourdomain.com",
        "AGENT_BOARD_TOKEN": "abt_..."
      }
    }
  }
}
```

### OpenAI Codex CLI & ChatGPT / Codex Web
- **Codex CLI (Pull-Worker):** run `worker-install.sh ... --harness "codex"`.
- **Codex CLI (Interactive MCP):**
  ```bash
  codex mcp add agent-board --url "https://board.yourdomain.com/mcp" \
    --bearer-token-env-var AGENT_BOARD_TOKEN
  ```
- **ChatGPT / Codex Web:** add a Custom MCP Connector pointing to `https://board.yourdomain.com/mcp` using OAuth 2.1 (PKCE) or `Authorization: Bearer abt_...`.

### Hermes Agent & Autonomous Bots / Gateways
Bots, cron runners, and agent gateways (such as Hermes Agent, Muse, or custom orchestrators) can integrate in either mode:
- **MCP Mode (recommended when the runtime supports MCP):** point the agent's MCP config at `https://board.yourdomain.com/mcp` with `Authorization: Bearer abt_...` (remote) or `agent-board-mcp` over stdio (local).
- **CLI / Wrapper Mode (`0600` env file):** store `AGENT_BOARD_URL` and `AGENT_BOARD_TOKEN` in `~/.config/agent-board/bot.env` (`chmod 600`) and call `agent-board next`, `agent-board heartbeat`, `agent-board handoff`, `agent-board complete`, or `adapters/custom.sh` (`CUSTOM_AGENT_CMD`).

### Hosted / Personal MCP Assistants (Devin, Copilot Cloud, Dot, etc.)
Any cloud or personal AI assistant supporting Streamable HTTP MCP or OAuth 2.1 connects via:
- **Streamable HTTP URL:** `https://board.yourdomain.com/mcp`
- **OAuth 2.1 Discovery:** `https://board.yourdomain.com/.well-known/oauth-protected-resource`
- **Bearer Header (if static token is preferred):** `Authorization: Bearer abt_...`

### Other Local IDEs (Cursor, Windsurf, Cline / Roo Code, VS Code Copilot)
Use the Web UI (**Workers → + Add Worker / Connect Agent**) and select the IDE from **GUI / IDE Agents** to generate a ready-to-paste `mcpServers` JSON snippet backed by `agent-board-mcp` (zero public exposure required).

---

## 4. UI, CLI & Roadmap Recommendations (What Belongs Where)

| Capability | Status in `v1.2.0` | Notes / Next |
| :--- | :--- | :--- |
| **Account-First Guided Setup Wizard** | Shipped (`v1.2.0`, `POST /api/onboarding/apply`) | Guided Free/Paid/API account picker + Technical exact-tool mode → actionable dependency-chained setup cards |
| **BYOK & OpenRouter Config UI** | Shipped (`v1.2.0`, **Setup & DNS → 4. BYOK**) | Presets for OpenRouter, DeepSeek, Gemini API, Anthropic, OpenAI, xAI, Ollama, and custom gateways via `opencode`/`aider` (`0600` `secrets.env`); native zero-CLI runner planned for `v1.3.0` |
| **Scoped Token Minting & Per-Surface Catalog** | Shipped (`+ Add Worker / Connect Agent`, `token issue`) | Includes `dot`, `gemini-cli`, `grok`, `openclaw`, `t3-code`, `grokbot`, `claude-duet`, IDE stdio MCP, and CLI adapters |
| **Safe Demo Cleanup & Setup Tidy** | Shipped (`v1.2.0`, `POST /api/demo/clear`) | One-click **Clear Demo** (preserves real tasks/workers) and **Archive Setup Cards** |
| **Approver Links & Scoped Multi-Human Approvers (Option A)** | Shipped (`v1.1.0`: `+ Invite Approver`, `--approver-roles`) | One-time hashed `abi_*` links plus per-lane `--approver-roles` on human tokens, invites, and updates |
| **Advisor Read-Only Tokens** | Shipped (`+ Advisor Token`, `--advisor`) | Reads every lane and comments only; enforced at token, REST, and MCP layers |
| **Zero-Paste Worker & Join-Code Pairing** | Shipped (SQLite-persisted since `v0.10.0`) | Join codes & pending requests survive restarts; plaintext handoff tokens never hit disk |
| **Rate Limits & Credential Audit Log** | Shipped (`v0.10.0`, `GET /api/audit`) | Sliding-window per-IP `429` limits on auth/enroll/invite/OAuth + redacted audit modal |
| **Secret-Safe Comment Guardrails & Redaction** | Shipped (`v0.11.0`) | Inline warnings (`~/.config/agent-board/secrets.env` / `AGENT_BOARD_SECRETS_HINT`) + admin **Redact** button |
| **QR Code Delivery to Phone / Tablet** | Terminal `qrencode -t ANSIUTF8` workaround | Optional in-UI client-side SVG QR code in a future release |
| **Config File Generation** | Shipped (client-side `Blob` downloads in **+ Add Worker**) | `worker.json`, `mcp.json`, `.env` templates |

---

Created by **JLC** ([johnnylehane.com](https://johnnylehane.com))

*Assisted by Google Antigravity (Gemini 4 Neon (High), Gemini 4 Carbon (High)) · 2026-12-24 · Ref: GBK-db6f650a*
