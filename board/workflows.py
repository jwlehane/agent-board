"""board/workflows.py — Task DAG dependencies, card editing, and dead-end memory (stdlib only)."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, List, Optional


def _normalize_dep_ids(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        from board.store import BoardError

        raise BoardError("depends_on must be a list of task IDs or comma-separated string.", 400)
    out: List[str] = []
    seen = set()
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _creates_cycle(conn: sqlite3.Connection, task_id: str, candidate_upstreams: List[str]) -> bool:
    """Return True if setting task_id -> candidate_upstreams introduces a cycle."""
    # Walk upstream from candidate_upstreams; reaching task_id means a cycle.
    stack = list(candidate_upstreams)
    visited = set()
    while stack:
        cur = stack.pop()
        if cur == task_id:
            return True
        if cur in visited:
            continue
        visited.add(cur)
        rows = conn.execute(
            "SELECT depends_on_id FROM task_dependencies WHERE task_id=?",
            (cur,),
        ).fetchall()
        for r in rows:
            stack.append(str(r[0]))
    return False


def set_dependencies_conn(conn: sqlite3.Connection, task_id: str, depends_on: Any) -> List[str]:
    """Validate and replace dependencies for task_id inside an active transaction."""
    from board.store import BoardError

    dep_ids = _normalize_dep_ids(depends_on)
    if task_id in dep_ids:
        raise BoardError("A task cannot depend on itself.", 400)

    for dep_id in dep_ids:
        exists = conn.execute("SELECT 1 FROM tasks WHERE id=?", (dep_id,)).fetchone()
        if not exists:
            raise BoardError(f"Dependency task '{dep_id}' not found.", 404)

    if dep_ids and _creates_cycle(conn, task_id, dep_ids):
        raise BoardError("Dependency rejected: creates a circular dependency cycle.", 400)

    now = int(time.time())
    conn.execute("DELETE FROM task_dependencies WHERE task_id=?", (task_id,))
    for dep_id in dep_ids:
        conn.execute(
            "INSERT INTO task_dependencies(task_id, depends_on_id, created_at) VALUES (?, ?, ?)",
            (task_id, dep_id, now),
        )
    return dep_ids


def enrich_dependencies_conn(conn: sqlite3.Connection, tasks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Attach depends_on, unmet_dependencies, blocks, and upstream_handoffs to task dicts."""
    if not tasks:
        return tasks

    task_ids = [str(t["id"]) for t in tasks if t.get("id")]
    if not task_ids:
        return tasks

    placeholders = ",".join("?" for _ in task_ids)
    # Upstream edges: task_id waits on depends_on_id
    up_rows = conn.execute(
        f"""
        SELECT d.task_id, d.depends_on_id, u.title, u.status
        FROM task_dependencies d
        LEFT JOIN tasks u ON u.id = d.depends_on_id
        WHERE d.task_id IN ({placeholders})
        ORDER BY d.created_at ASC
        """,
        task_ids,
    ).fetchall()

    # Downstream edges: downstream task_id waits on this task
    down_rows = conn.execute(
        f"""
        SELECT depends_on_id, task_id
        FROM task_dependencies
        WHERE depends_on_id IN ({placeholders})
        ORDER BY created_at ASC
        """,
        task_ids,
    ).fetchall()

    deps_by_task: Dict[str, List[str]] = {}
    unmet_by_task: Dict[str, List[Dict[str, str]]] = {}
    completed_upstreams = set()
    for r in up_rows:
        tid = str(r["task_id"])
        uid = str(r["depends_on_id"])
        ust = str(r["status"] or "missing")
        utitle = str(r["title"] or "")
        deps_by_task.setdefault(tid, []).append(uid)
        if ust not in ("done", "archived"):
            unmet_by_task.setdefault(tid, []).append({"id": uid, "title": utitle, "status": ust})
        else:
            completed_upstreams.add(uid)

    blocks_by_task: Dict[str, List[str]] = {}
    for r in down_rows:
        blocks_by_task.setdefault(str(r["depends_on_id"]), []).append(str(r["task_id"]))

    handoff_by_upstream: Dict[str, Dict[str, Any]] = {}
    if completed_upstreams:
        up_list = list(completed_upstreams)
        u_ph = ",".join("?" for _ in up_list)
        h_rows = conn.execute(
            f"""
            SELECT h.task_id, h.author, h.harness, h.observation, h.conclusion, h.artifacts, h.created_at, t.title
            FROM handoffs h
            JOIN tasks t ON t.id = h.task_id
            WHERE h.task_id IN ({u_ph})
            ORDER BY h.id DESC
            """,
            up_list,
        ).fetchall()
        for hr in h_rows:
            uid = str(hr["task_id"])
            if uid not in handoff_by_upstream:
                handoff_by_upstream[uid] = {
                    "task_id": uid,
                    "title": str(hr["title"] or ""),
                    "author": str(hr["author"] or ""),
                    "harness": str(hr["harness"] or ""),
                    "observation": str(hr["observation"] or ""),
                    "conclusion": str(hr["conclusion"] or ""),
                    "artifacts": str(hr["artifacts"] or ""),
                    "created_at": int(hr["created_at"] or 0),
                }

    for t in tasks:
        tid = str(t.get("id") or "")
        deps = deps_by_task.get(tid, [])
        t["depends_on"] = deps
        t["unmet_dependencies"] = unmet_by_task.get(tid, [])
        t["blocks"] = blocks_by_task.get(tid, [])
        t["upstream_handoffs"] = [handoff_by_upstream[u] for u in deps if u in handoff_by_upstream]

    return tasks


