"""Non-blocking outbound event webhook & notification emitter (stdlib only).

Set ``AGENT_BOARD_WEBHOOK_URL`` to receive JSON POST notifications on key
lifecycle events (``task.gate_pending``, ``task.review``, ``task.blocked``,
``task.unblocked``, ``task.stale``, ``task.done``, ``task.approved``).
Optionally set ``AGENT_BOARD_WEBHOOK_SECRET`` to sign payloads with
``X-Agent-Board-Signature: sha256=<hex>``.

Also fans out events to DB-configured push notification channels (Telegram,
Slack, Discord, ntfy, custom HMAC webhooks) whenever a thread-local board DB
path has been set via ``set_thread_db()``.

Always fails open on background daemon threads so a slow or unreachable
receiver never blocks board operations.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from board import __version__

_THREAD_LOCAL = threading.local()
_CTX_LOCK = threading.Lock()
_BOARD_CONTEXT: Dict[str, Tuple[str, str]] = {}


def set_thread_db(db_path: Path | str | None) -> None:
    """Associate the current thread with the active board SQLite path."""
    _THREAD_LOCAL.db_path = str(Path(db_path).resolve()) if db_path else None


def register_board_context(db_path: Path | str, board_url: str = "", board_name: str = "") -> None:
    """Register public URL and board name for outbound notification formatting."""
    key = str(Path(db_path).resolve())
    with _CTX_LOCK:
        _BOARD_CONTEXT[key] = ((board_url or "").strip().rstrip("/"), (board_name or "").strip())


def unregister_board_context(db_path: Path | str) -> None:
    """Remove registered board context on server shutdown."""
    key = str(Path(db_path).resolve())
    with _CTX_LOCK:
        _BOARD_CONTEXT.pop(key, None)


def get_board_context(db_path: Path | str | None) -> Tuple[str, str]:
    """Return (board_url, board_name) for the given DB path, falling back to env vars."""
    if db_path:
        key = str(Path(db_path).resolve())
        with _CTX_LOCK:
            if key in _BOARD_CONTEXT:
                return _BOARD_CONTEXT[key]
    return (
        (os.environ.get("AGENT_BOARD_PUBLIC_URL") or "").strip().rstrip("/"),
        (os.environ.get("AGENT_BOARD_NAME") or "").strip(),
    )


def is_valid_webhook_url(url: str) -> bool:
    """Return True only for http:// or https:// URLs with a non-empty host."""
    raw = (url or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    parsed = urlparse(raw)
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def sign_payload(body_bytes: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def emit_event(event: str, data: Dict[str, Any]) -> None:
    url = (os.environ.get("AGENT_BOARD_WEBHOOK_URL") or "").strip()
    if is_valid_webhook_url(url):
        secret = (os.environ.get("AGENT_BOARD_WEBHOOK_SECRET") or "").strip()
        payload = {
            "event": event,
            "timestamp": int(time.time()),
            "data": data,
        }
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"agent-board-webhook/{__version__}",
            "X-Agent-Board-Event": event,
        }
        if secret:
            headers["X-Agent-Board-Signature"] = sign_payload(body, secret)

        def _send() -> None:
            try:
                req = Request(url, data=body, headers=headers, method="POST")
                with urlopen(req, timeout=3):
                    pass
            except Exception:
                pass

        threading.Thread(target=_send, name=f"webhook-{event}", daemon=True).start()

    db_path = getattr(_THREAD_LOCAL, "db_path", None)
    if db_path and Path(db_path).is_file():
        try:
            from board.notifications import dispatch_event

            board_url, board_name = get_board_context(db_path)
            dispatch_event(db_path, event, data, board_url=board_url, board_name=board_name)
        except Exception:
            pass
