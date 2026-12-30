#!/usr/bin/env python3
"""board/catalog_store.py — Lane and harness catalog persistence mixin (stdlib only)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

BUILTIN_HARNESSES: List[Tuple[str, str, str, str, str, str]] = [
    # (id, name, agent_type, adapter, default_cmd, description)
    # CLI Pull-Workers
    ("claude", "Claude Code (CLI)", "cli", "claude", "claude", "Anthropic terminal agent. Runs autonomously via worker-install.sh + adapters/claude.sh."),
    ("agy", "Google Antigravity CLI (agy)", "cli", "agy", "agy", "Antigravity terminal CLI (uses agy-headless automatically if installed). Pulls tasks via adapters/agy.sh."),
    ("agy-headless", "Google Antigravity Headless (agy-headless)", "cli", "agy", "agy-headless", "Memory-isolated autonomous Antigravity pull-worker. Pairs with agy --hub (browser diffs) and agy agentview (terminal cockpit)."),
    ("codex", "OpenAI Codex (CLI)", "cli", "codex", "codex", "OpenAI terminal coding agent. Pulls tasks via adapters/codex.sh or connects via codex mcp add."),
    ("aider", "Aider (CLI)", "cli", "aider", "aider", "Open-source git-native terminal pair programmer. Pulls tasks via adapters/aider.sh."),
    ("opencode", "OpenCode (CLI)", "cli", "opencode", "opencode", "Open-source BYO-key terminal coding agent. Pulls tasks via adapters/opencode.sh."),
    ("muse", "Meta Muse (CLI / Autonomous)", "cli", "muse", "muse", "Meta Muse (strong Free tier + Paid/CLI tiers). Connects as a background worker via adapters/muse.sh or direct CLI."),
    ("grok", "Grok Build (CLI)", "cli", "grok", "grok", "xAI terminal coding agent. Pulls tasks via adapters/grok.sh with model/effort tier routing."),
    ("openclaw", "OpenClaw (CLI / Autonomous)", "cli", "custom", "openclaw", "Multi-model autonomous workflow runtime connecting via adapters/custom.sh or MCP."),
    ("hermes", "Hermes Agent (CLI)", "cli", "custom", "hermes", "Autonomous terminal coding and research agent running via custom adapter or CLI."),
    ("gemini-cli", "Google Gemini CLI (gemini)", "cli", "custom", "gemini", "Google Gemini terminal CLI (free tier or Google AI Pro/Ultra). Pulls tasks via adapters/custom.sh."),
    ("custom", "Custom CLI / Script", "cli", "custom", "", "Any executable CLI agent or shell script via CUSTOM_AGENT_CMD in adapters/custom.sh."),
    # GUI / IDE Agents
    ("claude-gui", "Claude Code (GUI) / Claude Desktop", "gui", "mcp", "", "Desktop app supporting local stdio MCP (100% private via agent-board-mcp) or Streamable HTTP."),
    ("cursor", "Cursor (IDE)", "gui", "mcp", "", "AI-native IDE. Add to .cursor/mcp.json using local agent-board-mcp or Streamable HTTP."),
    ("windsurf", "Windsurf (IDE)", "gui", "mcp", "", "Collaborative AI IDE. Connects via local stdio MCP bridge or Streamable HTTP."),
    ("cline", "Cline / Roo Code (VS Code / JetBrains)", "gui", "mcp", "", "Open-source editor agent extension. Connects via local stdio MCP or Streamable HTTP."),
    ("copilot-ide", "GitHub Copilot (IDE)", "gui", "mcp", "", "VS Code / JetBrains agent mode via .vscode/mcp.json (local stdio or Streamable HTTP)."),
    ("agy-ide", "Antigravity IDE / App / --hub / agentview", "gui", "mcp", "", "Antigravity desktop App, browser Web UI (agy --hub on localhost:4400), or persistent split-terminal cockpit (agy agentview / agy server) via local stdio MCP or Streamable HTTP."),
    ("t3-code", "T3 Code (GUI / Orchestrator)", "gui", "mcp", "", "Open-source multi-CLI control plane connecting via local stdio MCP or Streamable HTTP."),
    # Cloud / Hosted Agents
    ("claude-duet", "Claude Duet / Web / Mobile (claude.ai)", "cloud", "mcp-http", "", "Cloud-hosted Claude surface. Requires HTTPS /mcp endpoint (Cloudflare Tunnel / Funnel) using OAuth 2.1."),
    ("devin", "Devin (Cognition Cloud)", "cloud", "mcp-http", "", "Cloud autonomous software engineer. Connects over HTTPS to /mcp with a scoped Bearer token."),
    ("codex-web", "OpenAI Codex Web / ChatGPT", "cloud", "mcp-http", "", "Hosted OpenAI agent surface. Connects over HTTPS to /mcp with OAuth 2.1 or Bearer auth."),
    ("copilot-cloud", "GitHub Copilot Coding Agent (Cloud)", "cloud", "mcp-http", "", "Cloud GitHub agent. Connects over HTTPS to /mcp with a scoped Bearer token."),
    ("grokbot", "Grok Bot (Cloud VM)", "cloud", "mcp-http", "", "Persistent cloud agent VM connecting over HTTPS to /mcp with a scoped Bearer token."),
    ("dot", "Dot (Personal AI Assistant)", "cloud", "mcp-http", "", "Personal AI assistant connecting over HTTPS /mcp via OAuth 2.1 or a scoped Bearer token."),
    ("instinct", "Instinct (Personal AI — iMessage / RCS)", "cloud", "mcp-http", "", "Personal AI assistant. Connects over HTTPS /mcp via Connected Apps (where enabled) or direct prompt with a scoped Bearer token."),
]


class CatalogStoreMixin:
    """Mixin providing UI-managed lane/role and harness/adapter CRUD for BoardStore."""

    @staticmethod
    def _format_lane(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            aliases = json.loads(row["aliases_json"] or "[]")
            if not isinstance(aliases, list):
                aliases = []
        except ValueError:
            aliases = []
        return {
            "name": row["name"],
            "display_name": row["display_name"] or row["name"],
            "description": row["description"] or "",
            "aliases": [str(a) for a in aliases if str(a).strip()],
            "color": row["color"] or "",
            "default_tier": row["default_tier"] or "notify",
            "default_prompt": row["default_prompt"] or "",
            "min_mem_mb": int(row["min_mem_mb"] if row["min_mem_mb"] is not None else 512),
            "stale_warn_hours": row["stale_warn_hours"],
            "stale_expire_days": row["stale_expire_days"],
            "archive_days": row["archive_days"],
            "workspace": (row["workspace"] or "") if "workspace" in row.keys() else "",
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _clean_slug(raw: str, field_name: str) -> str:
        from board.store import BoardError

        val = (raw or "").strip().lower()
        if not val or not _SLUG_RE.match(val):
            raise BoardError(
                f"Invalid {field_name} '{raw}'. Use lowercase letters, digits, '.', '_' or '-' (1-64 chars).",
                400,
            )
        return val

    @staticmethod
    def _clean_aliases(raw_aliases: Any, own_name: str) -> List[str]:
        from board.store import BoardError

        if raw_aliases is None:
            return []
        if isinstance(raw_aliases, str):
            items = [a.strip().lower() for a in raw_aliases.split(",") if a.strip()]
        elif isinstance(raw_aliases, list):
            items = [str(a).strip().lower() for a in raw_aliases if str(a).strip()]
        else:
            raise BoardError("aliases must be a list or comma-separated string.", 400)
        deduped: List[str] = []
        for a in items:
            if not _SLUG_RE.match(a):
                raise BoardError(f"Invalid alias '{a}'.", 400)
            if a != own_name and a not in deduped:
                deduped.append(a)
        return deduped

    def _check_lane_alias_conflicts(self, conn: sqlite3.Connection, lane_name: str, aliases: List[str]) -> None:
        from board.store import BoardError

        wanted = set(aliases) | {lane_name}
        for r in conn.execute("SELECT name, aliases_json FROM lanes WHERE name != ?", (lane_name,)).fetchall():
            other_name = str(r["name"]).lower()
            if other_name in wanted:
                raise BoardError(f"Alias conflicts with existing lane '{other_name}'.", 409)
            try:
                other_aliases = {str(a).lower() for a in json.loads(r["aliases_json"] or "[]")}
            except ValueError:
                other_aliases = set()
            overlap = wanted & other_aliases
            if overlap:
                raise BoardError(
                    f"Lane/alias {sorted(overlap)[0]!r} already mapped to lane '{other_name}'.",
                    409,
                )

    def list_lanes(self, active_tokens: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """Defined lanes, each with ``ready_cards`` and ``online_workers`` covering it.

        A lane with ready cards and zero online workers is work parked where nothing
        can pull it; ``uncovered`` flags exactly that.
        """
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM lanes ORDER BY CASE WHEN name='general' THEN 0 ELSE 1 END, name ASC").fetchall()
                ready_counts = {
                    str(r["role"]).lower(): int(r["n"])
                    for r in conn.execute("SELECT role, COUNT(*) AS n FROM tasks WHERE status='ready' GROUP BY role").fetchall()
                }
                from board import profiles as profiles_mod, routing as routing_mod
                from board.store import WORKER_OFFLINE_SEC

                online_rows = [
                    w for w in conn.execute("SELECT * FROM workers").fetchall()
                    if routing_mod.worker_is_covering_conn(conn, w, now, WORKER_OFFLINE_SEC)
                ]
                online_ids = {str(w["id"]).lower() for w in online_rows}
                online_entries = [
                    {
                        "id": str(w["id"]), "lanes": wl, "wildcard": "*" in wl, "kind": "worker",
                        "agent_type": (w["agent_type"] or "cli") if "agent_type" in w.keys() else "cli",
                        "pull_mode": (w["pull_mode"] or "auto") if "pull_mode" in w.keys() else "auto",
                        "next_look_at": w["next_look_at"] if "next_look_at" in w.keys() else None,
                    }
                    for w in online_rows
                    for wl in (profiles_mod.effective_worker_lanes_conn(conn, w),)
                ]
                for tok_entry in self._active_token_entries(active_tokens, now):
                    if tok_entry["id"].lower() not in online_ids:
                        lanes_set = tok_entry["lanes"]
                        online_entries.append(
                            {
                                "id": str(tok_entry["id"]),
                                "lanes": lanes_set,
                                "wildcard": "*" in lanes_set,
                                "kind": "token",
                            }
                        )
                out = []
                for r in rows:
                    lane = self._format_lane(r)
                    key = lane["name"].lower()
                    covering_workers = [
                        {
                            "id": e["id"], "kind": e["kind"], "wildcard": e["wildcard"],
                            **({k: e[k] for k in ("agent_type", "pull_mode", "next_look_at") if k in e}),
                        }
                        for e in online_entries
                        if e["wildcard"] or key in e["lanes"]
                    ]
                    lane["ready_cards"] = ready_counts.get(key, 0)
                    lane["online_workers"] = len(covering_workers)
                    lane["covering_workers"] = covering_workers
                    lane["uncovered"] = lane["ready_cards"] > 0 and len(covering_workers) == 0
                    out.append(lane)
                return out
            finally:
                conn.close()

    def get_lane(self, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip().lower()
        if not key:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM lanes WHERE lower(name)=?", (key,)).fetchone()
                return self._format_lane(row) if row else None
            finally:
                conn.close()

    def create_lane(
        self,
        name: str,
        display_name: str = "",
        description: str = "",
        aliases: Any = None,
        color: str = "",
        default_tier: str = "notify",
        default_prompt: str = "",
        min_mem_mb: int = 512,
        stale_warn_hours: Optional[int] = None,
        stale_expire_days: Optional[int] = None,
        archive_days: Optional[int] = None,
        workspace: str = "",
    ) -> Dict[str, Any]:
        from board.store import BoardError, VALID_TIERS

        slug = self._clean_slug(name, "lane name")
        tier = (default_tier or "notify").strip().lower()
        if tier not in VALID_TIERS:
            raise BoardError(f"Invalid default_tier '{tier}'.", 400)
        clean_aliases = self._clean_aliases(aliases, slug)
        mem_mb = max(0, int(min_mem_mb if min_mem_mb is not None else 512))
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM lanes WHERE lower(name)=?", (slug,)).fetchone():
                    raise BoardError(f"Lane '{slug}' already exists.", 409)
                self._check_lane_alias_conflicts(conn, slug, clean_aliases)
                conn.execute(
                    "INSERT INTO lanes(name, display_name, description, aliases_json, color, default_tier, "
                    "default_prompt, min_mem_mb, stale_warn_hours, stale_expire_days, archive_days, workspace, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        slug,
                        (display_name or slug).strip(),
                        (description or "").strip(),
                        json.dumps(clean_aliases),
                        (color or "").strip(),
                        tier,
                        default_prompt or "",
                        mem_mb,
                        int(stale_warn_hours) if stale_warn_hours not in (None, "") else None,
                        int(stale_expire_days) if stale_expire_days not in (None, "") else None,
                        int(archive_days) if archive_days not in (None, "") else None,
                        (workspace or "").strip()[:64],
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM lanes WHERE name=?", (slug,)).fetchone()
                return self._format_lane(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_lane(self, name: str, **fields: Any) -> Dict[str, Any]:
        from board.store import BoardError, VALID_TIERS

        slug = (name or "").strip().lower()
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM lanes WHERE lower(name)=?", (slug,)).fetchone()
                if not row:
                    raise BoardError(f"Lane '{name}' not found.", 404)
                cur = self._format_lane(row)
                display_name = str(fields["display_name"]).strip() if "display_name" in fields and fields["display_name"] is not None else cur["display_name"]
                description = str(fields["description"]).strip() if "description" in fields and fields["description"] is not None else cur["description"]
                aliases = self._clean_aliases(fields["aliases"], cur["name"]) if "aliases" in fields else cur["aliases"]
                color = str(fields["color"]).strip() if "color" in fields and fields["color"] is not None else cur["color"]
                default_tier = str(fields["default_tier"]).strip().lower() if "default_tier" in fields and fields["default_tier"] is not None else cur["default_tier"]
                if default_tier not in VALID_TIERS:
                    raise BoardError(f"Invalid default_tier '{default_tier}'.", 400)
                default_prompt = str(fields["default_prompt"]) if "default_prompt" in fields and fields["default_prompt"] is not None else cur["default_prompt"]
                min_mem_mb = max(0, int(fields["min_mem_mb"])) if "min_mem_mb" in fields and fields["min_mem_mb"] not in (None, "") else cur["min_mem_mb"]
                stale_warn_hours = (
                    (int(fields["stale_warn_hours"]) if fields["stale_warn_hours"] not in (None, "") else None)
                    if "stale_warn_hours" in fields
                    else cur["stale_warn_hours"]
                )
                stale_expire_days = (
                    (int(fields["stale_expire_days"]) if fields["stale_expire_days"] not in (None, "") else None)
                    if "stale_expire_days" in fields
                    else cur["stale_expire_days"]
                )
                archive_days = (
                    (int(fields["archive_days"]) if fields["archive_days"] not in (None, "") else None)
                    if "archive_days" in fields
                    else cur["archive_days"]
                )
                workspace = str(fields["workspace"]).strip()[:64] if "workspace" in fields and fields["workspace"] is not None else cur["workspace"]
                self._check_lane_alias_conflicts(conn, cur["name"], aliases)
                conn.execute(
                    "UPDATE lanes SET display_name=?, description=?, aliases_json=?, color=?, default_tier=?, "
                    "default_prompt=?, min_mem_mb=?, stale_warn_hours=?, stale_expire_days=?, archive_days=?, workspace=?, updated_at=? "
                    "WHERE name=?",
                    (
                        display_name or cur["name"],
                        description,
                        json.dumps(aliases),
                        color,
                        default_tier,
                        default_prompt,
                        min_mem_mb,
                        stale_warn_hours,
                        stale_expire_days,
                        archive_days,
                        workspace,
                        now,
                        cur["name"],
                    ),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM lanes WHERE name=?", (cur["name"],)).fetchone()
                return self._format_lane(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def expand_role_aliases(self, roles: List[str]) -> List[str]:
        """Expand roles bidirectionally to include each matching lane's canonical name and aliases."""
        cleaned = [str(r).strip() for r in roles if str(r).strip()]
        if not cleaned or "*" in cleaned:
            return cleaned
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT name, aliases_json FROM lanes").fetchall()
            finally:
                conn.close()
        out: List[str] = list(dict.fromkeys(cleaned))
        seen = {r.lower() for r in out}
        for r in cleaned:
            low = r.lower()
            for row in rows:
                name = str(row["name"] or "").strip()
                try:
                    aliases = [str(a).strip() for a in json.loads(row["aliases_json"] or "[]") if str(a).strip()]
                except ValueError:
                    aliases = []
                family = [name] + aliases
                if any(f.lower() == low for f in family if f):
                    for member in family:
                        if member and member.lower() not in seen:
                            seen.add(member.lower())
                            out.append(member)
        return out

    def delete_lane(self, name: str) -> Dict[str, Any]:
        from board.store import BoardError

        slug = (name or "").strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM lanes WHERE lower(name)=?", (slug,))
                if cur.rowcount == 0:
                    raise BoardError(f"Lane '{name}' not found.", 404)
                conn.execute("COMMIT")
                return {"ok": True, "deleted": cur.rowcount, "name": slug}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @staticmethod
    def _format_harness(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            env_obj = json.loads(row["default_env_json"] or "{}")
            if not isinstance(env_obj, dict):
                env_obj = {}
        except ValueError:
            env_obj = {}
        return {
            "id": row["id"],
            "name": row["name"],
            "agent_type": row["agent_type"] or "cli",
            "adapter": row["adapter"] or "custom",
            "default_cmd": row["default_cmd"] or "",
            "description": row["description"] or "",
            "default_env": env_obj,
            "builtin": bool(row["builtin"]),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def resolve_harness(self, harness_id: str) -> Optional[Dict[str, Any]]:
        """Resolve an agent type / harness ID case-insensitively."""
        key = (harness_id or "").strip().lower()
        if not key:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM harnesses WHERE lower(id)=?", (key,)).fetchone()
                return self._format_harness(row) if row else None
            finally:
                conn.close()

    def list_harnesses(self, active_tokens: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM harnesses ORDER BY "
                    "CASE agent_type WHEN 'cli' THEN 0 WHEN 'gui' THEN 1 ELSE 2 END ASC, "
                    "builtin DESC, name ASC"
                ).fetchall()
                now = int(time.time())
                online: Dict[str, int] = {}
                idle: Dict[str, int] = {}
                online_ids = set()
                from board import routing as routing_mod
                from board.store import WORKER_OFFLINE_SEC

                for w in conn.execute("SELECT * FROM workers").fetchall():
                    if not routing_mod.worker_is_covering_conn(conn, w, now, WORKER_OFFLINE_SEC):
                        continue
                    online_ids.add(str(w["id"]).lower())
                    key = str(w["harness"] or "").lower()
                    online[key] = online.get(key, 0) + 1
                    if (w["status"] or "idle") == "idle":
                        idle[key] = idle.get(key, 0) + 1
                for tok_entry in self._active_token_entries(active_tokens, now):
                    if tok_entry["id"].lower() in online_ids:
                        continue
                    key = tok_entry["harness"]
                    online[key] = online.get(key, 0) + 1
                    idle[key] = idle.get(key, 0) + 1
                waiting = {
                    str(r["h"]).lower(): int(r["n"])
                    for r in conn.execute(
                        "SELECT assigned_harness AS h, COUNT(*) AS n FROM tasks "
                        "WHERE status='ready' AND COALESCE(assigned_harness, '') != '' GROUP BY assigned_harness"
                    ).fetchall()
                }
                out = []
                for r in rows:
                    h = self._format_harness(r)
                    key = h["id"].lower()
                    h["online_workers"] = online.get(key, 0)
                    h["idle_workers"] = idle.get(key, 0)
                    h["waiting_cards"] = waiting.get(key, 0)
                    out.append(h)
                return out
            finally:
                conn.close()

    def create_harness(
        self,
        harness_id: str,
        name: str,
        agent_type: str = "cli",
        adapter: str = "custom",
        default_cmd: str = "",
        description: str = "",
        default_env: Optional[Dict[str, Any]] = None,
        builtin: bool = False,
    ) -> Dict[str, Any]:
        from board.store import BoardError, VALID_AGENT_TYPES

        hid = self._clean_slug(harness_id, "harness id")
        clean_name = (name or "").strip()
        if not clean_name:
            raise BoardError("Harness name is required.", 400)
        atype = (agent_type or "cli").strip().lower()
        if atype not in VALID_AGENT_TYPES:
            raise BoardError(f"Invalid agent_type '{atype}'. Must be one of: cli, gui, cloud.", 400)
        env_dict = default_env if isinstance(default_env, dict) else {}
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM harnesses WHERE lower(id)=?", (hid,)).fetchone():
                    raise BoardError(f"Harness '{hid}' already exists.", 409)
                conn.execute(
                    "INSERT INTO harnesses(id, name, agent_type, adapter, default_cmd, description, default_env_json, builtin, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        hid,
                        clean_name,
                        atype,
                        (adapter or "custom").strip(),
                        (default_cmd or "").strip(),
                        (description or "").strip(),
                        json.dumps(env_dict),
                        1 if builtin else 0,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM harnesses WHERE id=?", (hid,)).fetchone()
                return self._format_harness(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_harness(self, harness_id: str, **fields: Any) -> Dict[str, Any]:
        from board.store import BoardError, VALID_AGENT_TYPES

        hid = (harness_id or "").strip().lower()
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM harnesses WHERE lower(id)=?", (hid,)).fetchone()
                if not row:
                    raise BoardError(f"Harness '{harness_id}' not found.", 404)
                cur = self._format_harness(row)
                name = str(fields["name"]).strip() if "name" in fields and fields["name"] is not None else cur["name"]
                if not name:
                    raise BoardError("Harness name cannot be empty.", 400)
                atype = str(fields["agent_type"]).strip().lower() if "agent_type" in fields and fields["agent_type"] is not None else cur["agent_type"]
                if atype not in VALID_AGENT_TYPES:
                    raise BoardError(f"Invalid agent_type '{atype}'.", 400)
                adapter = str(fields["adapter"]).strip() if "adapter" in fields and fields["adapter"] is not None else cur["adapter"]
                default_cmd = str(fields["default_cmd"]).strip() if "default_cmd" in fields and fields["default_cmd"] is not None else cur["default_cmd"]
                description = str(fields["description"]).strip() if "description" in fields and fields["description"] is not None else cur["description"]
                if "default_env" in fields and fields["default_env"] is not None:
                    if not isinstance(fields["default_env"], dict):
                        raise BoardError("default_env must be a JSON object.", 400)
                    default_env = fields["default_env"]
                else:
                    default_env = cur["default_env"]
                conn.execute(
                    "UPDATE harnesses SET name=?, agent_type=?, adapter=?, default_cmd=?, description=?, "
                    "default_env_json=?, updated_at=? WHERE id=?",
                    (name, atype, adapter or "custom", default_cmd, description, json.dumps(default_env), now, cur["id"]),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM harnesses WHERE id=?", (cur["id"],)).fetchone()
                return self._format_harness(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def delete_harness(self, harness_id: str) -> Dict[str, Any]:
        from board.store import BoardError

        hid = (harness_id or "").strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT id, builtin FROM harnesses WHERE lower(id)=?", (hid,)).fetchone()
                if not row:
                    raise BoardError(f"Harness '{harness_id}' not found.", 404)
                if row["builtin"]:
                    raise BoardError(f"Cannot delete built-in harness '{row['id']}'.", 400)
                pending = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE lower(assigned_harness)=? AND status IN ('ready', 'blocked')",
                    (hid,),
                ).fetchone()[0]
                if pending:
                    raise BoardError(
                        f"{pending} open card(s) are assigned to agent type '{row['id']}'. "
                        "Reassign them before deleting it.",
                        409,
                    )
                cur = conn.execute("DELETE FROM harnesses WHERE id=?", (row["id"],))
                conn.execute("COMMIT")
                return {"ok": True, "deleted": cur.rowcount, "id": row["id"]}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
