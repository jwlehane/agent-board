"""board/swarms.py — Parallel subagent swarm spawning and model-tier/thinking resolution (stdlib only)."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from board.workflows import set_dependencies_conn

VALID_MODEL_TIERS: Tuple[str, ...] = ("auto", "fast", "standard", "deep")
VALID_THINKING_LEVELS: Tuple[str, ...] = ("auto", "low", "medium", "high")
MAX_SWARM_SUBTASKS = 16


def normalize_model_tier(val: Optional[str]) -> str:
    """Normalize and validate model_tier; None/empty defaults to 'auto'."""
    raw = str(val or "").strip().lower()
    if not raw:
        return "auto"
    if raw not in VALID_MODEL_TIERS:
        from board.store import BoardError

        raise BoardError(f"Invalid model_tier '{val}'. Must be one of: {', '.join(VALID_MODEL_TIERS)}.", 400)
    return raw


def normalize_thinking_level(val: Optional[str]) -> str:
    """Normalize and validate thinking_level; None/empty defaults to 'auto'."""
    raw = str(val or "").strip().lower()
    if not raw:
        return "auto"
    if raw not in VALID_THINKING_LEVELS:
        from board.store import BoardError

        raise BoardError(f"Invalid thinking_level '{val}'. Must be one of: {', '.join(VALID_THINKING_LEVELS)}.", 400)
    return raw


def resolve_tier_and_thinking(
    model_tier: Optional[str],
    thinking_level: Optional[str],
    *,
    priority: int = 1,
    trust_tier: str = "notify",
    claim_kind: str = "build",
) -> Tuple[str, str]:
    """Resolve explicit or 'auto' model_tier and thinking_level into effective values."""
    raw_mt = str(model_tier or "").strip().lower()
    raw_tl = str(thinking_level or "").strip().lower()
    mt = raw_mt if raw_mt in VALID_MODEL_TIERS else "auto"
    tl = raw_tl if raw_tl in VALID_THINKING_LEVELS else "auto"
    try:
        prio = int(priority)
    except (TypeError, ValueError):
        prio = 1
    trust = str(trust_tier or "notify").strip().lower()
    kind = str(claim_kind or "build").strip().lower()
    if mt == "auto":
        mt = "deep" if (kind == "review" or trust in ("gate", "pair") or prio >= 4) else ("standard" if prio in (2, 3) else "fast")
    if tl == "auto":
        tl = "high" if (kind == "review" or trust == "gate" or prio >= 4) else ("medium" if (trust == "pair" or prio in (2, 3)) else "low")
    return mt, tl


def _attach_effective_tiers(task: Dict[str, Any]) -> None:
    raw_mt = str(task.get("model_tier") or "").strip().lower()
    raw_tl = str(task.get("thinking_level") or "").strip().lower()
    mt = raw_mt if raw_mt in VALID_MODEL_TIERS else "auto"
    tl = raw_tl if raw_tl in VALID_THINKING_LEVELS else "auto"
    task["model_tier"], task["thinking_level"] = mt, tl
    eff_mt, eff_tl = resolve_tier_and_thinking(mt, tl, priority=task.get("priority", 1), trust_tier=str(task.get("tier") or "notify"))
    task["effective_model_tier"], task["effective_thinking_level"] = eff_mt, eff_tl


def enrich_subtasks_conn(conn: sqlite3.Connection, tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Attach model/thinking defaults, effective tiers, and subtasks_summary counts."""
    if not tasks:
        return tasks
    task_ids = [str(t["id"]) for t in tasks if t.get("id")]
    summaries: Dict[str, Dict[str, int]] = {}
    if task_ids:
        ph = ",".join("?" for _ in task_ids)
        rows = conn.execute(
            f"SELECT parent_id, status, COUNT(*) AS cnt FROM tasks WHERE parent_id IN ({ph}) GROUP BY parent_id, status",
            task_ids,
        ).fetchall()
        for r in rows:
            pid, status, cnt = str(r["parent_id"]), str(r["status"] or ""), int(r["cnt"] or 0)
            entry = summaries.setdefault(pid, {"total": 0, "done": 0, "running": 0, "blocked": 0})
            entry["total"] += cnt
            if status in ("done", "archived"):
                entry["done"] += cnt
            elif status == "running":
                entry["running"] += cnt
            elif status == "blocked":
                entry["blocked"] += cnt
    for t in tasks:
        _attach_effective_tiers(t)
        found = summaries.get(str(t.get("id") or ""))
        t["subtasks_summary"] = dict(found) if found is not None else {"total": 0, "done": 0, "running": 0, "blocked": 0}
    return tasks


