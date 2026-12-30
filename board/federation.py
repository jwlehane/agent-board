"""board/federation.py — Hub-and-spoke multi-board federation manager (stdlib only).

Stores remote spoke boards in SQLite (``remote_boards``), fans out concurrent
``GET /api/today`` aggregation with visible health alerts when a spoke is
unreachable, validates board URLs via ``board.webhooks.is_valid_webhook_url``,
and supports opt-in card dispatch with bidirectional ``remote_ref`` linking.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from board import __version__
from board.webhooks import is_valid_webhook_url

MAX_FEDERATION_WORKERS = 6
MAX_VISIBLE_ITEMS = 50
DEFAULT_VISIBLE_ITEMS = 10
REMOTE_TODAY_LIMIT = 25


def _err(message: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(message, status_code)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    if _table_exists(conn, table) and column not in {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def apply_migration_v16(conn: sqlite3.Connection) -> None:
    """Idempotently add workspace/remote_ref columns and remote_boards table."""
    for tbl, col in (("tasks", "workspace"), ("tasks", "remote_ref"), ("lanes", "workspace"), ("schedules", "workspace")):
        _add_column_if_missing(conn, tbl, col, "TEXT NOT NULL DEFAULT ''")
    if _table_exists(conn, "tasks"):
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_workspace ON tasks(workspace)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS remote_boards (id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, "
        "token TEXT NOT NULL DEFAULT '', workspace TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, "
        "allow_dispatch INTEGER NOT NULL DEFAULT 0, last_sync_at INTEGER, last_status TEXT NOT NULL DEFAULT '', "
        "last_error TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT 'human', "
        "created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)"
    )


def _clean_single_line(val: Any, label: str, *, max_len: int = 128, required: bool = False) -> str:
    raw = str(val or "").strip()
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise _err(f"{label} must not contain line breaks or control characters.", 400)
    if required and not raw:
        raise _err(f"{label} is required.", 400)
    return raw[:max_len]


def _normalize_board_url(url: Any) -> str:
    raw = str(url or "").strip().rstrip("/")
    if not raw or any(ch.isspace() for ch in raw) or "\x00" in raw or not is_valid_webhook_url(raw):
        raise _err("Board URL must be a valid http:// or https:// URL without whitespace.", 400)
    return raw


def _clean_token(token: Any) -> str:
    raw = str(token or "").strip()
    if any(ch.isspace() for ch in raw) or "\x00" in raw:
        raise _err("Board token must not contain whitespace or control characters.", 400)
    return raw


def _redact_text(text: str, secret: str) -> str:
    out = str(text or "")
    return (out.replace(secret, "***") if secret and secret in out else out)[:300]


def _extract_today_items(payload: Any) -> List[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    for key in ("items", "visible"):
        if isinstance(payload.get(key), list):
            return [it for it in payload[key] if isinstance(it, dict)]
    return [it for k in ("top", "more") if isinstance(payload.get(k), list) for it in payload[k] if isinstance(it, dict)]


def _single_task_id(item: Dict[str, Any]) -> str:
    tids = item.get("task_ids")
    if isinstance(tids, list) and len(tids) == 1 and tids[0]:
        return str(tids[0])
    action = item.get("action")
    return str(action["task_id"]) if isinstance(action, dict) and action.get("task_id") else ""


def _annotate_item(item: Dict[str, Any], *, board_id: str, board_name: str, board_url: str, is_remote: bool) -> Dict[str, Any]:
    copy = dict(item)
    clean_url = (board_url or "").strip().rstrip("/")
    tid = _single_task_id(copy)
    copy["deep_link"] = (f"{clean_url}/#task/{tid}" if clean_url else f"/#task/{tid}") if tid else ""
    if is_remote:
        orig_key = str(copy.get("key") or copy.get("kind") or "item")
        copy["key"] = f"{board_id}:{orig_key}"
    copy.update({"board_id": board_id, "board_name": board_name, "board_url": clean_url, "is_remote": is_remote})
    return copy


def _unreachable_entry(board: Dict[str, Any], reason: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
    bid, bname, burl = board["id"], board["name"], board["url"]
    health_item = {
        "key": f"{bid}:remote_unreachable", "kind": "remote_unreachable", "tier": "health",
        "title": f"Remote board '{bname}' unreachable",
        "why": f"Could not fetch Today from {burl} ({reason[:180]}).",
        "action": {"label": "Check remote board connection or token", "task_id": None, "lane": None},
        "task_ids": [], "lane": "", "priority": 5, "wait_sec": 0, "score": 600,
        "board_id": bid, "board_name": bname, "board_url": burl, "is_remote": True, "deep_link": burl,
    }
    summary = {
        "id": bid, "name": bname, "url": burl, "workspace": board["workspace"],
        "is_local": False, "ok": False, "error": reason, "item_count": 0,
    }
    return summary, [health_item], False


def _rank_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    items.sort(key=lambda it: (-float(it.get("score") or 0), str(it.get("key") or "")))
    for rank, it in enumerate(items, 1):
        it["rank"] = rank
    return items


def annotate_local_today(
    *, local_today: Dict[str, Any], local_board_id: str, local_board_name: str,
    local_board_url: str = "", visible: int = DEFAULT_VISIBLE_ITEMS, workspace: str = "",
) -> Dict[str, Any]:
    """Return a federation-shaped Today payload containing only local board items."""
    vis = max(1, min(MAX_VISIBLE_ITEMS, int(visible)))
    clean_url = (local_board_url or "").strip().rstrip("/")
    items = _rank_items([
        _annotate_item(it, board_id=local_board_id, board_name=local_board_name, board_url=clean_url, is_remote=False)
        for it in _extract_today_items(local_today)
    ])
    summary = {
        "id": local_board_id, "name": local_board_name, "url": clean_url,
        "workspace": (workspace or "").strip(), "is_local": True, "ok": True, "error": "", "item_count": len(items),
    }
    return {
        "boards": [summary], "items": items, "visible": items[:vis],
        "total": len(items), "unreachable_count": 0, "generated_at": int(time.time()),
    }


def _http_json(
    method: str, url: str, *, token: str = "", body: Optional[Dict[str, Any]] = None, timeout: float = 4.0,
) -> Tuple[Optional[int], Any, str]:
    headers = {"Accept": "application/json", "User-Agent": f"agent-board-federation/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    status: Optional[int] = None
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read().decode("utf-8", errors="replace")
            return (status, json.loads(raw), "") if raw.strip() else (status, {}, "")
    except ValueError as exc:
        return status, None, _redact_text(f"Invalid JSON response: {exc}", token)
    except HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = ""
        return int(exc.code), None, _redact_text(f"HTTP {int(exc.code)}: {detail}".strip(": "), token)
    except URLError as exc:
        return None, None, _redact_text(str(getattr(exc, "reason", exc)), token)
    except Exception as exc:
        return None, None, _redact_text(str(exc), token)


class FederationManager:
    """Manages remote spoke registrations, health checks, Today rollup, and dispatch."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def _connect(self) -> sqlite3.Connection:
        return self.store._connect()

    @staticmethod
    def _format_board(row: sqlite3.Row, *, include_secret: bool = False) -> Dict[str, Any]:
        tok = str(row["token"] or "")
        hint = (tok[:8] + "...") if len(tok) > 8 else ("***" if tok else "")
        out: Dict[str, Any] = {
            "id": str(row["id"]), "name": str(row["name"]), "url": str(row["url"]),
            "workspace": str(row["workspace"] or ""), "enabled": bool(row["enabled"]),
            "allow_dispatch": bool(row["allow_dispatch"]), "has_token": bool(tok), "token_hint": hint,
            "last_sync_at": row["last_sync_at"], "last_status": str(row["last_status"] or ""),
            "last_error": str(row["last_error"] or ""), "created_by": str(row["created_by"] or "human"),
            "created_at": int(row["created_at"] or 0), "updated_at": int(row["updated_at"] or 0),
        }
        if include_secret:
            out["token"] = tok
        return out

    def _list_boards_internal(self, *, include_secret: bool = False) -> List[Dict[str, Any]]:
        with self.store._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM remote_boards ORDER BY created_at ASC, name ASC").fetchall()
                return [self._format_board(r, include_secret=include_secret) for r in rows]
            finally:
                conn.close()

    def list_boards(self) -> List[Dict[str, Any]]:
        """List all registered remote boards with bearer tokens redacted."""
        return self._list_boards_internal(include_secret=False)

    def get_board(self, board_id: str, *, include_secret: bool = False) -> Dict[str, Any]:
        """Return a single remote board by ID, or raise HTTP 404."""
        bid = str(board_id or "").strip()
        with self.store._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM remote_boards WHERE id=?", (bid,)).fetchone()
                if not row:
                    raise _err(f"Remote board '{bid}' not found.", 404)
                return self._format_board(row, include_secret=include_secret)
            finally:
                conn.close()

    def _tx(self, fn: Any) -> Any:
        with self.store._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = fn(conn)
                conn.execute("COMMIT")
                return res
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def create_board(
        self, *, name: str, url: str, token: str = "", workspace: str = "",
        enabled: bool = True, allow_dispatch: bool = False, created_by: str = "human",
    ) -> Dict[str, Any]:
        """Register a new remote spoke board after validating name, URL, and uniqueness."""
        clean_name = _clean_single_line(name, "Board name", max_len=120, required=True)
        norm_url = _normalize_board_url(url)
        clean_tok = _clean_token(token)
        clean_ws = _clean_single_line(workspace, "Workspace", max_len=64)
        clean_actor = _clean_single_line(created_by or "human", "created_by", max_len=80) or "human"
        bid, now = f"brd_{secrets.token_hex(6)}", int(time.time())

        def _op(conn: sqlite3.Connection) -> Dict[str, Any]:
            if conn.execute("SELECT 1 FROM remote_boards WHERE LOWER(RTRIM(url, '/')) = LOWER(?)", (norm_url,)).fetchone():
                raise _err(f"Remote board with URL '{norm_url}' already exists.", 409)
            conn.execute(
                "INSERT INTO remote_boards(id, name, url, token, workspace, enabled, allow_dispatch, "
                "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bid, clean_name, norm_url, clean_tok, clean_ws, int(bool(enabled)), int(bool(allow_dispatch)), clean_actor, now, now),
            )
            return self._format_board(conn.execute("SELECT * FROM remote_boards WHERE id=?", (bid,)).fetchone(), include_secret=False)

        return self._tx(_op)

    def update_board(self, board_id: str, *, clear_token: bool = False, **fields: Any) -> Dict[str, Any]:
        """Update remote board settings, preserving existing token unless replaced or cleared."""
        bid, now = str(board_id or "").strip(), int(time.time())

        def _op(conn: sqlite3.Connection) -> Dict[str, Any]:
            row = conn.execute("SELECT * FROM remote_boards WHERE id=?", (bid,)).fetchone()
            if not row:
                raise _err(f"Remote board '{bid}' not found.", 404)
            name, url, token = str(row["name"]), str(row["url"]), str(row["token"] or "")
            workspace, enabled, allow_dispatch = str(row["workspace"] or ""), int(row["enabled"] or 0), int(row["allow_dispatch"] or 0)
            if "name" in fields:
                name = _clean_single_line(fields["name"], "Board name", max_len=120, required=True)
            if "url" in fields:
                url = _normalize_board_url(fields["url"])
                if conn.execute("SELECT 1 FROM remote_boards WHERE id != ? AND LOWER(RTRIM(url, '/')) = LOWER(?)", (bid, url)).fetchone():
                    raise _err(f"Remote board with URL '{url}' already exists.", 409)
            if clear_token:
                token = ""
            elif "token" in fields and str(fields["token"] or "").strip():
                token = _clean_token(fields["token"])
            if "workspace" in fields:
                workspace = _clean_single_line(fields["workspace"], "Workspace", max_len=64)
            if "enabled" in fields:
                enabled = int(bool(fields["enabled"]))
            if "allow_dispatch" in fields:
                allow_dispatch = int(bool(fields["allow_dispatch"]))
            conn.execute(
                "UPDATE remote_boards SET name=?, url=?, token=?, workspace=?, enabled=?, allow_dispatch=?, updated_at=? WHERE id=?",
                (name, url, token, workspace, enabled, allow_dispatch, now, bid),
            )
            return self._format_board(conn.execute("SELECT * FROM remote_boards WHERE id=?", (bid,)).fetchone(), include_secret=False)

        return self._tx(_op)

    def delete_board(self, board_id: str) -> Dict[str, Any]:
        """Remove a remote board registration."""
        bid = str(board_id or "").strip()

        def _op(conn: sqlite3.Connection) -> Dict[str, Any]:
            if conn.execute("DELETE FROM remote_boards WHERE id=?", (bid,)).rowcount == 0:
                raise _err(f"Remote board '{bid}' not found.", 404)
            return {"ok": True, "deleted": True, "id": bid}

        return self._tx(_op)

    def _record_sync_status(self, board_id: str, status: str, error: str) -> None:
        now, msg = int(time.time()), str(error or "")[:300]
        try:
            self._tx(lambda c: c.execute(
                "UPDATE remote_boards SET last_sync_at=?, last_status=?, last_error=?, updated_at=? WHERE id=?",
                (now, status, msg, now, board_id),
            ))
        except Exception:
            pass

    def test_board(self, board_id: str, *, timeout: float = 4.0) -> Dict[str, Any]:
        """Probe GET <url>/health and (if token is set) GET <url>/api/me."""
        board = self.get_board(board_id, include_secret=True)
        base_url, token, started = board["url"], board["token"], time.monotonic()
        status_code, health_data, err = _http_json("GET", f"{base_url}/health", timeout=timeout)
        remote_version = remote_board_name = identity_label = ""
        ok = False
        if status_code is not None and 200 <= status_code < 300 and isinstance(health_data, dict):
            remote_version = str(health_data.get("version") or "")
            remote_board_name = str(health_data.get("board_name") or "")
            ok = True
            if token:
                me_status, me_data, me_err = _http_json("GET", f"{base_url}/api/me", token=token, timeout=timeout)
                status_code = me_status
                if me_status is not None and 200 <= me_status < 300 and isinstance(me_data, dict):
                    ident = me_data.get("identity") if isinstance(me_data.get("identity"), dict) else {}
                    identity_label = str(ident.get("label") or ident.get("harness") or ident.get("role") or "")
                else:
                    ok = False
                    err = me_err or "Authentication failed against /api/me"
        elif not err:
            err = f"Unexpected response from /health (HTTP {status_code})"
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        self._record_sync_status(board["id"], "ok" if ok else "error", "" if ok else err)
        return {
            "ok": ok, "status_code": status_code, "latency_ms": latency_ms, "remote_version": remote_version,
            "remote_board_name": remote_board_name, "identity_label": identity_label, "error": "" if ok else err,
        }

    def _fetch_spoke_today(self, board: Dict[str, Any], *, workspace: str, timeout: float) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
        bid, bname, burl = board["id"], board["name"], board["url"]
        qs = f"visible={REMOTE_TODAY_LIMIT}" + (f"&workspace={quote(workspace, safe='')}" if workspace else "")
        status, data, err = _http_json("GET", f"{burl}/api/today?{qs}", token=board["token"], timeout=timeout)
        if status is not None and 200 <= status < 300 and isinstance(data, dict):
            self._record_sync_status(bid, "ok", "")
            items = [_annotate_item(it, board_id=bid, board_name=bname, board_url=burl, is_remote=True) for it in _extract_today_items(data)]
            return {"id": bid, "name": bname, "url": burl, "workspace": board["workspace"], "is_local": False, "ok": True, "error": "", "item_count": len(items)}, items, True
        reason = err or f"HTTP {status} or invalid payload"
        self._record_sync_status(bid, "error", reason)
        return _unreachable_entry(board, reason)

    def aggregate_today(
        self, *, local_today: Dict[str, Any], local_board_id: str, local_board_name: str,
        local_board_url: str = "", visible: int = DEFAULT_VISIBLE_ITEMS, workspace: str = "", timeout: float = 4.0,
    ) -> Dict[str, Any]:
        """Merge local Today items with enabled remote spokes, surfacing unreachable spokes."""
        vis = max(1, min(MAX_VISIBLE_ITEMS, int(visible)))
        ws_filter = (workspace or "").strip()
        base = annotate_local_today(
            local_today=local_today, local_board_id=local_board_id, local_board_name=local_board_name,
            local_board_url=local_board_url, visible=vis, workspace=ws_filter,
        )
        merged, boards_summary = list(base["items"]), list(base["boards"])
        eligible = [
            b for b in self._list_boards_internal(include_secret=True)
            if b["enabled"] and not (ws_filter and (b.get("workspace") or "").strip() and b["workspace"].strip().lower() != ws_filter.lower())
        ]
        results_by_id: Dict[str, Tuple[Dict[str, Any], List[Dict[str, Any]], bool]] = {}
        if eligible:
            with ThreadPoolExecutor(max_workers=MAX_FEDERATION_WORKERS) as pool:
                futs = {pool.submit(self._fetch_spoke_today, b, workspace=ws_filter, timeout=timeout): b for b in eligible}
                for fut in as_completed(futs):
                    b = futs[fut]
                    try:
                        results_by_id[b["id"]] = fut.result()
                    except Exception as exc:
                        reason = _redact_text(str(exc), b["token"])
                        self._record_sync_status(b["id"], "error", reason)
                        results_by_id[b["id"]] = _unreachable_entry(b, reason)
        unreachable_count = 0
        for b in eligible:
            summary, items, ok = results_by_id[b["id"]]
            boards_summary.append(summary)
            merged.extend(items)
            unreachable_count += int(not ok)
        _rank_items(merged)
        return {
            "boards": boards_summary, "items": merged, "visible": merged[:vis],
            "total": len(merged), "unreachable_count": unreachable_count, "generated_at": int(time.time()),
        }

    def dispatch_to_board(
        self, board_id: str, *, title: str, body: str = "", role: str = "general", tier: str = "notify",
        priority: int = 2, workspace: str = "", local_task_id: str = "", local_board_id: str = "",
        local_board_url: str = "", actor: str = "human", timeout: float = 5.0, **_extra: Any,
    ) -> Dict[str, Any]:
        """Create a task on an opted-in remote spoke board and link local remote_ref."""
        from board import installs as installs_mod
        installs_mod.reject_install_request_in_payload(_extra, "federation")
        board = self.get_board(board_id, include_secret=True)
        if not board["allow_dispatch"]:
            raise _err("Dispatch is disabled for this remote board.", 403)
        clean_title = _clean_single_line(title, "Task title", max_len=240, required=True)
        token = board["token"]
        if not token:
            raise _err("Remote board token is required to dispatch tasks.", 400)
        burl, bname = board["url"], board["name"]
        ws = _clean_single_line(workspace or board["workspace"], "Workspace", max_len=64)
        try:
            prio = max(0, min(5, int(priority)))
        except (TypeError, ValueError):
            raise _err("Invalid integer for 'priority'.", 400)
        payload: Dict[str, Any] = {
            "title": clean_title, "body": str(body or ""), "role": (role or "general").strip() or "general",
            "tier": (tier or "notify").strip() or "notify", "priority": prio,
            "created_by": f"federation:{local_board_id or actor}",
        }
        if ws:
            payload["workspace"] = ws
        local_tid = str(local_task_id or "").strip()
        if local_tid:
            lurl = (local_board_url or "").strip().rstrip("/")
            payload["remote_ref"] = f"{local_board_id}:{local_tid}|{lurl}/#task/{local_tid}" if lurl else f"{local_board_id}:{local_tid}"
        status, resp_data, err = _http_json("POST", f"{burl}/api/tasks", token=token, body=payload, timeout=timeout)
        if status is None or not (200 <= status < 300) or not isinstance(resp_data, dict):
            reason = err or f"HTTP {status} from remote board"
            self._record_sync_status(board_id, "error", reason)
            raise _err(f"Remote dispatch failed: {reason}", 502)
        self._record_sync_status(board_id, "ok", "")
        remote_task = resp_data.get("task") if isinstance(resp_data.get("task"), dict) else resp_data
        remote_id = str(remote_task.get("id") or "")
        remote_url = f"{burl}/#task/{remote_id}" if remote_id else burl
        if local_tid:
            ref_val = f"{board_id}:{remote_id}|{remote_url}" if remote_id else f"{board_id}|{remote_url}"
            self._link_local_task(local_tid, ref_val, bname, remote_id, remote_url, actor)
        return {"ok": True, "board_id": board_id, "board_name": bname, "remote_task": remote_task, "remote_url": remote_url}

    def _link_local_task(self, local_task_id: str, remote_ref: str, board_name: str, remote_id: str, remote_url: str, actor: str) -> None:
        now = int(time.time())
        try:
            def _op(conn: sqlite3.Connection) -> None:
                if "remote_ref" in {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}:
                    conn.execute("UPDATE tasks SET remote_ref=?, updated_at=? WHERE id=?", (remote_ref, now, local_task_id))

            self._tx(_op)
        except Exception:
            pass
        try:
            suffix = f" ({remote_id})" if remote_id else ""
            self.store.add_comment(local_task_id, actor or "federation", f"[Federation] Dispatched to remote board '{board_name}'{suffix}: {remote_url}")
        except Exception:
            pass
