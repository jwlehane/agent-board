"""board/initiatives.py — Multi-phase initiative progress rollup & secret-safe comment redaction (stdlib only)."""

from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
import time
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

MAX_INITIATIVE_NODES = 64
RECOMMENDED_SECRETS_PATH = os.environ.get("AGENT_BOARD_SECRETS_HINT", "").strip() or "~/.config/agent-board/secrets.env"

_SECRET_KEYWORD_RE = re.compile(r"\b(passphrase|secret|token|api[\s_-]?key|password)\b", re.IGNORECASE)
_BRACKET_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s*(.+)$", re.DOTALL)
_REDACTED_EVENT_FIELDS = ("body", "note", "reason", "text", "message")
_TASK_COLS = (
    "id, parent_id, title, status, role, tier, priority, "
    "block_kind, block_reason, approved_by, created_at"
)


def is_in_initiative(task: Dict[str, Any]) -> bool:
    """Return True when a task belongs to a parent/subtask tree or dependency chain."""
    if str(task.get("parent_id") or "").strip():
        return True
    summary = task.get("subtasks_summary")
    if isinstance(summary, dict) and int(summary.get("total") or 0) > 0:
        return True
    if task.get("depends_on"):
        return True
    if task.get("blocks"):
        return True
    return False


def _short_label(text: str, limit: int = 44) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _human_wait_reason(task: Dict[str, Any]) -> Optional[str]:
    """Return a concise human-action reason if the task is waiting on a person."""
    status = str(task.get("status") or "").lower()
    if status in ("done", "archived"):
        return None
    if str(task.get("tier") or "").lower() == "gate" and not task.get("approved_by"):
        return "Gate approval needed"
    if status == "review":
        return "Review / sign-off needed"
    if status == "blocked" and (str(task.get("block_kind") or "needs_input").lower() == "needs_input"):
        reason = " ".join(str(task.get("block_reason") or "").split())
        if reason:
            return f"Input needed: {reason[:80]}"
        return "Input needed"
    return None


