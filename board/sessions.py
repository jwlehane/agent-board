#!/usr/bin/env python3
"""board/sessions.py — §18 readable session names, S9 plain-text sanitization & run-record helpers (stdlib only).

Centralizes Phase 1.9 session naming so ``board/store.py``, ``board/reviews_store.py``,
``board/server.py``, ``board/cli.py``, and ``scripts/adapter-session.sh`` share one
canonical S9-safe formatter and sanitizer while staying within ``LINT_BUDGET.md``:
  - Standard (one run per card): ``<card_id> · <first 40 chars of title> · <worker_id> · <lane>``
  - Child card (``parent_id`` present): ``<parent_id> › <card_id> · <short title> · <worker_id>``
  - Standing long-lived session: ``<worker_id> · <lane> · standing`` (+ `` · <card_id>`` when active)

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/planning], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T22:20:00Z
- Ref: GBK-24d7b0ee
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from http import HTTPStatus
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote, unquote

from board import auth_guards

SESSION_TITLE_MAX_CHARS = 40
SESSION_NAME_MAX_CHARS = 200
SESSION_DIRNAME_MAX_CHARS = 80
_SEP = " \u00b7 "
_CHILD_ARROW = " \u203a "

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CTRL_WS_RE = re.compile(r"[\r\n\t]+")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((?:https?|ftp|mailto):[^)]*\)", re.IGNORECASE)
_URL_RE = re.compile(r"\b(?:https?|ftp)://\S+|\bwww\.\S+", re.IGNORECASE)
_MAILTO_RE = re.compile(r"\bmailto:\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+)?\b")
_TOKEN_RE = re.compile(
    r"\b(?:ab[tiorw]_[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{10,}|"
    r"github_pat_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{10,}|"
    r"AIza[0-9A-Za-z_-]{10,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_JOIN_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])JOIN-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"(?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)=\S+",
    re.IGNORECASE,
)
_CLI_SECRET_RE = re.compile(
    r"--[A-Za-z0-9_-]*(?:token|api-key|secret|password)(?:=|\s+)\S+",
    re.IGNORECASE,
)
_EMPTY_WRAPPERS_RE = re.compile(r"\(\s*\)|\[\s*\]|<\s*>")
_MULTI_WS_RE = re.compile(r"\s+")
_DIR_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DIR_DASH_RE = re.compile(r"-+")


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def sanitize_session_text(text: Any, *, max_len: int = 0) -> str:
    """Return S9 plain text with URLs, emails, tokens, ANSI codes, and control chars stripped."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return ""
    s = _ANSI_RE.sub("", s)
    s = _CTRL_WS_RE.sub(" ", s)
    s = _CTRL_CHAR_RE.sub("", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _MAILTO_RE.sub("", s)
    s = _URL_RE.sub("", s)
    s = _EMAIL_RE.sub("", s)
    s = _JWT_RE.sub("", s)
    s = _TOKEN_RE.sub("", s)
    s = _JOIN_CODE_RE.sub("", s)
    s = _BEARER_RE.sub("", s)
    s = _CLI_SECRET_RE.sub("", s)
    s = _KV_SECRET_RE.sub("", s)
    s = _EMPTY_WRAPPERS_RE.sub("", s)
    s = _MULTI_WS_RE.sub(" ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


def sanitize_session_name(raw: Any, *, max_len: int = SESSION_NAME_MAX_CHARS) -> str:
    """Sanitize a complete session name string for plain-text display and storage (S9)."""
    return sanitize_session_text(raw, max_len=max_len)


def sanitize_session_dirname(session_name: Any, *, max_len: int = SESSION_DIRNAME_MAX_CHARS) -> str:
    """Convert a session name into a safe single-segment directory basename."""
    s = sanitize_session_name(session_name)
    s = s.replace("\u00b7", "-").replace("\u203a", "-")
    s = _DIR_BAD_RE.sub("-", s)
    while ".." in s:
        s = s.replace("..", "-")
    s = _DIR_DASH_RE.sub("-", s)
    s = s.strip(".-_")
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len].rstrip(".-_")
    return s or "session"


def build_standing_session_name(worker_id: str, lane: str = "general", task_id: str = "") -> str:
    """Format a §18 standing session name: ``<worker_id> · <lane> · standing [· <card_id>]``."""
    w = sanitize_session_text(worker_id)
    l = sanitize_session_text(lane) or "general"
    c = sanitize_session_text(task_id)
    parts = [p for p in (w, l, "standing") if p]
    if c:
        parts.append(c)
    return sanitize_session_name(_SEP.join(parts))


def build_session_name(
    *,
    task_id: str = "",
    title: str = "",
    worker_id: str = "",
    lane: str = "",
    parent_id: str = "",
    standing: bool = False,
) -> str:
    """Build a canonical §18 session name (standard, child ``parent › child``, or standing)."""
    if standing:
        return build_standing_session_name(worker_id=worker_id, lane=lane, task_id=task_id)
    cid = sanitize_session_text(task_id)
    pid = sanitize_session_text(parent_id)
    short_title = sanitize_session_text(title, max_len=SESSION_TITLE_MAX_CHARS)
    wid = sanitize_session_text(worker_id)
    ln = sanitize_session_text(lane)
    if pid and pid != cid:
        head = f"{pid}{_CHILD_ARROW}{cid}" if cid else pid
        parts = [p for p in (head, short_title, wid) if p]
    else:
        parts = [p for p in (cid, short_title, wid, ln) if p]
    return sanitize_session_name(_SEP.join(parts))


def resolve_claim_session_name(task_row: Any, *, worker_id: str, session_name: str = "") -> str:
    """Use an explicit sanitized session name if non-empty, else derive the §18 name from the card."""
    explicit = sanitize_session_name(session_name)
    if explicit:
        return explicit
    return build_session_name(
        task_id=str(task_row["id"] or ""),
        title=str(task_row["title"] or ""),
        worker_id=str(worker_id or ""),
        lane=str(task_row["role"] or "general"),
        parent_id=str(task_row["parent_id"] or "") if "parent_id" in task_row.keys() else "",
    )


def attach_latest_session_names_conn(conn: sqlite3.Connection, tasks: List[Dict[str, Any]]) -> None:
    """Populate ``session_name`` on task dicts from the active (or latest) run record."""
    if not tasks:
        return
    ids = [str(t["id"]) for t in tasks if t.get("id")]
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT task_id, session_name, ended_at, id FROM runs "
        f"WHERE task_id IN ({placeholders}) ORDER BY (ended_at IS NULL) DESC, id DESC",
        ids,
    ).fetchall()
    by_task: Dict[str, str] = {}
    for r in rows:
        tid = str(r["task_id"])
        if tid not in by_task:
            by_task[tid] = str(r["session_name"] or "")
    for t in tasks:
        t["session_name"] = by_task.get(str(t.get("id") or ""), "")