def find_newly_unblocked_conn(conn: sqlite3.Connection, completed_task_id: str) -> List[Dict[str, str]]:
    """Return downstream ready tasks whose remaining unmet dependencies dropped to zero."""
    rows = conn.execute(
        """
        SELECT t.id, t.title, t.role
        FROM task_dependencies d
        JOIN tasks t ON t.id = d.task_id
        WHERE d.depends_on_id = ?
          AND t.status = 'ready'
          AND NOT EXISTS (
              SELECT 1
              FROM task_dependencies d2
              JOIN tasks up ON up.id = d2.depends_on_id
              WHERE d2.task_id = t.id
                AND up.status NOT IN ('done', 'archived')
          )
        """,
        (completed_task_id,),
    ).fetchall()
    return [{"id": str(r["id"]), "title": str(r["title"]), "role": str(r["role"])} for r in rows]


def _creates_parent_cycle(conn: sqlite3.Connection, task_id: str, candidate_parent_id: str) -> bool:
    """Return True if assigning candidate_parent_id as task_id's parent creates a cycle."""
    cur: Optional[str] = candidate_parent_id
    visited = set()
    while cur:
        if cur == task_id:
            return True
        if cur in visited:
            return False
        visited.add(cur)
        row = conn.execute("SELECT parent_id FROM tasks WHERE id=?", (cur,)).fetchone()
        cur = str(row[0]) if row and row[0] else None
    return False