def _discover_graph(
    conn: sqlite3.Connection, task_id: str
) -> Tuple[str, str, List[str]]:
    """Discover initiative graph kind ('parent'|'chain'), root_id, and ordered node IDs."""
    row = conn.execute("SELECT id, parent_id FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return "", "", []

    # Walk up parent_id chain to find root ancestor (guard against cycles).
    root_id = str(row["id"])
    seen_up: Set[str] = {root_id}
    cur_parent = str(row["parent_id"] or "").strip()
    while cur_parent and cur_parent not in seen_up:
        p_row = conn.execute("SELECT id, parent_id FROM tasks WHERE id=?", (cur_parent,)).fetchone()
        if not p_row:
            break
        seen_up.add(cur_parent)
        root_id = cur_parent
        cur_parent = str(p_row["parent_id"] or "").strip()

    has_children = conn.execute("SELECT 1 FROM tasks WHERE parent_id=? LIMIT 1", (root_id,)).fetchone()
    if has_children or root_id != task_id:
        # Collect descendants of root_id via BFS.
        descendants: List[str] = []
        visited: Set[str] = {root_id}
        queue: Deque[str] = collections.deque([root_id])
        while queue and len(descendants) < MAX_INITIATIVE_NODES:
            cur = queue.popleft()
            children = conn.execute(
                "SELECT id FROM tasks WHERE parent_id=? ORDER BY created_at ASC, id ASC",
                (cur,),
            ).fetchall()
            for ch in children:
                cid = str(ch["id"])
                if cid in visited:
                    continue
                visited.add(cid)
                descendants.append(cid)
                queue.append(cid)
                if len(descendants) >= MAX_INITIATIVE_NODES:
                    break
        if descendants:
            return "parent", root_id, descendants

    # Otherwise, check undirected task_dependencies component.
    has_dep = conn.execute(
        "SELECT 1 FROM task_dependencies WHERE task_id=? OR depends_on_id=? LIMIT 1",
        (task_id, task_id),
    ).fetchone()
    if not has_dep:
        return "", "", []

    component: List[str] = [task_id]
    visited = {task_id}
    queue = collections.deque([task_id])
    while queue and len(component) < MAX_INITIATIVE_NODES:
        cur = queue.popleft()
        neighbors = conn.execute(
            "SELECT depends_on_id AS nid FROM task_dependencies WHERE task_id=? "
            "UNION "
            "SELECT task_id AS nid FROM task_dependencies WHERE depends_on_id=?",
            (cur, cur),
        ).fetchall()
        for nb in neighbors:
            nid = str(nb["nid"])
            if nid in visited:
                continue
            visited.add(nid)
            component.append(nid)
            queue.append(nid)
            if len(component) >= MAX_INITIATIVE_NODES:
                break
    if len(component) < 2:
        return "", "", []
    return "chain", component[0], component


def _compute_phase_levels(
    nodes: Dict[str, Dict[str, Any]],
    edges: List[Tuple[str, str]],
) -> List[List[str]]:
    """Compute longest-path topological phase layers via Kahn's algorithm."""
    adj: Dict[str, List[str]] = {nid: [] for nid in nodes}
    in_deg: Dict[str, int] = {nid: 0 for nid in nodes}
    seen_edges: Set[Tuple[str, str]] = set()
    for src, dst in edges:
        if src in nodes and dst in nodes and src != dst and (src, dst) not in seen_edges:
            seen_edges.add((src, dst))
            adj[src].append(dst)
            in_deg[dst] += 1

    sort_key = lambda nid: (int(nodes[nid].get("created_at") or 0), nid)
    queue: Deque[str] = collections.deque(sorted([n for n, deg in in_deg.items() if deg == 0], key=sort_key))
    level: Dict[str, int] = {n: 0 for n in queue}
    visited: Set[str] = set()

    while queue:
        u = queue.popleft()
        visited.add(u)
        u_lvl = level.get(u, 0)
        for v in adj[u]:
            if level.get(v, 0) < u_lvl + 1:
                level[v] = u_lvl + 1
            in_deg[v] -= 1
            if in_deg[v] == 0:
                queue.append(v)

    unvisited = sorted([n for n in nodes if n not in visited], key=sort_key)
    if unvisited:
        next_lvl = (max(level.values()) + 1) if level else 0
        for nid in unvisited:
            level[nid] = next_lvl

    grouped: Dict[int, List[str]] = {}
    for nid in nodes:
        grouped.setdefault(level.get(nid, 0), []).append(nid)
    return [sorted(grouped[lvl], key=sort_key) for lvl in sorted(grouped)]


def build_initiative_progress_conn(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    allowed_roles: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Build multi-phase initiative progress strip data for task_id, or None if standalone."""
    kind, root_id, node_ids = _discover_graph(conn, task_id)
    if not kind or not node_ids:
        return None
    if kind == "chain" and len(node_ids) < 2:
        return None

    ph = ",".join("?" for _ in node_ids)
    rows = conn.execute(f"SELECT {_TASK_COLS} FROM tasks WHERE id IN ({ph})", node_ids).fetchall()
    if not rows:
        return None

    allowed_set: Optional[Set[str]] = None
    if allowed_roles is not None and "*" not in allowed_roles:
        allowed_set = {str(r).strip().lower() for r in allowed_roles if str(r).strip()}

    nodes: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        item = dict(r)
        role_lc = str(item.get("role") or "").strip().lower()
        restricted = allowed_set is not None and role_lc not in allowed_set
        if restricted:
            item["title"] = "(restricted lane)"
            item["block_reason"] = None
        item["restricted"] = restricted
        nodes[str(item["id"])] = item

    if kind == "chain" and len(nodes) < 2:
        return None

    edge_rows = conn.execute(
        f"SELECT depends_on_id, task_id FROM task_dependencies "
        f"WHERE depends_on_id IN ({ph}) AND task_id IN ({ph})",
        node_ids + node_ids,
    ).fetchall()
    edges = [(str(er["depends_on_id"]), str(er["task_id"])) for er in edge_rows]
    layers = _compute_phase_levels(nodes, edges)
    if not layers:
        return None

    if kind == "parent":
        root_row = conn.execute("SELECT id, title, role FROM tasks WHERE id=?", (root_id,)).fetchone()
        if root_row:
            root_role_lc = str(root_row["role"] or "").strip().lower()
            root_restricted = allowed_set is not None and root_role_lc not in allowed_set
            root_title = "(restricted lane)" if root_restricted else str(root_row["title"] or root_id)
        else:
            root_title = root_id
    else:
        first_node = nodes[layers[0][0]]
        root_id = str(first_node["id"])
        root_title = str(first_node.get("title") or root_id)

    phases: List[Dict[str, Any]] = []
    shipped_tasks: List[Dict[str, Any]] = []
    waiting_items: List[Dict[str, Any]] = []
    all_prior_done = True
    total_tasks = 0
    done_tasks = 0

    for idx, layer_ids in enumerate(layers, start=1):
        items: List[Dict[str, Any]] = []
        phase_done = 0
        phase_waiting = False
        phase_blocked = False
        phase_active = False
        phase_ready = False
        phase_is_gate = False

        for nid in layer_ids:
            t = nodes[nid]
            status = str(t.get("status") or "ready").lower()
            wait_reason = _human_wait_reason(t)
            is_done = status in ("done", "archived")
            total_tasks += 1
            if is_done:
                done_tasks += 1
                phase_done += 1
                shipped_tasks.append({"id": nid, "title": str(t.get("title") or nid), "status": status})
            if wait_reason:
                phase_waiting = True
                waiting_items.append({
                    "id": nid,
                    "title": str(t.get("title") or nid),
                    "status": status,
                    "tier": str(t.get("tier") or "notify"),
                    "reason": wait_reason,
                })
            if status == "blocked":
                phase_blocked = True
            elif status == "running":
                phase_active = True
            elif status == "ready":
                phase_ready = True
            if str(t.get("tier") or "").lower() == "gate" or status == "review":
                phase_is_gate = True

            items.append({
                "id": nid,
                "title": str(t.get("title") or nid),
                "status": status,
                "role": str(t.get("role") or "general"),
                "tier": str(t.get("tier") or "notify"),
                "block_kind": t.get("block_kind"),
                "approved_by": t.get("approved_by"),
                "is_focus": nid == task_id,
                "needs_human": wait_reason is not None,
                "human_reason": wait_reason or "",
                "restricted": bool(t.get("restricted")),
            })

        if phase_done == len(items):
            phase_status = "done"
        elif phase_waiting:
            phase_status = "waiting_on_you"
        elif phase_blocked:
            phase_status = "blocked"
        elif phase_active:
            phase_status = "active"
        elif all_prior_done and phase_ready:
            phase_status = "ready"
        else:
            phase_status = "pending"

        all_prior_done = all_prior_done and (phase_status == "done")
        if len(items) == 1:
            phase_label = _short_label(items[0]["title"], 44)
        else:
            phase_label = f"Phase {idx} ({len(items)} parallel)"

        phases.append({
            "index": idx,
            "label": phase_label,
            "short_titles": [_short_label(it["title"], 28) for it in items],
            "status": phase_status,
            "is_gate": phase_is_gate,
            "is_current": False,
            "done_count": phase_done,
            "total_count": len(items),
            "tasks": items,
        })

    current_phase = next((p for p in phases if p["status"] != "done"), phases[-1])
    current_phase["is_current"] = True

    pct = round((done_tasks / total_tasks) * 100) if total_tasks else 0
    if done_tasks == total_tasks:
        cur_summary = f"All {len(phases)} phase{'s' if len(phases) != 1 else ''} shipped"
    else:
        status_label = current_phase["status"].replace("_", " ")
        cur_summary = f"Phase {current_phase['index']} of {len(phases)} — {current_phase['label']} ({status_label})"

    shipped_summary = f"{done_tasks}/{total_tasks} task{'s' if total_tasks != 1 else ''} shipped ({pct}%)"
    if not waiting_items:
        waiting_summary = "Nothing waiting on you"
    elif len(waiting_items) == 1:
        w = waiting_items[0]
        waiting_summary = f"{w['id']} — {w['reason']}"
    else:
        waiting_summary = f"{len(waiting_items)} items need your attention"

    return {
        "kind": kind,
        "root_id": root_id,
        "root_title": root_title,
        "focus_task_id": task_id,
        "total_tasks": total_tasks,
        "done_tasks": done_tasks,
        "percent": pct,
        "phases": phases,
        "rollup": {
            "current_phase": {
                "index": current_phase["index"],
                "total_phases": len(phases),
                "label": current_phase["label"],
                "status": current_phase["status"],
                "summary": cur_summary,
            },
            "shipped": {
                "count": done_tasks,
                "total": total_tasks,
                "percent": pct,
                "tasks": shipped_tasks,
                "summary": shipped_summary,
            },
            "waiting_on_you": {
                "count": len(waiting_items),
                "items": waiting_items,
                "summary": waiting_summary,
            },
        },
    }


def detect_secret_input_risk(task: Dict[str, Any]) -> Dict[str, Any]:
    """Detect secret/credential keywords in a needs_input block reason."""
    status = str(task.get("status") or "").lower()
    block_kind = str(task.get("block_kind") or "needs_input").lower()
    if status != "blocked" or block_kind != "needs_input":
        return {"warn": False, "keywords": [], "recommended_path": RECOMMENDED_SECRETS_PATH}
    reason = str(task.get("block_reason") or "")
    matches = sorted({m.group(1).lower() for m in _SECRET_KEYWORD_RE.finditer(reason)})
    return {
        "warn": bool(matches),
        "keywords": matches,
        "recommended_path": RECOMMENDED_SECRETS_PATH,
    }


def _collect_redaction_needles(original_body: str) -> Tuple[str, List[str], List[str]]:
    raw_clean = original_body.strip()
    rest = ""
    m = _BRACKET_PREFIX_RE.match(raw_clean)
    if m:
        rest = m.group(1).strip()

    candidates: List[str] = []
    if raw_clean:
        candidates.append(raw_clean)
        candidates.append(raw_clean[:200])
    if rest:
        candidates.append(rest)
        candidates.append(rest[:200])
    for line in raw_clean.splitlines():
        ln = line.strip()
        if len(ln) >= 6:
            candidates.append(ln)

    needles: List[str] = []
    seen: Set[str] = set()
    for c in candidates:
        if c and c not in seen and (len(c) >= 4 or c == raw_clean):
            seen.add(c)
            needles.append(c)
    needles.sort(key=len, reverse=True)
    refs = [r for r in (raw_clean, rest) if r]
    return raw_clean, needles, refs


def _scrub_value(val: Any, raw_clean: str, needles: List[str], refs: List[str]) -> Tuple[Any, bool]:
    if isinstance(val, str):
        if not val:
            return val, False
        if len(val) >= 6 and any(ref.startswith(val) for ref in refs):
            return "[REDACTED]", True
        updated = val
        changed = False
        for needle in needles:
            if len(needle) < 4:
                if updated.strip() == raw_clean:
                    return "[REDACTED]", True
                continue
            if needle in updated:
                updated = updated.replace(needle, "[REDACTED]")
                changed = True
        return updated, changed
    if isinstance(val, list):
        out: List[Any] = []
        any_changed = False
        for item in val:
            new_item, ch = _scrub_value(item, raw_clean, needles, refs)
            out.append(new_item)
            any_changed = any_changed or ch
        return out, any_changed
    if isinstance(val, dict):
        out_d: Dict[str, Any] = {}
        any_changed = False
        for k, v in val.items():
            new_v, ch = _scrub_value(v, raw_clean, needles, refs)
            out_d[k] = new_v
            any_changed = any_changed or ch
        return out_d, any_changed
    return val, False


def redact_comment_conn(
    store: Any,
    conn: sqlite3.Connection,
    task_id: str,
    comment_id: int,
    *,
    actor: str,
    reason: str = "",
) -> Dict[str, Any]:
    """Redact a comment body and scrub matching event payloads in SQLite inside an active transaction."""
    from board.store import BoardError

    if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        raise BoardError(f"Task '{task_id}' not found.", 404)
    row = conn.execute(
        "SELECT id, task_id, author, body, created_at FROM comments WHERE id=? AND task_id=?",
        (int(comment_id), task_id),
    ).fetchone()
    if not row:
        raise BoardError(f"Comment {comment_id} not found on task '{task_id}'.", 404)

    original_body = str(row["body"] or "")
    if original_body.startswith("[Redacted by "):
        return {
            "ok": True,
            "task_id": task_id,
            "comment_id": int(comment_id),
            "comment": dict(row),
            "scrubbed_events": 0,
            "already_redacted": True,
        }

    now = int(time.time())
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    safe_actor = (actor or "admin").strip() or "admin"
    safe_reason = " ".join((reason or "").split())[:160]
    redacted_body = (
        f"[Redacted by {safe_actor} at {ts_iso}: {safe_reason}]"
        if safe_reason
        else f"[Redacted by {safe_actor} at {ts_iso}]"
    )

    conn.execute(
        "UPDATE comments SET body=? WHERE id=? AND task_id=?",
        (redacted_body, int(comment_id), task_id),
    )

    raw_clean, needles, refs = _collect_redaction_needles(original_body)
    scrubbed_events = 0
    ev_rows = conn.execute(
        "SELECT id, kind, payload FROM events WHERE task_id=?",
        (task_id,),
    ).fetchall()

    for ev in ev_rows:
        payload_raw = ev["payload"]
        if payload_raw is None:
            continue
        payload_str = str(payload_raw)
        changed = False
        new_payload_str = payload_str

        try:
            parsed = json.loads(payload_str)
            is_json = True
        except (ValueError, TypeError):
            parsed = None
            is_json = False

        if is_json:
            if isinstance(parsed, dict) and parsed.get("comment_id") == int(comment_id):
                for field in _REDACTED_EVENT_FIELDS:
                    if field in parsed and parsed[field] not in (None, "", "[REDACTED]"):
                        parsed[field] = "[REDACTED]"
                        changed = True
                if not parsed.get("redacted"):
                    parsed["redacted"] = True
                    changed = True
            scrubbed_obj, obj_changed = _scrub_value(parsed, raw_clean, needles, refs)
            if obj_changed:
                parsed = scrubbed_obj
                changed = True
            if changed:
                new_payload_str = json.dumps(parsed)
        else:
            scrubbed_str, str_changed = _scrub_value(payload_str, raw_clean, needles, refs)
            if str_changed:
                new_payload_str = str(scrubbed_str)
                changed = True

        if changed and new_payload_str != payload_str:
            conn.execute("UPDATE events SET payload=? WHERE id=?", (new_payload_str, int(ev["id"])))
            scrubbed_events += 1

    conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
    store._log_event(
        conn,
        task_id,
        "comment_redacted",
        {"comment_id": int(comment_id), "by": safe_actor, "scrubbed_events": scrubbed_events},
    )

    comment_out = dict(row)
    comment_out["body"] = redacted_body
    return {
        "ok": True,
        "task_id": task_id,
        "comment_id": int(comment_id),
        "comment": comment_out,
        "scrubbed_events": scrubbed_events,
        "already_redacted": False,
    }
