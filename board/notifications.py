"""board/notifications.py — Notification channel persistence, dispatch & stale alerts (stdlib only)."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from board.notification_adapters import (
    ALL_EVENTS,
    DEFAULT_EVENTS,
    SECRET_FIELDS_BY_KIND,
    VALID_CHANNEL_KINDS,
    _clean_single_line,
    _err,
    build_adapter_request,
    format_event_message,
    normalize_events,
    normalize_roles,
    redact_channel_config,
    validate_channel_config,
)
from board.webhooks import emit_event, is_valid_webhook_url

DEFAULT_STALE_COOLDOWN_SEC = 86400
MAX_DELIVERIES_PER_CHANNEL = 100

__all__ = [
    "ALL_EVENTS",
    "DEFAULT_EVENTS",
    "DEFAULT_STALE_COOLDOWN_SEC",
    "MAX_DELIVERIES_PER_CHANNEL",
    "NotificationManager",
    "VALID_CHANNEL_KINDS",
    "build_adapter_request",
    "dispatch_event",
    "format_event_message",
    "normalize_events",
    "normalize_roles",
    "redact_channel_config",
    "validate_channel_config",
]


def _format_channel(row: sqlite3.Row) -> Dict[str, Any]:
    cfg = json.loads(row["config_json"] or "{}")
    red_cfg, summary = redact_channel_config(str(row["kind"]), cfg)
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "kind": str(row["kind"]),
        "target_summary": summary,
        "config": red_cfg,
        "events": json.loads(row["events_json"] or "[]"),
        "roles": json.loads(row["roles_json"] or '["*"]'),
        "min_priority": int(row["min_priority"] or 0),
        "enabled": bool(row["enabled"]),
        "last_sent_at": row["last_sent_at"],
        "last_status": str(row["last_status"] or ""),
        "last_error": str(row["last_error"] or ""),
        "created_by": str(row["created_by"] or "human"),
        "created_at": int(row["created_at"] or 0),
        "updated_at": int(row["updated_at"] or 0),
    }


def _row_matches_event(row: sqlite3.Row, event: str, data: Dict[str, Any]) -> bool:
    if not int(row["enabled"] or 0):
        return False
    events = json.loads(row["events_json"] or "[]")
    if "*" not in events and event not in events:
        return False
    roles = [str(r).lower() for r in json.loads(row["roles_json"] or '["*"]')]
    ev_role = str(data.get("role") or "").strip().lower()
    if "*" not in roles and ev_role and ev_role not in roles:
        return False
    min_prio = int(row["min_priority"] or 0)
    if min_prio > 0 and data.get("priority") not in (None, ""):
        try:
            if int(data["priority"]) < min_prio:
                return False
        except (TypeError, ValueError):
            pass
    return True


def _deliver_and_record(
    db_path: Path,
    row_dict: Dict[str, Any],
    event: str,
    data: Dict[str, Any],
    *,
    board_url: str = "",
    board_name: str = "",
    timeout: float = 5.0,
) -> Dict[str, Any]:
    cid = str(row_dict["id"])
    kind = str(row_dict["kind"])
    cfg = json.loads(row_dict.get("config_json") or "{}")
    task_id = str(data.get("task_id") or "")
    delivery_id = f"dlv_{secrets.token_hex(6)}"
    started = time.monotonic()
    ok = False
    status_code: Optional[int] = None
    error = ""
    try:
        url, body, headers = build_adapter_request(
            kind, cfg, event, data, board_url=board_url, board_name=board_name, delivery_id=delivery_id
        )
        req = Request(url, data=body, headers=headers, method="POST")
        with urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            resp_raw = resp.read()
        ok = 200 <= status_code < 300
        if kind == "telegram" and resp_raw:
            try:
                parsed = json.loads(resp_raw.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    ok = False
                    error = str(parsed.get("description") or "Telegram API returned ok=false")[:300]
            except ValueError:
                pass
    except HTTPError as exc:
        status_code = int(exc.code)
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        error = f"HTTP {status_code}: {detail}".strip(": ")[:300]
    except URLError as exc:
        error = str(getattr(exc, "reason", exc))[:300]
    except Exception as exc:
        error = str(exc)[:300]

    latency_ms = max(0, int((time.monotonic() - started) * 1000))
    now = int(time.time())
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO notification_deliveries(channel_id, event, task_id, ok, status_code, latency_ms, error, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (cid, event, task_id, 1 if ok else 0, status_code, latency_ms, error, now),
                )
                conn.execute(
                    "DELETE FROM notification_deliveries WHERE channel_id=? AND id NOT IN ("
                    "SELECT id FROM notification_deliveries WHERE channel_id=? ORDER BY id DESC LIMIT ?)",
                    (cid, cid, MAX_DELIVERIES_PER_CHANNEL),
                )
                conn.execute(
                    "UPDATE notification_channels SET last_sent_at=?, last_status=?, last_error=?, updated_at=? WHERE id=?",
                    (now, "ok" if ok else "error", error, now, cid),
                )
        finally:
            conn.close()
    except Exception:
        pass
    return {"ok": ok, "status_code": status_code, "latency_ms": latency_ms, "error": error, "delivery_id": delivery_id}


def dispatch_event(db_path: Path | str, event: str, data: Dict[str, Any], *, board_url: str = "", board_name: str = "") -> None:
    """Fan out an emitted board event to matching enabled DB channels on daemon threads."""
    path = Path(db_path)
    if not path.is_file():
        return
    try:
        conn = sqlite3.connect(str(path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_channels'").fetchone():
                return
            rows = conn.execute("SELECT * FROM notification_channels WHERE enabled=1").fetchall()
        finally:
            conn.close()
    except Exception:
        return

    for row_dict in (dict(r) for r in rows if _row_matches_event(r, event, data)):
        threading.Thread(
            target=_deliver_and_record,
            args=(path, row_dict, event, dict(data)),
            kwargs={"board_url": board_url, "board_name": board_name},
            name=f"notif-{row_dict['kind']}-{event}",
            daemon=True,
        ).start()


class NotificationManager:
    def __init__(self, store: Any):
        self.store = store
        self.db_path = Path(store.db_path)

    def _connect(self) -> sqlite3.Connection:
        return self.store._connect()

    def list_channels(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM notification_channels ORDER BY created_at DESC, id ASC").fetchall()
            return [_format_channel(r) for r in rows]
        finally:
            conn.close()

    def get_channel(self, channel_id: str) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM notification_channels WHERE id=?", (channel_id,)).fetchone()
            if not row:
                raise _err(f"Notification channel '{channel_id}' not found.", 404)
            return _format_channel(row)
        finally:
            conn.close()

    def create_channel(
        self,
        *,
        name: str,
        kind: str,
        config: Dict[str, Any],
        events: Any = None,
        roles: Any = None,
        min_priority: int = 0,
        enabled: bool = True,
        created_by: str = "human",
    ) -> Dict[str, Any]:
        clean_name = _clean_single_line(name, 100)
        if not clean_name:
            raise _err("Channel 'name' is required.")
        clean_kind = str(kind or "").strip().lower()
        clean_cfg = validate_channel_config(clean_kind, config)
        clean_events = normalize_events(events)
        clean_roles = normalize_roles(roles)
        prio = max(0, min(5, int(min_priority)))
        cid = f"ntf_{secrets.token_hex(5)}"
        now = int(time.time())
        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO notification_channels(id, name, kind, config_json, events_json, roles_json, "
                    "min_priority, enabled, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        cid, clean_name, clean_kind, json.dumps(clean_cfg), json.dumps(clean_events),
                        json.dumps(clean_roles), prio, 1 if enabled else 0, created_by, now, now,
                    ),
                )
            return _format_channel(conn.execute("SELECT * FROM notification_channels WHERE id=?", (cid,)).fetchone())
        finally:
            conn.close()

    def update_channel(self, channel_id: str, **fields: Any) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM notification_channels WHERE id=?", (channel_id,)).fetchone()
            if not row:
                raise _err(f"Notification channel '{channel_id}' not found.", 404)
            kind = str(row["kind"])
            new_name = _clean_single_line(fields["name"], 100) if "name" in fields and fields["name"] is not None else str(row["name"])
            if not new_name:
                raise _err("Channel 'name' cannot be empty.")
            merged_cfg = dict(json.loads(row["config_json"] or "{}"))
            if "config" in fields and fields["config"] is not None:
                if not isinstance(fields["config"], dict):
                    raise _err("config must be a JSON object.")
                incoming = fields["config"]
                clear_sec = bool(fields.get("clear_secret"))
                secret_fields = SECRET_FIELDS_BY_KIND.get(kind, ())
                for fk, fv in incoming.items():
                    if fk in secret_fields and fv in (None, ""):
                        if clear_sec:
                            merged_cfg.pop(fk, None)
                        continue
                    merged_cfg[fk] = fv
                if clear_sec:
                    for sf in secret_fields:
                        if sf not in incoming or incoming[sf] in (None, ""):
                            merged_cfg.pop(sf, None)
            clean_cfg = validate_channel_config(kind, merged_cfg)
            new_events = normalize_events(fields["events"]) if "events" in fields else json.loads(row["events_json"] or "[]")
            new_roles = normalize_roles(fields["roles"]) if "roles" in fields else json.loads(row["roles_json"] or '["*"]')
            new_prio = max(0, min(5, int(fields["min_priority"]))) if "min_priority" in fields and fields["min_priority"] is not None else int(row["min_priority"] or 0)
            new_enabled = (1 if fields["enabled"] else 0) if "enabled" in fields and fields["enabled"] is not None else int(row["enabled"] or 0)
            now = int(time.time())
            with conn:
                conn.execute(
                    "UPDATE notification_channels SET name=?, config_json=?, events_json=?, roles_json=?, "
                    "min_priority=?, enabled=?, updated_at=? WHERE id=?",
                    (new_name, json.dumps(clean_cfg), json.dumps(new_events), json.dumps(new_roles), new_prio, new_enabled, now, channel_id),
                )
            return _format_channel(conn.execute("SELECT * FROM notification_channels WHERE id=?", (channel_id,)).fetchone())
        finally:
            conn.close()

    def delete_channel(self, channel_id: str) -> Dict[str, Any]:
        conn = self._connect()
        try:
            with conn:
                if conn.execute("DELETE FROM notification_channels WHERE id=?", (channel_id,)).rowcount == 0:
                    raise _err(f"Notification channel '{channel_id}' not found.", 404)
                conn.execute("DELETE FROM notification_deliveries WHERE channel_id=?", (channel_id,))
            return {"ok": True, "deleted": True, "id": channel_id}
        finally:
            conn.close()

    def list_deliveries(self, channel_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        lim = max(1, min(100, int(limit)))
        conn = self._connect()
        try:
            if not conn.execute("SELECT 1 FROM notification_channels WHERE id=?", (channel_id,)).fetchone():
                raise _err(f"Notification channel '{channel_id}' not found.", 404)
            rows = conn.execute(
                "SELECT * FROM notification_deliveries WHERE channel_id=? ORDER BY id DESC LIMIT ?", (channel_id, lim)
            ).fetchall()
            return [
                {
                    "id": int(r["id"]), "channel_id": str(r["channel_id"]), "event": str(r["event"]),
                    "task_id": str(r["task_id"] or ""), "ok": bool(r["ok"]), "status_code": r["status_code"],
                    "latency_ms": int(r["latency_ms"] or 0), "error": str(r["error"] or ""),
                    "created_at": int(r["created_at"] or 0),
                }
                for r in rows
            ]
        finally:
            conn.close()

    def send_to_channel(self, raw_row: Dict[str, Any], event: str, data: Dict[str, Any], *, board_url: str = "", board_name: str = "", timeout: float = 5.0) -> Dict[str, Any]:
        return _deliver_and_record(self.db_path, raw_row, event, data, board_url=board_url, board_name=board_name, timeout=timeout)

    def test_channel(self, channel_id: str, *, board_url: str = "", board_name: str = "", timeout: float = 5.0) -> Dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM notification_channels WHERE id=?", (channel_id,)).fetchone()
            if not row:
                raise _err(f"Notification channel '{channel_id}' not found.", 404)
            raw_row = dict(row)
        finally:
            conn.close()
        res = self.send_to_channel(
            raw_row, "notification.test", {"task_id": "t_test", "title": "Test Notification", "role": "general", "priority": 3},
            board_url=board_url, board_name=board_name, timeout=timeout,
        )
        res["channel"] = self.get_channel(channel_id)
        return res

    def has_stale_listeners(self) -> bool:
        if is_valid_webhook_url(os.environ.get("AGENT_BOARD_WEBHOOK_URL") or ""):
            return True
        conn = self._connect()
        try:
            for r in conn.execute("SELECT events_json FROM notification_channels WHERE enabled=1").fetchall():
                evs = json.loads(r["events_json"] or "[]")
                if "task.stale" in evs or "*" in evs:
                    return True
            return False
        finally:
            conn.close()

    def check_stale_alerts(self, *, cooldown_sec: int = DEFAULT_STALE_COOLDOWN_SEC, dry_run: bool = False, board_url: str = "", board_name: str = "") -> Dict[str, Any]:
        now = int(time.time())
        cooldown = max(60, int(cooldown_sec))
        tasks = self.store.list_tasks(limit=500, include_archived=False)
        stale_candidates = [
            t for t in tasks
            if t.get("status") in ("ready", "running", "blocked")
            and not str(t.get("title") or "").strip().lower().startswith("[pinned]")
            and t.get("stale_level") in ("warn", "danger")
        ]
        alerted: List[Dict[str, Any]] = []
        conn = self._connect()
        try:
            for t in stale_candidates:
                tid = str(t["id"])
                if conn.execute(
                    "SELECT 1 FROM events WHERE task_id=? AND kind='stale_alert' AND created_at >= ? LIMIT 1",
                    (tid, now - cooldown),
                ).fetchone():
                    continue
                payload = {
                    "task_id": tid, "title": t["title"], "role": t["role"], "status": t["status"],
                    "stale_level": t["stale_level"], "days_idle": t.get("days_idle", 0), "priority": t.get("priority", 1),
                }
                alerted.append(payload)
                if not dry_run:
                    with conn:
                        conn.execute(
                            "INSERT INTO events(task_id, kind, payload, created_at) VALUES (?, 'stale_alert', ?, ?)",
                            (tid, json.dumps(payload), now),
                        )
        finally:
            conn.close()
        if not dry_run:
            for p in alerted:
                emit_event("task.stale", p)
        return {"checked": len(stale_candidates), "alerted": alerted, "dry_run": bool(dry_run)}

    def tick_stale_alerts(self, *, board_url: str = "", board_name: str = "") -> Dict[str, Any]:
        if not self.has_stale_listeners():
            return {"checked": 0, "alerted": [], "skipped": True}
        return self.check_stale_alerts(dry_run=False, board_url=board_url, board_name=board_name)
