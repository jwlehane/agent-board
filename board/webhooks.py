"""Non-blocking outbound event webhook emitter (stdlib only).

Set ``AGENT_BOARD_WEBHOOK_URL`` to receive JSON POST notifications on key
lifecycle events (``task.review``, ``task.blocked``, ``task.done``,
``task.approved``). Optionally set ``AGENT_BOARD_WEBHOOK_SECRET`` to sign
payloads with ``X-Agent-Board-Signature: sha256=<hex>``.

Always fails open on a background daemon thread so a slow or unreachable
webhook receiver never blocks board operations.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from typing import Any, Dict
from urllib.request import Request, urlopen


def sign_payload(body_bytes: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def emit_event(event: str, data: Dict[str, Any]) -> None:
    url = (os.environ.get("AGENT_BOARD_WEBHOOK_URL") or "").strip()
    if not url:
        return
    secret = (os.environ.get("AGENT_BOARD_WEBHOOK_SECRET") or "").strip()
    payload = {
        "event": event,
        "timestamp": int(time.time()),
        "data": data,
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "agent-board-webhook/0.1",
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