def list_subtasks_conn(conn: sqlite3.Connection, parent_id: str) -> List[Dict[str, Any]]:
    """List direct child subtasks for parent_id ordered by creation time."""
    rows = conn.execute(
        "SELECT id, parent_id, title, status, role, tier, priority, assigned_harness, "
        "assigned_worker, model_tier, thinking_level, branch_name, created_at, updated_at "
        "FROM tasks WHERE parent_id=? ORDER BY created_at ASC, id ASC",
        (parent_id,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        _attach_effective_tiers(item)
        out.append(item)
    return out


def _clamp_priority(raw: Any, default: int) -> int:
    if raw is None or raw == "":
        return max(0, min(5, default))
    if isinstance(raw, bool):
        from board.store import BoardError

        raise BoardError("priority must be an integer between 0 and 5.", 400)
    try:
        return max(0, min(5, int(raw)))
    except (TypeError, ValueError):
        from board.store import BoardError

        raise BoardError(f"Invalid priority '{raw}'. Must be an integer between 0 and 5.", 400)


def _dedupe(items: List[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _parse_dep_list(raw: Any, label: str = "depends_on") -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return _dedupe([x.strip() for x in raw.split(",") if x.strip()])
    if isinstance(raw, list):
        return _dedupe([str(x).strip() for x in raw if str(x).strip()])
    from board.store import BoardError

    raise BoardError(f"{label} must be a list of task IDs or comma-separated string.", 400)


def _create_node_conn(
    store: Any,
    conn: sqlite3.Connection,
    *,
    parent_id: Optional[str],
    title: str,
    body: str,
    role: str,
    tier: str,
    priority: int,
    repo: str,
    branch_name: str,
    acceptance: str,
    created_by: str,
    assigned_harness: Optional[str],
    assigned_worker: Optional[str],
    model_tier: str,
    thinking_level: str,
    deps: List[str],
    now: int,
    gate_events: List[Dict[str, Any]],
    workspace: str = "",
    origin: str = "human",
    identity: Optional[Dict[str, Any]] = None,
    step_key: str = "",
    reviewer_type: str = "",
    required_capabilities: Any = None,
    extra_event: Optional[Dict[str, Any]] = None,
) -> str:
    from board import profiles as profiles_mod
    from board.lead_policy import enforce_creation_policy_conn

    task_id = "t_" + secrets.token_hex(5)
    req_caps = profiles_mod.normalize_cap_list(required_capabilities, "requires") if required_capabilities is not None else []
    c_origin, root_id, generation = profiles_mod.compute_origin_trail_conn(conn, task_id, origin=origin, parent_id=parent_id)
    tier = enforce_creation_policy_conn(
        conn, identity=identity, origin=c_origin, author=created_by, parent_id=parent_id,
        root_id=root_id, generation=generation, role=role, tier=tier,
        assigned_worker=assigned_worker or "", assigned_harness=assigned_harness or "",
        allow_metered=False, batch_size=1, now=now,
    )
    eff_rt = (reviewer_type or "").strip() if tier == "pair" else ""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    conn.execute(
        "INSERT INTO tasks(id, parent_id, title, body, status, role, tier, priority, repo, "
        "branch_name, acceptance, created_by, assigned_harness, assigned_worker, reviewer_type, "
        "model_tier, thinking_level, origin, root_id, generation, created_at, updated_at, status_changed_at) "
        "VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id, parent_id, title, body, role, tier, priority, repo, branch_name,
            acceptance, created_by, assigned_harness or None, assigned_worker or None, eff_rt or None,
            model_tier, thinking_level, c_origin, root_id, generation, now, now, now,
        ),
    )
    ws_clean = (workspace or "").strip()[:64]
    if ws_clean and "workspace" in cols:
        conn.execute("UPDATE tasks SET workspace=? WHERE id=?", (ws_clean, task_id))
    sk_clean = (step_key or "").strip()[:64]
    if sk_clean and "step_key" in cols:
        conn.execute("UPDATE tasks SET step_key=? WHERE id=?", (sk_clean, task_id))
    if req_caps and "required_capabilities_json" in cols:
        conn.execute("UPDATE tasks SET required_capabilities_json=? WHERE id=?", (json.dumps(req_caps), task_id))
    if deps:
        set_dependencies_conn(conn, task_id, deps)
    ev: Dict[str, Any] = {
        "role": role, "tier": tier, "priority": priority, "by": created_by,
        "assigned_harness": assigned_harness, "assigned_worker": assigned_worker,
        "model_tier": model_tier, "thinking_level": thinking_level,
        "origin": c_origin, "root_id": root_id, "generation": generation,
    }
    if parent_id:
        ev["parent_id"] = parent_id
    if extra_event:
        ev.update(extra_event)
    store._log_event(conn, task_id, "created", ev)
    if tier == "gate":
        gate_events.append({
            "task_id": task_id, "title": title, "role": role,
            "tier": "gate", "priority": priority, "created_by": created_by,
        })
    return task_id


def _spec_fields(
    store: Any,
    conn: sqlite3.Connection,
    spec: Dict[str, Any],
    *,
    label: str,
    default_role: str,
    default_repo: str,
    default_priority: int,
    default_mt: str,
    default_tl: str,
    default_workspace: str = "",
    fallback_title: str = "",
    is_human_caller: bool = True,
) -> Dict[str, Any]:
    from board import hygiene_and_reroute as hr_mod
    from board.lead_policy import VALID_TIERS, resolve_create_tier_conn
    from board.store import BoardError

    title = hr_mod.strip_url_query_strings(spec.get("title") or "").strip() or hr_mod.strip_url_query_strings(fallback_title)
    if not title:
        raise BoardError(f"{label}.title is required.", 400)
    role, alias_tf = hr_mod.resolve_lane_transform_conn(conn, str(spec.get("role") or "").strip() or default_role)
    tier_exp = "tier" in spec and spec.get("tier") not in (None, "")
    raw_tier = str(spec.get("tier") or "notify").strip().lower()
    if tier_exp and raw_tier not in VALID_TIERS:
        raise BoardError(f"Invalid tier '{raw_tier}' in {label}. Must be one of: {', '.join(sorted(VALID_TIERS))}.", 400)
    tier = resolve_create_tier_conn(conn, role, raw_tier, is_human_caller=is_human_caller, tier_explicit=tier_exp)
    raw_h = spec.get("assigned_harness") if spec.get("assigned_harness") is not None else spec.get("agent_type")
    eff_h = str(raw_h or "") or alias_tf.get("assigned_harness", "")
    canon_h, canon_w, _ = store._resolve_assignment_conn(conn, role, eff_h, str(spec.get("assigned_worker") or ""))
    canon_rt, _ = store._resolve_reviewer_type_conn(conn, role, tier, str(spec.get("reviewer_type") or ""))
    from board import profiles as profiles_mod, reliability as rel_mod
    _, req_caps = rel_mod.extract_body_requires(spec)
    if canon_w:
        profiles_mod.assert_worker_assignment_allowed_conn(
            conn, canon_w, {"role": role, "required_capabilities_json": json.dumps(req_caps or [])}
        )
    return {
        "title": title,
        "body": hr_mod.strip_url_query_strings(spec.get("body") or ""),
        "role": role,
        "tier": tier,
        "priority": _clamp_priority(spec.get("priority"), default=default_priority),
        "repo": hr_mod.strip_url_query_strings(spec.get("repo") or "").strip() or default_repo,
        "workspace": str(spec.get("workspace") or "").strip()[:64] or default_workspace,
        "branch_name": str(spec.get("branch_name") or "").strip(),
        "acceptance": hr_mod.strip_url_query_strings(spec.get("acceptance") or ""),
        "assigned_harness": canon_h,
        "assigned_worker": canon_w,
        "reviewer_type": canon_rt,
        "step_key": str(spec.get("step_key") or "").strip()[:64],
        "required_capabilities": req_caps,
        "model_tier": normalize_model_tier(spec.get("model_tier") or default_mt),
        "thinking_level": normalize_thinking_level(spec.get("thinking_level") or default_tl),
    }


def spawn_swarm_conn(
    store: Any,
    conn: sqlite3.Connection,
    *,
    parent_id: Optional[str] = None,
    title: str = "",
    body: str = "",
    role: str = "general",
    priority: int = 3,
    repo: str = "",
    workspace: str = "",
    subtasks: List[Dict[str, Any]],
    synthesis: Optional[Dict[str, Any]] = None,
    created_by: str = "human",
    origin: str = "human",
    identity: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create a goal parent (if needed), parallel subtasks, and optional synthesis card."""
    from board import hygiene_and_reroute as hr_mod
    from board import installs as installs_mod
    from board.store import BoardError

    installs_mod.reject_install_request_in_payload({"subtasks": subtasks, "synthesis": synthesis}, "swarms")
    if not isinstance(subtasks, list) or not (1 <= len(subtasks) <= MAX_SWARM_SUBTASKS):
        raise BoardError(f"subtasks must be a list of 1 to {MAX_SWARM_SUBTASKS} items.", 400)
    if synthesis is not None and not isinstance(synthesis, dict):
        raise BoardError("synthesis must be an object.", 400)

    is_human_caller = identity is None or str(origin or "human") == "human" or bool(identity.get("human"))
    now = int(time.time())
    gate_events: List[Dict[str, Any]] = []
    parent_clean = (parent_id or "").strip()
    ws_override = (workspace or "").strip()[:64]
    if parent_clean:
        p_row = conn.execute("SELECT * FROM tasks WHERE id=?", (parent_clean,)).fetchone()
        if not p_row:
            raise BoardError(f"Parent task '{parent_clean}' not found.", 404)
        eff_parent_id = parent_clean
        parent_title = str(p_row["title"] or "")
        parent_role = str(p_row["role"] or "general")
        parent_repo = str(p_row["repo"] or "")
        default_ws = ws_override or (str(p_row["workspace"] or "") if "workspace" in p_row.keys() else "")
        eff_parent_priority = _clamp_priority(p_row["priority"], default=3)
    else:
        parent_title = hr_mod.strip_url_query_strings(title or "").strip()
        if not parent_title:
            raise BoardError("title is required when parent_id is not provided.", 400)
        parent_role, parent_tf = hr_mod.resolve_lane_transform_conn(conn, (role or "general").strip() or "general")
        parent_repo = hr_mod.strip_url_query_strings(repo or "").strip()
        default_ws = ws_override
        eff_parent_priority = _clamp_priority(priority, default=3)
        eff_parent_id = _create_node_conn(
            store, conn, parent_id=None, title=parent_title, body=hr_mod.strip_url_query_strings(body or ""), role=parent_role,
            tier="notify", priority=eff_parent_priority, repo=parent_repo, branch_name="",
            acceptance="", created_by=created_by, assigned_harness=parent_tf.get("assigned_harness") or None, assigned_worker=None,
            model_tier="deep", thinking_level="high", deps=[], now=now, gate_events=gate_events,
            workspace=default_ws, origin=origin, identity=identity,
        )

    default_repo = parent_repo or (repo or "").strip()
    created_child_ids: List[str] = []
    comment_lines: List[str] = []

    for idx, spec in enumerate(subtasks):
        if not isinstance(spec, dict):
            raise BoardError(f"subtasks[{idx}] must be an object.", 400)
        fields = _spec_fields(
            store, conn, spec, label=f"subtasks[{idx}]", default_role=parent_role,
            default_repo=default_repo, default_priority=2, default_mt="auto", default_tl="auto",
            default_workspace=default_ws, is_human_caller=is_human_caller,
        )
        raw_indices = spec.get("depends_on_indices")
        idx_deps: List[str] = []
        if raw_indices is not None:
            if not isinstance(raw_indices, list):
                raise BoardError(f"subtasks[{idx}].depends_on_indices must be a list of integers.", 400)
            for j in raw_indices:
                if isinstance(j, bool) or not isinstance(j, int) or j < 0 or j >= idx:
                    raise BoardError(f"Invalid depends_on_indices entry '{j}' in subtasks[{idx}]; must be in [0, {idx - 1}].", 400)
                idx_deps.append(created_child_ids[j])
        deps = _dedupe(_parse_dep_list(spec.get("depends_on"), f"subtasks[{idx}].depends_on") + idx_deps)
        child_id = _create_node_conn(
            store, conn, parent_id=eff_parent_id, created_by=created_by, deps=deps,
            now=now, gate_events=gate_events, origin=origin, identity=identity, **fields,
        )
        created_child_ids.append(child_id)
        comment_lines.append(f"- {child_id} [{fields['role']}] ({fields['model_tier']}/{fields['thinking_level']}): {fields['title']}")

    synth_id: Optional[str] = None
    if synthesis:
        sf = _spec_fields(
            store, conn, synthesis, label="synthesis", default_role=parent_role, default_repo=default_repo,
            default_priority=max(2, eff_parent_priority), default_mt="deep", default_tl="high",
            default_workspace=default_ws, fallback_title=f"Synthesize: {parent_title}", is_human_caller=is_human_caller,
        )
        synth_deps = _dedupe(created_child_ids + _parse_dep_list(synthesis.get("depends_on"), "synthesis.depends_on"))
        synth_id = _create_node_conn(
            store, conn, parent_id=eff_parent_id, created_by=created_by, deps=synth_deps,
            now=now, gate_events=gate_events, origin=origin, identity=identity, extra_event={"synthesis": True}, **sf,
        )
        comment_lines.append(f"- {synth_id} [{sf['role']}] ({sf['model_tier']}/{sf['thinking_level']}) [synthesis]: {sf['title']}")

    if not parent_clean:
        set_dependencies_conn(conn, eff_parent_id, [synth_id] if synth_id else created_child_ids)

    store._log_event(
        conn, eff_parent_id, "swarm_spawned",
        {"parent_id": eff_parent_id, "children": created_child_ids, "synthesis_id": synth_id, "by": created_by},
    )
    comment_body = f"[Swarm] Spawned {len(created_child_ids)} subtask(s):\n" + "\n".join(comment_lines)
    conn.execute(
        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (eff_parent_id, created_by or "human", comment_body, now),
    )
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, eff_parent_id))

    fetch_ids = [eff_parent_id] + created_child_ids + ([synth_id] if synth_id else [])
    ph = ",".join("?" for _ in fetch_ids)
    raw_rows = [dict(r) for r in conn.execute(f"SELECT * FROM tasks WHERE id IN ({ph})", fetch_ids).fetchall()]
    enriched = {str(t["id"]): t for t in store._enrich_tasks(conn, raw_rows, now=now)}
    return {
        "ok": True,
        "parent_id": eff_parent_id,
        "parent": enriched.get(eff_parent_id),
        "children": [enriched[cid] for cid in created_child_ids if cid in enriched],
        "synthesis": enriched.get(synth_id) if synth_id else None,
        "gate_events": gate_events,
    }


def _parse_subtask_flag(raw: str) -> Dict[str, Any]:
    from board.store import BoardError

    text = (raw or "").strip()
    if ":" not in text:
        raise BoardError(f"Invalid --subtask '{raw}'. Expected 'role:model_tier:title' or 'role:title'.", 400)
    parts3 = text.split(":", 2)
    if len(parts3) == 3 and parts3[1].strip().lower() in VALID_MODEL_TIERS:
        role_s, mt_s, title_s = parts3[0].strip(), parts3[1].strip().lower(), parts3[2].strip()
        if not title_s:
            raise BoardError(f"Subtask title cannot be empty in '{raw}'.", 400)
        return {"role": role_s or "general", "model_tier": mt_s, "title": title_s}
    role_s, title_s = text.split(":", 1)
    if not title_s.strip():
        raise BoardError(f"Subtask title cannot be empty in '{raw}'.", 400)
    return {"role": role_s.strip() or "general", "title": title_s.strip()}


def add_swarm_subparsers(sub: Any) -> None:
    """Register task edit and swarm CLI subcommands."""
    sp_upd = sub.add_parser("edit", aliases=["task-update"], help="Update task fields, routing, model/thinking tiers, or parent")
    sp_upd.add_argument("task_id")
    for flag in ("--title", "--body", "--role", "--tier", "--acceptance", "--repo", "--branch", "--workspace", "--remote-ref", "--agent-type", "--worker", "--depends-on", "--requires", "--model-tier", "--thinking", "--parent"):
        sp_upd.add_argument(flag, default=None)
    sp_upd.add_argument("--priority", type=int, default=None)

    sp_sw = sub.add_parser("swarm", help="Spawn parallel child subtasks and optional synthesis card")
    sp_sw.add_argument("--parent", default=None)
    sp_sw.add_argument("--title", default="")
    sp_sw.add_argument("--body", default="")
    sp_sw.add_argument("--role", default="general")
    sp_sw.add_argument("--priority", type=int, default=3)
    sp_sw.add_argument("--repo", default="")
    sp_sw.add_argument("--workspace", default="")
    sp_sw.add_argument("--subtasks-json", default="")
    sp_sw.add_argument("--subtask", action="append", default=[], help="Format: role:model_tier:title or role:title")
    sp_sw.add_argument("--synthesis-title", default="")
    sp_sw.add_argument("--synthesis-role", default="")


def run_swarm_cli(args: Any, store: Any, client: Any) -> int:
    """Execute 'edit'/'task-update' or 'swarm' CLI subcommands via HTTP client or local store."""
    from board.store import BoardError

    if args.cmd in ("edit", "task-update"):
        mapping = (
            ("title", "title"), ("body", "body"), ("role", "role"), ("priority", "priority"),
            ("tier", "tier"), ("acceptance", "acceptance"), ("repo", "repo"), ("branch", "branch_name"),
            ("workspace", "workspace"), ("remote_ref", "remote_ref"),
            ("agent_type", "assigned_harness"), ("worker", "assigned_worker"), ("depends_on", "depends_on"),
            ("requires", "requires"), ("model_tier", "model_tier"), ("thinking", "thinking_level"), ("parent", "parent_id"),
        )
        payload = {key: val for attr, key in mapping if (val := getattr(args, attr, None)) is not None}
        if client is not None:
            res = client._req("PATCH", f"/api/tasks/{quote(args.task_id, safe='')}", body=payload)
        else:
            kwargs = dict(payload)
            if "depends_on" in kwargs:
                kwargs["has_depends_on"] = True
            if "parent_id" in kwargs:
                kwargs["has_parent_id"] = True
            res = store.update_task(args.task_id, **kwargs)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "swarm":
        subtasks: List[Dict[str, Any]] = []
        if args.subtasks_json:
            try:
                parsed = json.loads(args.subtasks_json)
            except ValueError as exc:
                raise BoardError(f"Invalid JSON for --subtasks-json: {exc}", 400)
            if not isinstance(parsed, list):
                raise BoardError("--subtasks-json must decode to a JSON list.", 400)
            subtasks.extend(parsed)
        subtasks.extend(_parse_subtask_flag(raw_st) for raw_st in (args.subtask or []))
        synthesis: Optional[Dict[str, Any]] = None
        if args.synthesis_title or args.synthesis_role:
            synthesis = {}
            if args.synthesis_title:
                synthesis["title"] = args.synthesis_title
            if args.synthesis_role:
                synthesis["role"] = args.synthesis_role
        payload = {
            "parent_id": args.parent, "title": args.title, "body": args.body, "role": args.role,
            "priority": args.priority, "repo": args.repo, "subtasks": subtasks, "synthesis": synthesis,
        }
        if args.workspace:
            payload["workspace"] = args.workspace
        res = client._req("POST", "/api/swarms", body=payload) if client is not None else store.spawn_swarm(**payload)
        print(json.dumps(res, indent=2))
        return 0

    raise BoardError(f"Unsupported swarm command '{args.cmd}'.", 400)