def update_task_conn(
    store: Any,
    conn: sqlite3.Connection,
    task_id: str,
    *,
    role: Optional[str] = None,
    title: Optional[str] = None,
    body: Optional[str] = None,
    priority: Optional[int] = None,
    tier: Optional[str] = None,
    acceptance: Optional[str] = None,
    repo: Optional[str] = None,
    branch_name: Optional[str] = None,
    workspace: Optional[str] = None,
    remote_ref: Optional[str] = None,
    parent_id: Optional[str] = None,
    has_parent_id: bool = False,
    model_tier: Optional[str] = None,
    thinking_level: Optional[str] = None,
    assigned_harness: Optional[str] = None,
    assigned_worker: Optional[str] = None,
    depends_on: Any = None,
    has_depends_on: bool = False,
    required_capabilities: Any = None,
    min_size: Optional[str] = None,
    allow_metered: Any = None,
    max_cost_usd: Any = None,
    has_max_cost_usd: bool = False,
    install_request: Any = None,
    has_install_request: bool = False,
    install_requested_by: str = "",
    install_requested_origin: str = "",
    needs_admin: Any = None,
    has_needs_admin: bool = False,
    admin_requested_by: str = "",
    admin_requested_origin: str = "",
    author: str = "human",
    is_human: bool = False,
) -> Dict[str, Any]:
    """Update editable fields, lane routing, and dependencies with gate-approval safety."""
    from board import admin_cards as admin_cards_mod
    from board import hygiene_and_reroute as hr_mod
    from board import installs as installs_mod
    from board import profiles as profiles_mod
    from board.auth_guards import check_tier_downgrade
    from board.store import BoardError, VALID_TIERS
    from board.swarms import normalize_model_tier, normalize_thinking_level

    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise BoardError(f"Task '{task_id}' not found.", 404)
    if str(row["status"] or "") == "running":
        raise BoardError(f"Task '{task_id}' is currently running and cannot be modified via PATCH.", 409)

    now = int(time.time())
    warnings: List[str] = []
    changes: List[str] = []

    new_role = str(row["role"])
    alias_tf: Dict[str, str] = {}
    if role is not None:
        raw_role = role.strip()
        if not raw_role:
            raise BoardError("role cannot be empty.", 400)
        resolved, alias_tf = hr_mod.resolve_lane_transform_conn(conn, raw_role)
        if resolved != new_role:
            changes.append(f"lane {new_role} -> {resolved}")
            new_role = resolved
            warnings.extend(store._check_lane_defined_conn(conn, new_role))

    new_title = str(row["title"])
    if title is not None:
        t_clean = hr_mod.strip_url_query_strings(title).strip()
        if not t_clean:
            raise BoardError("title cannot be empty.", 400)
        if t_clean != new_title:
            new_title = t_clean
            changes.append("title updated")

    new_body = str(row["body"] or "")
    if body is not None:
        b_clean = hr_mod.strip_url_query_strings(body)
        if b_clean != new_body:
            new_body = b_clean
            changes.append("body updated")

    new_priority = int(row["priority"])
    if priority is not None:
        p_clean = max(0, min(5, int(priority)))
        if p_clean != new_priority:
            changes.append(f"priority {new_priority} -> {p_clean}")
            new_priority = p_clean

    old_tier = str(row["tier"])
    new_tier = old_tier
    if tier is not None:
        t_low = tier.strip().lower()
        if t_low not in VALID_TIERS:
            raise BoardError(f"Invalid tier '{tier}'. Must be one of: {', '.join(sorted(VALID_TIERS))}.", 400)
        check_tier_downgrade(old_tier, t_low, is_human=is_human)
        if t_low != new_tier:
            changes.append(f"tier {new_tier} -> {t_low}")
            new_tier = t_low

    new_acceptance = str(row["acceptance"] or "")
    if acceptance is not None:
        a_clean = hr_mod.strip_url_query_strings(acceptance)
        if a_clean != new_acceptance:
            new_acceptance = a_clean
            changes.append("acceptance updated")

    new_repo = str(row["repo"] or "")
    if repo is not None:
        r_clean = hr_mod.strip_url_query_strings(repo).strip()
        if r_clean != new_repo:
            new_repo = r_clean
            changes.append(f"repo -> {new_repo or '(none)'}")

    new_branch = str(row["branch_name"] or "")
    if branch_name is not None and branch_name.strip() != new_branch:
        new_branch = branch_name.strip()
        changes.append(f"branch -> {new_branch or '(none)'}")

    new_parent_id = row["parent_id"] if "parent_id" in row.keys() else None
    if has_parent_id:
        p_clean = (parent_id or "").strip() or None
        if p_clean == task_id:
            raise BoardError("A task cannot be its own parent.", 400)
        if p_clean is not None:
            if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (p_clean,)).fetchone():
                raise BoardError(f"Parent task '{p_clean}' not found.", 404)
            if _creates_parent_cycle(conn, task_id, p_clean):
                raise BoardError("Parent update rejected: creates a circular parent cycle.", 400)
        if p_clean != new_parent_id:
            new_parent_id = p_clean
            changes.append(f"parent -> {new_parent_id or '(none)'}")

    new_model_tier = str(row["model_tier"] or "auto") if "model_tier" in row.keys() else "auto"
    if model_tier is not None:
        mt_clean = normalize_model_tier(model_tier)
        if mt_clean != new_model_tier:
            changes.append(f"model_tier {new_model_tier} -> {mt_clean}")
            new_model_tier = mt_clean

    new_thinking = str(row["thinking_level"] or "auto") if "thinking_level" in row.keys() else "auto"
    if thinking_level is not None:
        tl_clean = normalize_thinking_level(thinking_level)
        if tl_clean != new_thinking:
            changes.append(f"thinking_level {new_thinking} -> {tl_clean}")
            new_thinking = tl_clean

    cur_h = str(row["assigned_harness"] or "")
    cur_w = str(row["assigned_worker"] or "")
    new_h, new_w = cur_h, cur_w
    row_keys = set(row.keys())
    content_changed = (
        (title is not None and new_title != str(row["title"]))
        or (body is not None and new_body != str(row["body"] or ""))
        or (acceptance is not None and new_acceptance != str(row["acceptance"] or ""))
    )
    hashed_field_changed = (
        content_changed or new_role != str(row["role"])
        or new_repo != str(row["repo"] or "") or new_branch != str(row["branch_name"] or "")
    )
    inst_st = installs_mod.compute_install_patch_conn(
        conn, row, task_id, has_install_request=has_install_request, install_request=install_request,
        install_requested_by=install_requested_by, install_requested_origin=install_requested_origin,
        assigned_worker=assigned_worker, hashed_field_changed=hashed_field_changed,
        author=author, is_human=is_human, now=now,
    )
    changes.extend(inst_st["changes"])
    eff_target_worker = inst_st["target_worker"]
    inst_agent_event = inst_st["agent_event"]

    if assigned_harness is not None or assigned_worker is not None or role is not None or eff_target_worker:
        eff_h = (cur_h or alias_tf.get("assigned_harness", "")) if assigned_harness is None else assigned_harness
        eff_w = eff_target_worker or (cur_w if assigned_worker is None else assigned_worker)
        canon_h, canon_w, assign_warnings = store._resolve_assignment_conn(conn, new_role, eff_h, eff_w)
        warnings.extend(assign_warnings)
        new_h, new_w = canon_h or "", canon_w or ""
        if new_h != cur_h or new_w != cur_w:
            changes.append(f"assignment -> {store.describe_assignment(new_h, new_w)}")

    admin_st = admin_cards_mod.compute_admin_patch_conn(
        conn, row, task_id, has_needs_admin=has_needs_admin, needs_admin=needs_admin,
        admin_requested_by=admin_requested_by, admin_requested_origin=admin_requested_origin,
        hashed_field_changed=(hashed_field_changed or new_h != cur_h or new_w != cur_w),
        author=author, is_human=is_human, now=now,
    )
    changes.extend(admin_st["changes"])

    # Security guard: moving into gate tier or mutating gated instructions as a non-human
    # clears prior human approval so nothing slips past a gate unreviewed.
    new_approved_by = row["approved_by"]
    new_approved_at = row["approved_at"]
    if (new_tier == "gate" and old_tier != "gate") or (new_tier == "gate" and content_changed and not is_human):
        if new_approved_by is not None:
            new_approved_by = None
            new_approved_at = None
            changes.append("gate approval reset")

    if has_depends_on:
        dep_ids = set_dependencies_conn(conn, task_id, depends_on)
        changes.append(f"depends_on -> {', '.join(dep_ids) if dep_ids else '(none)'}")

    extra_sets: List[str] = list(inst_st["sql_parts"]) + list(admin_st["sql_parts"])
    extra_vals: List[Any] = list(inst_st["sql_vals"]) + list(admin_st["sql_vals"])
    if workspace is not None and "workspace" in row_keys:
        ws_clean = workspace.strip()[:64]
        if ws_clean != str(row["workspace"] or ""):
            changes.append(f"workspace -> {ws_clean or '(none)'}")
        extra_sets.append(", workspace=?")
        extra_vals.append(ws_clean)
    if remote_ref is not None and "remote_ref" in row_keys:
        rr_clean = remote_ref.strip()[:256]
        if rr_clean != str(row["remote_ref"] or ""):
            changes.append(f"remote_ref -> {rr_clean or '(none)'}")
        extra_sets.append(", remote_ref=?")
        extra_vals.append(rr_clean)

    eff_req_caps_json = str(row["required_capabilities_json"] or "[]") if "required_capabilities_json" in row_keys else "[]"
    if required_capabilities is not None and "required_capabilities_json" in row_keys:
        req_caps_list = profiles_mod.normalize_cap_list(required_capabilities, "required_capabilities")
        eff_req_caps_json = json.dumps(req_caps_list)
        if eff_req_caps_json != str(row["required_capabilities_json"] or "[]"):
            changes.append(f"required_capabilities -> {','.join(req_caps_list) or '(none)'}")
        extra_sets.append(", required_capabilities_json=?")
        extra_vals.append(eff_req_caps_json)

    eff_min_size = str(row["min_size"] or "") if "min_size" in row_keys else ""
    if min_size is not None and "min_size" in row_keys:
        ms_clean = profiles_mod.normalize_size(min_size, allow_empty=True)
        if ms_clean != eff_min_size:
            changes.append(f"min_size -> {ms_clean or '(none)'}")
        eff_min_size = ms_clean
        extra_sets.append(", min_size=?")
        extra_vals.append(eff_min_size)

    eff_allow_metered = int(bool(row["allow_metered"])) if "allow_metered" in row_keys else 0
    if allow_metered is not None and "allow_metered" in row_keys:
        am_clean = int(profiles_mod._parse_bool_flag(allow_metered, "allow_metered"))
        if am_clean != eff_allow_metered:
            changes.append(f"allow_metered -> {bool(am_clean)}")
        eff_allow_metered = am_clean
        extra_sets.append(", allow_metered=?")
        extra_vals.append(eff_allow_metered)

    if has_max_cost_usd and "max_cost_usd" in row_keys:
        mc_clean = profiles_mod._parse_optional_cost(max_cost_usd)
        if mc_clean != row["max_cost_usd"]:
            changes.append(f"max_cost_usd -> {mc_clean if mc_clean is not None else '(none)'}")
        extra_sets.append(", max_cost_usd=?")
        extra_vals.append(mc_clean)

    if new_w:
        profiles_mod.assert_worker_assignment_allowed_conn(
            conn,
            new_w,
            {
                "role": new_role,
                "required_capabilities_json": eff_req_caps_json,
                "min_size": eff_min_size,
                "allow_metered": eff_allow_metered,
                "excluded_workers_json": str(row["excluded_workers_json"] or "[]") if "excluded_workers_json" in row_keys else "[]",
            },
        )

    conn.execute(
        "UPDATE tasks SET role=?, title=?, body=?, priority=?, tier=?, acceptance=?, repo=?, branch_name=?, "
        "parent_id=?, model_tier=?, thinking_level=?, assigned_harness=?, assigned_worker=?, "
        f"approved_by=?, approved_at=?, updated_at=?{''.join(extra_sets)} WHERE id=?",
        (
            new_role,
            new_title,
            new_body,
            new_priority,
            new_tier,
            new_acceptance,
            new_repo,
            new_branch,
            new_parent_id,
            new_model_tier,
            new_thinking,
            new_h or None,
            new_w or None,
            new_approved_by,
            new_approved_at,
            now,
            *extra_vals,
            task_id,
        ),
    )

    if inst_agent_event:
        store._log_event(conn, task_id, "install_requested_agent", {"by": inst_st["by"], "target_worker": eff_target_worker})
    if changes:
        summary = "; ".join(changes)
        conn.execute(
            "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, author or "human", f"[Updated] {summary}", now),
        )
        store._log_event(conn, task_id, "updated", {"author": author, "changes": changes})

    updated_row = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
    enriched = store._enrich_tasks(conn, [updated_row], now=now)[0]
    return {"ok": True, "task": enriched, "warnings": warnings}


