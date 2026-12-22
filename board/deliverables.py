"""board/deliverables.py — Awaiting-Ship deliverables, PR extraction & release tracking (stdlib only).

Eliminates the "Phantom-Done" trap where an agent closes a card upon opening a
pull request, vanishing from Today even though a human still needs to merge or
deploy it. Pure helpers + SQLite migration v14 + mark-shipped transaction helper.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

MAX_DELIVERABLES = 12
URL_RE = re.compile(r"""https?://[^\s<>\])"'`]+""")
GITHUB_PR_RE = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)(?:[/?#].*)?$", re.IGNORECASE)
GITHUB_RELEASE_RE = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+)/releases/tag/([^/?#]+)", re.IGNORECASE)


def _safe_http_url(raw: Any) -> str:
    url = str(raw or "").strip().rstrip(".,;:!?")
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return url


def _classify_url(url: str, label: str = "", kind: str = "") -> Dict[str, Any]:
    clean_url = _safe_http_url(url)
    if not clean_url:
        return {}
    pr_match = GITHUB_PR_RE.match(clean_url)
    if pr_match:
        owner, repo, num_str = pr_match.groups()
        repo_full = f"{owner}/{repo}"
        return {
            "kind": "pr",
            "label": (label or f"{repo}#{num_str}").strip()[:80],
            "url": f"https://github.com/{repo_full}/pull/{num_str}",
            "repo": repo_full,
            "number": int(num_str),
        }
    rel_match = GITHUB_RELEASE_RE.match(clean_url)
    if rel_match:
        owner, repo, tag = rel_match.groups()
        return {
            "kind": (kind or "release").strip().lower(),
            "label": (label or f"{repo} {tag}").strip()[:80],
            "url": clean_url,
        }
    parsed = urlparse(clean_url)
    fallback_label = parsed.netloc + (parsed.path[:28] if parsed.path and parsed.path != "/" else "")
    norm_kind = (kind or "url").strip().lower()
    if norm_kind not in ("pr", "release", "deploy", "artifact", "url"):
        norm_kind = "url"
    return {
        "kind": norm_kind,
        "label": (label or fallback_label).strip()[:80],
        "url": clean_url,
    }


def apply_migration_v14(conn: sqlite3.Connection) -> None:
    """Idempotently add deliverables and shipping columns to tasks."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone():
        return
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "deliverables_json" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN deliverables_json TEXT NOT NULL DEFAULT '[]'")
    if "next_human_action" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN next_human_action TEXT NOT NULL DEFAULT ''")
    if "shipped_at" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN shipped_at INTEGER")
    if "shipped_by" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN shipped_by TEXT")


def parse_deliverables(raw: Any) -> List[Dict[str, Any]]:
    """Parse stored JSON string or Python list into normalized safe deliverables."""
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            items = json.loads(stripped)
        except ValueError:
            return []
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    if not isinstance(items, list):
        return []
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for entry in items:
        if isinstance(entry, str):
            norm = _classify_url(entry)
        elif isinstance(entry, dict):
            norm = _classify_url(
                entry.get("url") or "",
                label=str(entry.get("label") or ""),
                kind=str(entry.get("kind") or ""),
            )
        else:
            continue
        if not norm:
            continue
        key = norm["url"].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(norm)
        if len(out) >= MAX_DELIVERABLES:
            break
    return out


def extract_deliverables(text: str = "", explicit: Any = None) -> List[Dict[str, Any]]:
    """Extract normalized deliverables from explicit input and URLs inside text."""
    combined: List[Any] = []
    if isinstance(explicit, list):
        combined.extend(explicit)
    elif isinstance(explicit, str) and explicit.strip():
        try:
            parsed = json.loads(explicit)
            if isinstance(parsed, list):
                combined.extend(parsed)
            else:
                combined.append(explicit)
        except ValueError:
            combined.append(explicit)
    if text:
        for match in URL_RE.findall(str(text)):
            combined.append(match)
    return parse_deliverables(combined)


def merge_deliverables(existing_raw: Any, text: str = "", explicit: Any = None) -> List[Dict[str, Any]]:
    """Merge existing deliverables with newly provided/extracted entries without duplicates."""
    existing = parse_deliverables(existing_raw)
    incoming = extract_deliverables(text=text, explicit=explicit)
    return parse_deliverables(existing + incoming)


def infer_next_human_action(
    explicit: str,
    deliverables: List[Dict[str, Any]],
    existing: str = "",
) -> str:
    """Resolve next_human_action from explicit value, existing text, or open PR deliverables."""
    if (explicit or "").strip():
        return explicit.strip()[:300]
    if (existing or "").strip():
        return existing.strip()[:300]
    prs = [d["label"] for d in deliverables if d.get("kind") == "pr" and d.get("label")]
    if prs:
        summary = ", ".join(prs[:4])
        extra = f" (+{len(prs) - 4} more)" if len(prs) > 4 else ""
        return f"Merge open PR(s) to ship: {summary}{extra}"
    return ""


def has_pr_deliverable(raw: Any) -> bool:
    """Return True if any parsed deliverable is a pull request."""
    return any(d.get("kind") == "pr" for d in parse_deliverables(raw))


def is_awaiting_ship(task: Dict[str, Any]) -> bool:
    """Return True when a done card still awaits human merge, deploy, or clearance."""
    if str(task.get("status") or "") != "done":
        return False
    if task.get("shipped_at"):
        return False
    if str(task.get("next_human_action") or "").strip():
        return True
    return has_pr_deliverable(task.get("deliverables") if "deliverables" in task else task.get("deliverables_json"))


def enrich_deliverables(task: Dict[str, Any]) -> Dict[str, Any]:
    """Attach normalized deliverables, next_human_action, and awaiting_ship flags to a task dict."""
    task["deliverables"] = parse_deliverables(task.get("deliverables_json"))
    task["next_human_action"] = str(task.get("next_human_action") or "").strip()
    task["shipped_at"] = task.get("shipped_at")
    task["shipped_by"] = task.get("shipped_by")
    task["awaiting_ship"] = is_awaiting_ship(task)
    return task


def mark_shipped_conn(
    conn: sqlite3.Connection,
    task_id: str,
    actor: str,
    note: str = "",
    log_event_fn: Optional[Callable[..., None]] = None,
    error_cls: type[Exception] = ValueError,
) -> Dict[str, Any]:
    """Mark a completed card shipped/cleared inside an open SQLite transaction."""
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise error_cls(f"Task '{task_id}' not found.", 404)
    if str(row["status"] or "") != "done":
        raise error_cls("Only completed (done) cards can be marked shipped.", 409)
    now = int(time.time())
    clean_actor = (actor or "human").strip()
    clean_note = (note or "").strip()
    conn.execute(
        "UPDATE tasks SET shipped_at=?, shipped_by=?, updated_at=? WHERE id=?",
        (now, clean_actor, now, task_id),
    )
    msg = f"[Shipped] Marked shipped/cleared by {clean_actor}" + (f" — {clean_note}" if clean_note else "")
    conn.execute(
        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, clean_actor, msg, now),
    )
    if log_event_fn is not None:
        log_event_fn(conn, task_id, "shipped", {"actor": clean_actor, "note": clean_note[:200]})
    return {
        "ok": True,
        "task_id": task_id,
        "title": row["title"],
        "role": row["role"],
        "shipped_at": now,
        "shipped_by": clean_actor,
        "awaiting_ship": False,
    }


def awaiting_ship_today_items(cards: List[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    """Build Today items (decision tier) for done cards still waiting on human release."""
    from board.today import _item  # pylint: disable=import-outside-toplevel

    out: List[Dict[str, Any]] = []
    for c in cards:
        if not is_awaiting_ship(c):
            continue
        delivs = parse_deliverables(c.get("deliverables") if "deliverables" in c else c.get("deliverables_json"))
        next_action = str(c.get("next_human_action") or "").strip()
        if not next_action:
            prs = [d["label"] for d in delivs if d.get("kind") == "pr"]
            next_action = f"Merge open PR(s) to ship: {', '.join(prs[:4])}" if prs else "Deliverable ready for release."
        completed_ts = int(c.get("completed_at") or c.get("updated_at") or now)
        wait = max(0, int(now) - completed_ts)
        item = _item(
            "awaiting_ship",
            "decision",
            str(c.get("title") or c["id"]),
            next_action,
            "Mark shipped once merged/deployed",
            key=f"ship:{c['id']}",
            task_ids=[c["id"]],
            lane=str(c.get("role") or ""),
            priority=int(c.get("priority") or 0),
            wait_sec=wait,
        )
        item["deliverables"] = delivs
        item["awaiting_ship"] = True
        out.append(item)
    return out
