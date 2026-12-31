"""board/playbooks.py — Reusable parameterized Swarm Playbooks (DAG templates, stdlib only)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from board.playbook_builtins import BUILTIN_PLAYBOOKS
from board.swarms import MAX_SWARM_SUBTASKS, normalize_model_tier, normalize_thinking_level

PLAYBOOK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
STEP_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
PARAM_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,47}$")
REVIEWER_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_-]+)\s*\}\}")
VALID_CATEGORIES: Tuple[str, ...] = ("engineering", "operations", "research", "general")
VALID_STEP_TIERS = frozenset({"silent", "notify", "pair", "review", "gate"})
_UNSET: Any = object()

PLAYBOOKS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS playbooks (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'general', title_template TEXT NOT NULL DEFAULT '',
    body_template TEXT NOT NULL DEFAULT '', default_role TEXT NOT NULL DEFAULT 'general',
    default_priority INTEGER NOT NULL DEFAULT 3, default_repo TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '[]', steps_json TEXT NOT NULL DEFAULT '[]',
    synthesis_json TEXT, builtin INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT 'system', created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL, origin TEXT NOT NULL DEFAULT 'human',
    updated_by TEXT NOT NULL DEFAULT '', approved_by TEXT
)
"""


def _clamp_priority(raw: Any, default: int = 3) -> int:
    from board.store import BoardError

    if raw is None or raw == "":
        return max(0, min(5, default))
    if isinstance(raw, bool):
        raise BoardError("priority must be an integer between 0 and 5.", 400)
    try:
        return max(0, min(5, int(raw)))
    except (TypeError, ValueError) as exc:
        raise BoardError(f"Invalid priority '{raw}'. Must be an integer between 0 and 5.", 400) from exc


