# Security Policy

## Reporting a Vulnerability
If you discover a security issue (such as token scope bypass, OAuth/PKCE flaw, or command injection in an adapter), please open a private security advisory on GitHub rather than posting exploit details in a public issue.

## Security Design Notes
- **Token storage:** `tokens.json` (`0600`) stores only SHA-256 hashes and non-secret display prefixes; raw `abt_*` tokens are never persisted on disk by the server.
- **Localhost binding:** `install.sh` binds to `127.0.0.1` by default.
- **Reverse-proxy awareness:** The `--local-admin` convenience flag only applies to direct loopback requests without `X-Forwarded-For` or `CF-Connecting-IP` headers.
- **Scoped lane isolation:** Always issue non-admin lane tokens for autonomous workers and reserve admin tokens for human operators.
- **Human-only approval (`v0.4.0`):** Approving a `gate` or `review` card needs a token with the `human` capability, which is separate from `admin`. Nothing lets an admin skip a gate: an admin cannot claim, complete, or archive-and-restore an unapproved `gate` card. MCP and OAuth identities are always non-human, whatever token authorized them. Only a human caller can mint a human token or set the flag; the local `token issue --human` path needs an interactive terminal and a typed confirmation. The loopback local-admin identity is not human unless the server runs with `--local-human`.
- **Pair cards need two agents (`v0.4.0`):** The agent that builds a `pair` card cannot complete it or review it. A reviewer is refused if its worker id matches the builder's, or if its token is the one that claimed the build or handed it off. OAuth sessions count as their parent token. Nothing lets an admin skip the review; a human approval overrides it.
- **Advisor tokens are read-only (`v0.5.0`):** An advisor token reads every lane and may comment on cards. Every other REST write is refused by name before any route runs, MCP refuses every tool outside a fixed read-and-comment list, and OAuth sessions inherit the restriction from the parent token. An advisor can never also be admin, human or lane-scoped: minting or editing one that way is refused, and if `tokens.json` is edited by hand to say otherwise, those flags are dropped when the token is read.
- **Backups (`v0.5.0`):** Backups are written `0600` in a `0700` folder. The offsite copy command is split into words and run directly, never through a shell, so a backup path or a crafted setting cannot inject a command. The restore drill checks each backup's SHA-256 against its manifest before restoring it, so a backup changed after it was written fails the drill.
- **A presented token never falls back:** On loopback, a request that sends a wrong or revoked token gets `401`; it is not quietly treated as local admin.

## Threat Model and Limits

The approval rules stop an agent that talks to the board through its API, CLI-over-HTTP or MCP, including one that holds an admin token. They do not stop a process that can write the board's files:

- **Same OS user:** An agent running as the same user as the server can open `board.db` and `tokens.json` directly and edit them. The interactive-terminal check on local human-token minting is a speed bump, not a boundary. For a hard boundary, run the board as a separate OS user (or on a separate host) and give agents only HTTP or MCP access with scoped tokens. The desk profile (`sudo bash install.sh --profile desk`) sets this up: a system user owns `/var/lib/agent-board` (`0750`, database `0600`), the code in `/opt/agent-board` is root-owned, loopback admin is off, and the systemd units run with `ProtectSystem=strict`, `ProtectHome` and `NoNewPrivileges`. Root on that machine can still read everything.
- **`--local-human`:** Turns every loopback process into an approver. Use it only on a machine where no agent runs.
- **Pair cards and shared or self-asserted identities:** Two agents that share one token count as one agent and cannot pair, which is the safe direction. One agent holding two tokens can pair with itself; issue one token per agent. In local CLI mode (direct SQLite, no token), worker ids are the only check, and callers assert those themselves. Reviewer agent types (`--reviewer-type`) route work; they are not a security boundary, because the claimed harness is sent by the caller.
- **Human tokens in agent hands:** A human token pasted into an agent's config is still accepted over plain HTTP. Keep it in a password manager and never put it in `worker.json`, an MCP config or a `.env` file.