def get_run_conn(conn: sqlite3.Connection, run_id: int) -> Dict[str, Any]:
    """Return a single run record (including ``session_name``) or raise 404."""
    row = conn.execute("SELECT * FROM runs WHERE id=?", (int(run_id),)).fetchone()
    if not row:
        raise _err(f"Run '{run_id}' not found.", 404)
    return dict(row)


def list_task_runs_conn(conn: sqlite3.Connection, task_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Return up to ``limit`` runs for ``task_id`` ordered newest first (404 if task missing)."""
    if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        raise _err(f"Task '{task_id}' not found.", 404)
    lim = max(1, min(200, int(limit)))
    return [
        dict(r)
        for r in conn.execute("SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, lim)).fetchall()
    ]


def update_run_heartbeat_conn(
    conn: sqlite3.Connection,
    task_id: str,
    run_id: Optional[int],
    now: int,
    *,
    session_name: Optional[str] = None,
) -> str:
    """Update ``runs.heartbeat_at`` (and ``runs.session_name`` when non-empty after S9 sanitization)."""
    if run_id is None:
        return ""
    clean = sanitize_session_name(session_name) if session_name is not None else ""
    if clean:
        conn.execute(
            "UPDATE runs SET heartbeat_at=?, session_name=? WHERE id=? AND task_id=? AND ended_at IS NULL",
            (now, clean, int(run_id), task_id),
        )
        return clean
    conn.execute(
        "UPDATE runs SET heartbeat_at=? WHERE id=? AND task_id=? AND ended_at IS NULL",
        (now, int(run_id), task_id),
    )
    return ""


def update_run_session_name_conn(
    conn: sqlite3.Connection,
    store: Any,
    task_id: str,
    run_id: int,
    session_name: str,
    *,
    worker_id: str = "",
    is_admin: bool = False,
) -> Dict[str, Any]:
    """Update ``runs.session_name`` on an active run with S9 sanitization and ownership checks."""
    clean = sanitize_session_name(session_name)
    if not clean:
        raise _err("session_name must contain plain text after S9 sanitization.", 400)
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        raise _err(f"Task '{task_id}' not found.", 404)
    run_row = conn.execute("SELECT * FROM runs WHERE id=? AND task_id=?", (int(run_id), task_id)).fetchone()
    if not run_row:
        raise _err(f"Run '{run_id}' does not exist for task '{task_id}'.", 409)
    if run_row["ended_at"] is not None:
        raise _err(f"Stale run_id '{run_id}' for task '{task_id}' (already ended: {run_row['outcome'] or 'closed'}).", 409)
    if not is_admin:
        run_is_review = str(run_row["notes"] or "").strip().lower() == "review"
        store._verify_run_ownership_conn(
            conn, task_row, run_id=int(run_id), worker_id=worker_id, is_review_slot=run_is_review
        )
    conn.execute("UPDATE runs SET session_name=? WHERE id=? AND task_id=?", (clean, int(run_id), task_id))
    updated = conn.execute("SELECT * FROM runs WHERE id=? AND task_id=?", (int(run_id), task_id)).fetchone()
    return {"ok": True, "run": dict(updated)}


def handle_session_route(
    handler: Any,
    method: str,
    path: str,
    qs: Dict[str, Any],
    ident: Dict[str, Any],
) -> bool:
    """Handle ``GET/PATCH /api/runs/<id>``, ``GET /api/tasks/<id>/runs``, and ``GET/PATCH /api/tasks/<id>/runs/<rid>``."""
    from board.server import _parse_int
    from board.tokens import authorized_for_task_action

    parts = path.strip("/").split("/")
    store = handler.server.store
    resolve_fn = store.resolve_lane

    if method == "GET":
        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            run_id = _parse_int(unquote(parts[2]), "run_id", minimum=1)
            run = store.get_run(run_id)
            detail = store.get_task_detail(str(run["task_id"]))
            if not authorized_for_task_action(ident, detail["task"], "read", resolve_lane=resolve_fn):
                raise _err("Token not authorized for this task's role.", 403)
            handler._send_json(HTTPStatus.OK, {"run": run})
            return True
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "runs":
            task_id = unquote(parts[2])
            detail = store.get_task_detail(task_id)
            if not authorized_for_task_action(ident, detail["task"], "read", resolve_lane=resolve_fn):
                raise _err("Token not authorized for this task's role.", 403)
            limit = _parse_int(qs["limit"], "limit", minimum=1, maximum=200) if qs.get("limit") else 20
            handler._send_json(HTTPStatus.OK, {"task_id": task_id, "runs": store.list_task_runs(task_id, limit=limit)})
            return True
        if len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "runs":
            task_id = unquote(parts[2])
            run_id = _parse_int(unquote(parts[4]), "run_id", minimum=1)
            detail = store.get_task_detail(task_id)
            if not authorized_for_task_action(ident, detail["task"], "read", resolve_lane=resolve_fn):
                raise _err("Token not authorized for this task's role.", 403)
            run = store.get_run(run_id)
            if str(run["task_id"]) != task_id:
                raise _err(f"Run '{run_id}' not found for task '{task_id}'.", 404)
            handler._send_json(HTTPStatus.OK, {"run": run})
            return True
        return False

    if method == "PATCH":
        task_id = ""
        run_id = 0
        if len(parts) == 3 and parts[:2] == ["api", "runs"]:
            run_id = _parse_int(unquote(parts[2]), "run_id", minimum=1)
            task_id = str(store.get_run(run_id)["task_id"])
        elif len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "runs":
            task_id = unquote(parts[2])
            run_id = _parse_int(unquote(parts[4]), "run_id", minimum=1)
        else:
            return False
        if ident.get("advisor") or ident.get("read_only"):
            raise _err("Advisor/read-only tokens cannot update run session names.", 403)
        detail = store.get_task_detail(task_id)
        if not authorized_for_task_action(ident, detail["task"], "heartbeat", resolve_lane=resolve_fn):
            raise _err("Token not authorized for this task's role.", 403)
        body = handler._read_json()
        auth_guards.check_task_mutation_binding(ident, detail["task"], "heartbeat", body)
        wid = auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default="")
        res = store.update_run_session_name(
            task_id,
            run_id,
            str(body.get("session_name") or ""),
            worker_id=wid,
            is_admin=bool(ident.get("admin")),
        )
        handler._send_json(HTTPStatus.OK, res)
        return True

    return False


def add_session_subparsers(sub: Any) -> None:
    """Register ``run-show`` and ``run-session`` CLI subcommands."""
    sp_rs = sub.add_parser("run-show", help="Show a single run record including session_name")
    sp_rs.add_argument("run_id", type=int)
    sp_rn = sub.add_parser("run-session", help="Update session_name on an active run record")
    sp_rn.add_argument("task_id")
    sp_rn.add_argument("run_id", type=int)
    sp_rn.add_argument("--session-name", required=True)
    sp_rn.add_argument("--worker-id", default="")


def run_session_cli(args: Any, client: Any, store: Any) -> int:
    """Execute ``run-show`` or ``run-session`` via HTTP API or local SQLite."""
    if args.cmd == "run-show":
        if client is not None:
            res = client._req("GET", f"/api/runs/{int(args.run_id)}")
        else:
            res = {"run": store.get_run(int(args.run_id))}
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            r = res.get("run") or {}
            print(f"Run #{r.get('id')} task={r.get('task_id')} worker={r.get('worker_id')} session_name={r.get('session_name') or ''}")
        return 0
    if client is not None:
        payload: Dict[str, Any] = {"session_name": args.session_name}
        if args.worker_id:
            payload["worker_id"] = args.worker_id
        res = client._req("PATCH", f"/api/tasks/{quote(args.task_id, safe='')}/runs/{int(args.run_id)}", payload)
    else:
        res = store.update_run_session_name(
            args.task_id, int(args.run_id), args.session_name, worker_id=args.worker_id, is_admin=True
        )
    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        r = res.get("run") or {}
        print(f"Updated run #{r.get('id')} session_name={r.get('session_name') or ''}")
    return 0


def _cli_main(argv: Iterable[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="board.sessions", description="Build or sanitize §18 session names")
    sp = p.add_subparsers(dest="cmd", required=True)
    b = sp.add_parser("build")
    b.add_argument("--task-id", default="")
    b.add_argument("--title", default="")
    b.add_argument("--worker-id", default="")
    b.add_argument("--lane", default="general")
    b.add_argument("--parent-id", default="")
    b.add_argument("--standing", action="store_true")
    st = sp.add_parser("standing")
    st.add_argument("--worker-id", default="")
    st.add_argument("--lane", default="general")
    st.add_argument("--task-id", default="")
    sn = sp.add_parser("sanitize")
    sn.add_argument("text")
    dn = sp.add_parser("dirname")
    dn.add_argument("text")
    args = p.parse_args(list(argv))
    if args.cmd == "build":
        print(build_session_name(task_id=args.task_id, title=args.title, worker_id=args.worker_id, lane=args.lane, parent_id=args.parent_id, standing=args.standing))
    elif args.cmd == "standing":
        print(build_standing_session_name(worker_id=args.worker_id, lane=args.lane, task_id=args.task_id))
    elif args.cmd == "sanitize":
        print(sanitize_session_name(args.text))
    elif args.cmd == "dirname":
        print(sanitize_session_dirname(args.text))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))