def record_dead_end_conn(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    author: str,
    harness: str,
    approach: str,
    why_failed: str,
    evidence: str = "",
) -> Dict[str, Any]:
    """Record a failed approach so future agents avoid repeating it."""
    from board import hygiene_and_reroute as hr_mod
    from board.store import BoardError

    exists = conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not exists:
        raise BoardError(f"Task '{task_id}' not found.", 404)

    app_clean = hr_mod.strip_url_query_strings(approach or "").strip()
    why_clean = hr_mod.strip_url_query_strings(why_failed or "").strip()
    ev_clean = hr_mod.strip_url_query_strings(evidence or "").strip()
    if not app_clean:
        raise BoardError("'approach' is required.", 400)
    if not why_clean:
        raise BoardError("'why_failed' is required.", 400)

    now = int(time.time())
    cur = conn.execute(
        "INSERT INTO dead_ends(task_id, harness, author, approach, why_failed, evidence, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (task_id, harness or "", author or "agent", app_clean, why_clean, ev_clean, now),
    )
    dead_end_id = int(cur.lastrowid)
    comment_body = f"[Dead end] {app_clean} — failed because: {why_clean}" + (f" (evidence: {ev_clean})" if ev_clean else "")
    conn.execute(
        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, author or "agent", comment_body, now),
    )
    conn.execute(
        "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'dead_end', ?, ?)",
        (task_id, json.dumps({"author": author, "harness": harness, "approach": app_clean, "why_failed": why_clean}), now),
    )
    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
    return {
        "id": dead_end_id,
        "task_id": task_id,
        "harness": harness or "",
        "author": author or "agent",
        "approach": app_clean,
        "why_failed": why_clean,
        "evidence": ev_clean,
        "created_at": now,
    }