def _slugify_key(raw: str, fallback: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")
    return (s or fallback)[:48]


def _validate_playbook_id(playbook_id: str) -> str:
    from board.store import BoardError

    pid = (playbook_id or "").strip().lower()
    if not PLAYBOOK_ID_RE.match(pid):
        raise BoardError(
            "Playbook id must be 2–64 lowercase chars (letters, digits, '-', '_'), starting with a letter or digit.",
            400,
        )
    return pid


def _validate_category(category: Optional[str]) -> str:
    cat = (category or "general").strip().lower()
    return cat if cat in VALID_CATEGORIES else "general"


def _normalize_reviewer_type(raw: Any, tier: str, label: str) -> str:
    from board.store import BoardError

    rt = str(raw or "").strip().lower()
    if not rt or rt == "any":
        return ""
    if tier != "pair":
        raise BoardError(f"reviewer_type in {label} only applies to 'pair' tier steps.", 400)
    if rt in ("other-type", "other", "different", "different-type"):
        return "other-type"
    if not REVIEWER_SLUG_RE.match(rt):
        raise BoardError(f"Invalid reviewer_type '{raw}' in {label}.", 400)
    return rt


def validate_playbook_params(params: Any) -> List[Dict[str, Any]]:
    """Validate and normalize parameter declarations for a playbook."""
    from board.store import BoardError

    if params is None:
        return []
    if not isinstance(params, list):
        raise BoardError("params must be a list of parameter objects.", 400)
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(params):
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            raise BoardError(f"params[{idx}] must be an object.", 400)
        name = str(item.get("name") or "").strip()
        if not PARAM_NAME_RE.match(name):
            raise BoardError(f"Invalid parameter name '{name}' in params[{idx}].", 400)
        if name in seen:
            raise BoardError(f"Duplicate parameter name '{name}'.", 400)
        seen.add(name)
        out.append({
            "name": name,
            "label": str(item.get("label") or name.replace("_", " ").replace("-", " ").title()).strip(),
            "required": bool(item.get("required", False)),
            "default": str(item.get("default") if item.get("default") is not None else ""),
            "placeholder": str(item.get("placeholder") or ""),
        })
    return out


def validate_playbook_steps(steps: Any, *, default_role: str = "general", default_priority: int = 3) -> List[Dict[str, Any]]:
    """Validate playbook DAG steps and return them in deterministic topological order."""
    from board.store import BoardError

    if not isinstance(steps, list) or not (1 <= len(steps) <= MAX_SWARM_SUBTASKS):
        raise BoardError(f"steps must be a list of 1 to {MAX_SWARM_SUBTASKS} items.", 400)

    normalized: List[Dict[str, Any]] = []
    keys_seen: set[str] = set()
    raw_keys_by_idx: List[str] = []

    for idx, spec in enumerate(steps):
        if not isinstance(spec, dict):
            raise BoardError(f"steps[{idx}] must be an object.", 400)
        title = str(spec.get("title") or "").strip()
        if not title:
            raise BoardError(f"steps[{idx}].title is required.", 400)
        raw_key = str(spec.get("key") or "").strip().lower()
        key = raw_key if raw_key else _slugify_key(title, f"step-{idx + 1}")
        if not STEP_KEY_RE.match(key):
            raise BoardError(f"Invalid step key '{key}' in steps[{idx}].", 400)
        if key in keys_seen:
            raise BoardError(f"Duplicate step key '{key}'. Each step key must be unique.", 400)
        keys_seen.add(key)
        raw_keys_by_idx.append(key)

        tier = str(spec.get("tier") or "notify").strip().lower()
        if tier not in VALID_STEP_TIERS:
            raise BoardError(f"Invalid tier '{tier}' in steps[{idx}]. Must be one of: {', '.join(sorted(VALID_STEP_TIERS))}.", 400)
        rtype = _normalize_reviewer_type(spec.get("reviewer_type"), tier, f"steps[{idx}]")
        normalized.append({
            "key": key, "title": title, "body": str(spec.get("body") or ""),
            "role": str(spec.get("role") or "").strip() or default_role,
            "tier": tier, "reviewer_type": rtype,
            "priority": _clamp_priority(spec.get("priority"), default=default_priority),
            "model_tier": normalize_model_tier(spec.get("model_tier") or "auto"),
            "thinking_level": normalize_thinking_level(spec.get("thinking_level") or "auto"),
            "acceptance": str(spec.get("acceptance") or ""), "repo": str(spec.get("repo") or "").strip(),
            "assigned_harness": str(spec.get("assigned_harness") or "").strip(),
            "assigned_worker": str(spec.get("assigned_worker") or "").strip(),
            "_raw_deps_steps": spec.get("depends_on_steps"), "_raw_deps_indices": spec.get("depends_on_indices"),
        })

    key_to_step = {s["key"]: s for s in normalized}
    adj: Dict[str, List[str]] = {s["key"]: [] for s in normalized}
    in_degree: Dict[str, int] = {s["key"]: 0 for s in normalized}

    for idx, s in enumerate(normalized):
        deps: List[str] = []
        raw_ds, raw_di = s.pop("_raw_deps_steps"), s.pop("_raw_deps_indices")
        if raw_ds is not None:
            if not isinstance(raw_ds, list):
                raise BoardError(f"steps[{idx}].depends_on_steps must be a list of step keys.", 400)
            for dk in raw_ds:
                k = str(dk or "").strip().lower()
                if k and k not in deps:
                    deps.append(k)
        if raw_di is not None:
            if not isinstance(raw_di, list):
                raise BoardError(f"steps[{idx}].depends_on_indices must be a list of integers.", 400)
            for j in raw_di:
                if isinstance(j, bool) or not isinstance(j, int) or j < 0 or j >= len(normalized):
                    raise BoardError(f"Invalid depends_on_indices entry '{j}' in steps[{idx}].", 400)
                k = raw_keys_by_idx[j]
                if k not in deps:
                    deps.append(k)
        for dk in deps:
            if dk == s["key"]:
                raise BoardError(f"Playbook step '{s['key']}' cannot depend on itself.", 400)
            if dk not in key_to_step:
                raise BoardError(f"Playbook step '{s['key']}' references unknown dependency '{dk}'.", 400)
            adj[dk].append(s["key"])
            in_degree[s["key"]] += 1
        s["depends_on_steps"] = deps

    orig_pos = {s["key"]: idx for idx, s in enumerate(normalized)}
    ready = deque(sorted([k for k, deg in in_degree.items() if deg == 0], key=lambda k: orig_pos[k]))
    ordered_keys: List[str] = []
    while ready:
        cur = ready.popleft()
        ordered_keys.append(cur)
        newly_ready = []
        for nxt in adj[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                newly_ready.append(nxt)
        if newly_ready:
            ready = deque(sorted(list(ready) + newly_ready, key=lambda k: orig_pos[k]))

    if len(ordered_keys) != len(normalized):
        raise BoardError("Playbook step dependencies contain a cycle.", 400)
    return [key_to_step[k] for k in ordered_keys]


def validate_playbook_synthesis(synthesis: Any, *, default_role: str = "general", default_priority: int = 3) -> Optional[Dict[str, Any]]:
    """Validate optional synthesis card template."""
    from board.store import BoardError

    if synthesis is None:
        return None
    if not isinstance(synthesis, dict):
        raise BoardError("synthesis must be an object or null.", 400)
    tier = str(synthesis.get("tier") or "notify").strip().lower()
    if tier not in VALID_STEP_TIERS:
        raise BoardError(f"Invalid synthesis tier '{tier}'. Must be one of: {', '.join(sorted(VALID_STEP_TIERS))}.", 400)
    return {
        "title": str(synthesis.get("title") or "").strip(),
        "body": str(synthesis.get("body") or ""),
        "role": str(synthesis.get("role") or "").strip() or default_role,
        "tier": tier,
        "priority": _clamp_priority(synthesis.get("priority"), default=default_priority),
        "model_tier": normalize_model_tier(synthesis.get("model_tier") or "deep"),
        "thinking_level": normalize_thinking_level(synthesis.get("thinking_level") or "high"),
    }


def render_template(template: str, values: Dict[str, str]) -> str:
    """Safely substitute ``{{param}}`` placeholders without calling str.format()."""
    if not template:
        return ""
    rendered = TEMPLATE_VAR_RE.sub(lambda m: str(values.get(m.group(1), "")), template)
    return re.sub(r"\n{3,}", "\n\n", rendered).strip()


def apply_migration_v15(conn: sqlite3.Connection) -> None:
    """Create the playbooks table and idempotently seed built-in templates."""
    conn.execute(PLAYBOOKS_TABLE_SQL)
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(playbooks)").fetchall()}
    has_v19 = {"origin", "updated_by", "approved_by"}.issubset(cols)
    sql = (
        "INSERT OR IGNORE INTO playbooks(id, name, description, category, title_template, body_template, "
        "default_role, default_priority, default_repo, params_json, steps_json, synthesis_json, "
        + (
            "builtin, created_by, created_at, updated_at, origin, updated_by, approved_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'system', ?, ?, 'system', 'system', 'system')"
            if has_v19
            else "builtin, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'system', ?, ?)"
        )
    )
    now = int(time.time())
    for pb in BUILTIN_PLAYBOOKS:
        conn.execute(sql, (
            pb["id"], pb["name"], pb["description"], pb["category"], pb["title_template"], pb["body_template"],
            pb["default_role"], int(pb["default_priority"]), pb["default_repo"],
            json.dumps(pb["params"]), json.dumps(pb["steps"]),
            json.dumps(pb["synthesis"]) if pb["synthesis"] is not None else None, now, now,
        ))


def _row_to_playbook(row: Any) -> Dict[str, Any]:
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    builtin = bool(row["builtin"])
    def_origin = "system" if builtin else "human"
    origin = str(row["origin"] or def_origin) if "origin" in keys else def_origin
    updated_by = str(row["updated_by"] or "") if "updated_by" in keys else ""
    approved_by = (
        (str(row["approved_by"]) if row["approved_by"] else None)
        if "approved_by" in keys
        else ("system" if builtin else None)
    )
    return {
        "id": str(row["id"]), "name": str(row["name"]),
        "description": str(row["description"] or ""), "category": str(row["category"] or "general"),
        "title_template": str(row["title_template"] or ""), "body_template": str(row["body_template"] or ""),
        "default_role": str(row["default_role"] or "general"),
        "default_priority": int(row["default_priority"] or 3), "default_repo": str(row["default_repo"] or ""),
        "params": json.loads(row["params_json"] or "[]"), "steps": json.loads(row["steps_json"] or "[]"),
        "synthesis": json.loads(row["synthesis_json"]) if row["synthesis_json"] else None,
        "builtin": builtin, "created_by": str(row["created_by"] or "system"),
        "created_at": int(row["created_at"] or 0), "updated_at": int(row["updated_at"] or 0),
        "origin": origin, "updated_by": updated_by, "approved_by": approved_by,
    }


_row_to_dict = _row_to_playbook


def _compute_launch_origin(launcher_origin: str, pb: Dict[str, Any]) -> str:
    try:
        from board import playbook_guards as pg
        return pg.compute_playbook_launch_origin(launcher_origin, pb)
    except (ImportError, AttributeError):
        l_orig = str(launcher_origin or "agent").strip().lower()
        trusted = bool(pb.get("builtin")) or str(pb.get("origin") or "").lower() == "human" or bool(pb.get("approved_by"))
        if l_orig == "human" and trusted:
            return "human"
        return "orchestrator" if l_orig in ("human", "orchestrator") else "agent"


class PlaybookManager:
    """CRUD and DAG-validated launch engine for reusable Swarm Playbooks."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def list_playbooks(self) -> List[Dict[str, Any]]:
        conn = self.store._connect()
        try:
            rows = conn.execute("SELECT * FROM playbooks ORDER BY builtin DESC, name COLLATE NOCASE ASC, id ASC").fetchall()
            return [_row_to_playbook(r) for r in rows]
        finally:
            conn.close()

    def get_playbook(self, playbook_id: str) -> Dict[str, Any]:
        from board.store import BoardError

        pid = (playbook_id or "").strip().lower()
        conn = self.store._connect()
        try:
            row = conn.execute("SELECT * FROM playbooks WHERE id=?", (pid,)).fetchone()
            if not row:
                raise BoardError(f"Playbook '{playbook_id}' not found.", 404)
            return _row_to_playbook(row)
        finally:
            conn.close()

    def create_playbook(
        self, *, playbook_id: str, name: str, steps: List[Dict[str, Any]],
        description: str = "", category: str = "general", title_template: str = "",
        body_template: str = "", default_role: str = "general", default_priority: int = 3,
        default_repo: str = "", params: Optional[List[Dict[str, Any]]] = None,
        synthesis: Optional[Dict[str, Any]] = None, created_by: str = "human",
        origin: str = "human", updated_by: str = "", approved_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        from board import installs as installs_mod
        from board.store import BoardError

        installs_mod.reject_install_request_in_payload({"params": params, "steps": steps, "synthesis": synthesis}, "playbooks")
        pid = _validate_playbook_id(playbook_id)
        clean_name = (name or "").strip()
        if not clean_name:
            raise BoardError("Playbook name is required.", 400)
        clean_role = (default_role or "general").strip() or "general"
        clean_prio = _clamp_priority(default_priority, default=3)
        clean_params = validate_playbook_params(params)
        clean_steps = validate_playbook_steps(steps, default_role=clean_role, default_priority=clean_prio)
        clean_synth = validate_playbook_synthesis(synthesis, default_role=clean_role, default_priority=clean_prio)
        clean_origin = (origin or "human").strip().lower() or "human"
        clean_approved = (str(approved_by).strip() or None) if approved_by is not None else None
        now = int(time.time())
        conn = self.store._connect()
        try:
            if conn.execute("SELECT 1 FROM playbooks WHERE id=?", (pid,)).fetchone():
                raise BoardError(f"Playbook '{pid}' already exists.", 409)
            conn.execute(
                "INSERT INTO playbooks(id, name, description, category, title_template, body_template, "
                "default_role, default_priority, default_repo, params_json, steps_json, synthesis_json, "
                "builtin, created_by, created_at, updated_at, origin, updated_by, approved_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
                (
                    pid, clean_name, (description or "").strip(), _validate_category(category),
                    (title_template or clean_name).strip(), body_template or "",
                    clean_role, clean_prio, (default_repo or "").strip(),
                    json.dumps(clean_params), json.dumps(clean_steps),
                    json.dumps(clean_synth) if clean_synth is not None else None,
                    created_by or "human", now, now, clean_origin, str(updated_by or created_by or ""), clean_approved,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_playbook(pid)

    def update_playbook(self, playbook_id: str, *, updated_by: str = "", approved_by: Any = _UNSET, **fields: Any) -> Dict[str, Any]:
        from board import installs as installs_mod
        from board.store import BoardError

        installs_mod.reject_install_request_in_payload(fields, "playbooks")
        existing = self.get_playbook(playbook_id)
        if existing["builtin"]:
            raise BoardError("Built-in playbooks cannot be modified; duplicate into a custom playbook instead.", 403)
        pid = existing["id"]
        name = str(fields["name"]).strip() if fields.get("name") is not None else existing["name"]
        if not name:
            raise BoardError("Playbook name cannot be empty.", 400)
        default_role = (str(fields["default_role"]).strip() if fields.get("default_role") is not None else existing["default_role"]) or "general"
        default_prio = (
            _clamp_priority(fields["default_priority"], default=existing["default_priority"])
            if "default_priority" in fields and fields["default_priority"] not in (None, "")
            else existing["default_priority"]
        )
        params = validate_playbook_params(fields["params"]) if "params" in fields else existing["params"]
        steps = validate_playbook_steps(fields["steps"], default_role=default_role, default_priority=default_prio) if "steps" in fields else existing["steps"]
        synth = validate_playbook_synthesis(fields["synthesis"], default_role=default_role, default_priority=default_prio) if "synthesis" in fields else existing["synthesis"]
        description = str(fields["description"]).strip() if fields.get("description") is not None else existing["description"]
        category = _validate_category(fields["category"]) if fields.get("category") is not None else existing["category"]
        title_tmpl = str(fields["title_template"]).strip() if fields.get("title_template") is not None else existing["title_template"]
        body_tmpl = str(fields["body_template"]) if fields.get("body_template") is not None else existing["body_template"]
        default_repo = str(fields["default_repo"]).strip() if fields.get("default_repo") is not None else existing["default_repo"]
        eff_updated_by = str(updated_by).strip() if updated_by else existing.get("updated_by", "")
        eff_approved = (
            existing.get("approved_by")
            if approved_by is _UNSET
            else ((str(approved_by).strip() or None) if approved_by is not None else None)
        )
        eff_origin = str(fields["origin"]).strip().lower() if fields.get("origin") else existing.get("origin", "human")
        now = int(time.time())
        conn = self.store._connect()
        try:
            conn.execute(
                "UPDATE playbooks SET name=?, description=?, category=?, title_template=?, body_template=?, "
                "default_role=?, default_priority=?, default_repo=?, params_json=?, steps_json=?, "
                "synthesis_json=?, origin=?, updated_by=?, approved_by=?, updated_at=? WHERE id=?",
                (
                    name, description, category, title_tmpl or name, body_tmpl,
                    default_role, default_prio, default_repo,
                    json.dumps(params), json.dumps(steps),
                    json.dumps(synth) if synth is not None else None,
                    eff_origin, eff_updated_by, eff_approved, now, pid,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_playbook(pid)

    def approve_playbook(self, playbook_id: str, approver: str) -> Dict[str, Any]:
        from board.store import BoardError

        pb = self.get_playbook(playbook_id)
        clean_approver = (approver or "").strip()
        if not clean_approver:
            raise BoardError("approver is required.", 400)
        now = int(time.time())
        conn = self.store._connect()
        try:
            conn.execute("UPDATE playbooks SET approved_by=?, updated_at=? WHERE id=?", (clean_approver, now, pb["id"]))
            conn.commit()
        finally:
            conn.close()
        return self.get_playbook(pb["id"])

    def delete_playbook(self, playbook_id: str) -> Dict[str, Any]:
        from board.store import BoardError

        pb = self.get_playbook(playbook_id)
        if pb["builtin"]:
            raise BoardError("Built-in playbooks cannot be deleted.", 400)
        conn = self.store._connect()
        try:
            conn.execute("DELETE FROM playbooks WHERE id=?", (pb["id"],))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "deleted": pb["id"]}

    def render_plan(
        self, playbook_id: str, *, params: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None, priority: Optional[int] = None,
        repo: Optional[str] = None, parent_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        from board.store import BoardError

        pb = self.get_playbook(playbook_id)
        if params is not None and not isinstance(params, dict):
            raise BoardError("params must be an object mapping parameter names to values.", 400)
        raw_params = params if isinstance(params, dict) else {}
        resolved: Dict[str, str] = {
            "playbook_id": pb["id"], "playbook_name": pb["name"],
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }
        for k, v in raw_params.items():
            if v is not None:
                resolved[str(k)] = str(v).strip()

        eff_role = (role or resolved.get("role") or pb["default_role"] or "general").strip() or "general"
        eff_repo = (repo if repo is not None and repo != "" else (resolved.get("repo") or pb["default_repo"] or "")).strip()
        eff_prio = _clamp_priority(priority, default=pb["default_priority"]) if priority is not None else int(pb["default_priority"])
        resolved["role"], resolved["repo"] = eff_role, eff_repo

        for spec in pb["params"]:
            pname = spec["name"]
            val = resolved.get(pname, "")
            if not val and spec.get("default"):
                val = str(spec["default"]).strip()
                resolved[pname] = val
            if spec.get("required") and not val:
                raise BoardError(f"Missing required playbook parameter '{pname}'.", 400)

        ordered_steps = validate_playbook_steps(pb["steps"], default_role=eff_role, default_priority=eff_prio)
        key_to_idx = {st["key"]: i for i, st in enumerate(ordered_steps)}
        subtasks: List[Dict[str, Any]] = [
            {
                "step_key": st["key"],
                "title": render_template(st["title"], resolved) or st["key"],
                "body": render_template(st["body"], resolved),
                "role": render_template(st["role"], resolved) or eff_role,
                "tier": st["tier"],
                "reviewer_type": st.get("reviewer_type") or "",
                "priority": st["priority"],
                "repo": render_template(st["repo"], resolved) or eff_repo,
                "acceptance": render_template(st.get("acceptance", ""), resolved),
                "assigned_harness": render_template(st.get("assigned_harness", ""), resolved),
                "assigned_worker": render_template(st.get("assigned_worker", ""), resolved),
                "model_tier": st["model_tier"],
                "thinking_level": st["thinking_level"],
                "depends_on_steps": list(st["depends_on_steps"]),
                "depends_on_indices": [key_to_idx[dk] for dk in st["depends_on_steps"]],
            }
            for st in ordered_steps
        ]

        synthesis: Optional[Dict[str, Any]] = None
        if pb["synthesis"]:
            syn = pb["synthesis"]
            synthesis = {
                "title": render_template(syn.get("title", ""), resolved) or f"Synthesize: {pb['name']}",
                "body": render_template(syn.get("body", ""), resolved),
                "role": render_template(syn.get("role", ""), resolved) or eff_role,
                "tier": syn.get("tier", "notify"), "priority": syn.get("priority", eff_prio),
                "repo": eff_repo, "model_tier": syn.get("model_tier", "deep"),
                "thinking_level": syn.get("thinking_level", "high"),
            }

        return {
            "playbook_id": pb["id"], "playbook_name": pb["name"],
            "parent_id": (parent_id or "").strip() or None,
            "title": render_template(pb["title_template"], resolved) or pb["name"],
            "body": render_template(pb["body_template"], resolved),
            "role": eff_role, "priority": eff_prio, "repo": eff_repo,
            "subtasks": subtasks, "synthesis": synthesis, "resolved_params": resolved,
        }

    def launch(
        self, playbook_id: str, *, params: Optional[Dict[str, Any]] = None,
        role: Optional[str] = None, priority: Optional[int] = None,
        repo: Optional[str] = None, parent_id: Optional[str] = None,
        created_by: str = "human", launcher_origin: str = "human",
        identity: Optional[Dict[str, Any]] = None,
        authorize_role_fn: Optional[Callable[[str], bool]] = None,
    ) -> Dict[str, Any]:
        from board import installs as installs_mod
        from board.store import BoardError

        installs_mod.reject_install_request_in_payload(params, "playbooks")
        pb = self.get_playbook(playbook_id)
        plan = self.render_plan(playbook_id, params=params, role=role, priority=priority, repo=repo, parent_id=parent_id)
        if authorize_role_fn is not None:
            if plan["parent_id"]:
                p_role = self.store.get_task_detail(plan["parent_id"])["task"]["role"]
                if not authorize_role_fn(p_role):
                    raise BoardError("Token not authorized for this parent task's role.", 403)
            elif not authorize_role_fn(plan["role"]):
                raise BoardError(f"Token not authorized to launch playbook in role '{plan['role']}'.", 403)
            for st in plan["subtasks"]:
                if not authorize_role_fn(st["role"]):
                    raise BoardError(f"Token not authorized to create subtask in role '{st['role']}'.", 403)
            if plan["synthesis"] and not authorize_role_fn(plan["synthesis"]["role"]):
                raise BoardError(f"Token not authorized to create synthesis task in role '{plan['synthesis']['role']}'.", 403)

        effective_origin = _compute_launch_origin(launcher_origin, pb)
        swarm_subtasks = [{k: v for k, v in st.items() if k != "depends_on_steps"} for st in plan["subtasks"]]
        res = self.store.spawn_swarm(
            parent_id=plan["parent_id"], title=plan["title"], body=plan["body"],
            role=plan["role"], priority=plan["priority"], repo=plan["repo"],
            subtasks=swarm_subtasks, synthesis=plan["synthesis"],
            created_by=created_by, origin=effective_origin, identity=identity,
        )
        res["playbook_id"] = plan["playbook_id"]
        res["playbook_name"] = plan["playbook_name"]
        res["resolved_params"] = plan["resolved_params"]
        return res
