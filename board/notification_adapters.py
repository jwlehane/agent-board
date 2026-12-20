"""board/notification_adapters.py — Validation, redaction & outbound payload builders (stdlib only).

Pure helpers for Telegram Bot API, Slack incoming webhooks, Discord webhooks,
ntfy topics, and custom HMAC-SHA256 signed webhooks.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import time
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse, urlunparse

from board import __version__
from board.webhooks import is_valid_webhook_url, sign_payload

VALID_CHANNEL_KINDS = ("telegram", "slack", "discord", "ntfy", "webhook")
DEFAULT_EVENTS = ["task.gate_pending", "task.review", "task.blocked", "task.unblocked", "task.stale"]
ALL_EVENTS = (
    "task.gate_pending",
    "task.review",
    "task.blocked",
    "task.unblocked",
    "task.stale",
    "task.done",
    "task.approved",
    "task.archived",
    "schedule.triggered",
    "notification.test",
    "*",
)
_TOPIC_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_RESERVED_HEADERS = frozenset({"host", "content-length", "transfer-encoding"})
_SENSITIVE_HEADER_TOKENS = ("authorization", "token", "key", "secret", "cookie")
SECRET_FIELDS_BY_KIND: Dict[str, Tuple[str, ...]] = {
    "telegram": ("bot_token",),
    "slack": ("webhook_url",),
    "discord": ("webhook_url",),
    "ntfy": ("auth_token",),
    "webhook": ("secret",),
}


def _has_ctrl(value: str) -> bool:
    return any(ch in value for ch in ("\r", "\n", "\x00"))


def _clean_single_line(value: str, max_len: int = 240) -> str:
    return re.sub(r"[\r\n\x00]+", " ", str(value or "")).strip()[:max_len]


def _latin1_header(value: str, max_len: int = 240) -> str:
    return _clean_single_line(value, max_len).encode("latin-1", "replace").decode("latin-1")


def _mask_secret(value: str) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    return "***" if len(raw) <= 10 else f"{raw[:4]}...{raw[-4:]}"


def _mask_url(url: str) -> str:
    parsed = urlparse(url)
    tail = parsed.path[-4:] if len(parsed.path) >= 4 else ""
    return f"{parsed.scheme}://{parsed.netloc}/.../{tail}" if tail else f"{parsed.scheme}://{parsed.netloc}/..."


def _redact_url_query(url: str) -> str:
    parsed = urlparse(url)
    netloc = parsed.netloc.split("@")[-1] if "@" in parsed.netloc else parsed.netloc
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, "", ""))


def _err(msg: str, status: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status)


def normalize_events(events: Any) -> List[str]:
    if events is None or events == "" or events == []:
        return list(DEFAULT_EVENTS)
    raw = (
        [x.strip() for x in events.split(",")]
        if isinstance(events, str)
        else list(events)
        if isinstance(events, (list, tuple))
        else None
    )
    if raw is None:
        raise _err("events must be a list of event names or comma-separated string.")
    cleaned = [str(x).strip() for x in raw if str(x).strip()]
    if not cleaned:
        return list(DEFAULT_EVENTS)
    out: List[str] = []
    for ev in cleaned:
        if ev not in ALL_EVENTS:
            raise _err(f"Unknown notification event '{ev}'.")
        if ev not in out:
            out.append(ev)
    return out


def normalize_roles(roles: Any) -> List[str]:
    if roles is None or roles == "" or roles == []:
        return ["*"]
    raw = (
        [x.strip() for x in roles.split(",")]
        if isinstance(roles, str)
        else list(roles)
        if isinstance(roles, (list, tuple))
        else None
    )
    if raw is None:
        raise _err("roles must be a list of lane names or comma-separated string.")
    cleaned = [str(x).strip().lower() for x in raw if str(x).strip()]
    return list(dict.fromkeys(cleaned)) or ["*"]


def validate_channel_config(kind: str, config: Any) -> Dict[str, Any]:
    if not isinstance(config, dict):
        raise _err("config must be a JSON object.")
    k = str(kind or "").strip().lower()
    if k == "telegram":
        tok = str(config.get("bot_token") or "").strip()
        if not tok or _has_ctrl(tok) or any(ch.isspace() or ch == "/" for ch in tok):
            raise _err("Telegram requires a valid 'bot_token' (no whitespace, slashes, or control chars).")
        chat_id = str(config.get("chat_id") if config.get("chat_id") is not None else "").strip()
        if not chat_id or _has_ctrl(chat_id):
            raise _err("Telegram requires a non-empty 'chat_id'.")
        api_base = str(config.get("api_base") or "https://api.telegram.org").strip().rstrip("/")
        if not is_valid_webhook_url(api_base):
            raise _err("Telegram 'api_base' must be a valid http(s) URL.")
        out: Dict[str, Any] = {"bot_token": tok, "chat_id": chat_id, "api_base": api_base}
        tid = config.get("message_thread_id")
        if tid not in (None, ""):
            if isinstance(tid, bool):
                raise _err("Telegram 'message_thread_id' must be a positive integer.")
            try:
                tid_int = int(tid)
            except (TypeError, ValueError):
                raise _err("Telegram 'message_thread_id' must be a positive integer.")
            if tid_int <= 0:
                raise _err("Telegram 'message_thread_id' must be a positive integer.")
            out["message_thread_id"] = tid_int
        return out

    if k in ("slack", "discord"):
        url = str(config.get("webhook_url") or "").strip()
        if not is_valid_webhook_url(url) or _has_ctrl(url):
            raise _err(f"{k.title()} requires a valid http(s) 'webhook_url'.")
        out = {"webhook_url": url}
        if k == "discord":
            out["username"] = _clean_single_line(config.get("username") or "Agent Board", 80) or "Agent Board"
        return out

    if k == "ntfy":
        topic = str(config.get("topic") or "").strip()
        if not _TOPIC_RE.match(topic) or _has_ctrl(topic):
            raise _err("ntfy 'topic' must match ^[A-Za-z0-9._-]{1,128}$.")
        server_url = str(config.get("server_url") or "https://ntfy.sh").strip().rstrip("/")
        if not is_valid_webhook_url(server_url) or _has_ctrl(server_url):
            raise _err("ntfy 'server_url' must be a valid http(s) URL.")
        out = {"topic": topic, "server_url": server_url}
        auth = str(config.get("auth_token") or "").strip()
        if auth:
            if _has_ctrl(auth):
                raise _err("ntfy 'auth_token' must not contain control characters.")
            out["auth_token"] = auth
        return out

    if k == "webhook":
        url = str(config.get("url") or "").strip()
        if not is_valid_webhook_url(url) or _has_ctrl(url):
            raise _err("Webhook requires a valid http(s) 'url'.")
        out = {"url": url}
        sec = str(config.get("secret") or "")
        if sec:
            if _has_ctrl(sec):
                raise _err("Webhook 'secret' must not contain control characters.")
            out["secret"] = sec
        raw_headers = config.get("headers")
        if raw_headers not in (None, "", {}):
            if not isinstance(raw_headers, dict):
                raise _err("Webhook 'headers' must be a JSON object.")
            hdrs: Dict[str, str] = {}
            for hk, hv in raw_headers.items():
                sk, sv = str(hk).strip(), str(hv)
                if not sk or _has_ctrl(sk) or _has_ctrl(sv) or ":" in sk or any(ch.isspace() for ch in sk):
                    raise _err(f"Invalid webhook header name or value for '{sk}'.")
                if sk.lower() in _RESERVED_HEADERS:
                    raise _err(f"Header '{sk}' is reserved and cannot be overridden.")
                hdrs[sk] = sv
            if hdrs:
                out["headers"] = hdrs
        return out

    raise _err(f"Unsupported channel kind '{kind}'. Use one of: {', '.join(VALID_CHANNEL_KINDS)}.")


def redact_channel_config(kind: str, config: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    k = str(kind or "").strip().lower()
    if k == "telegram":
        tok = str(config.get("bot_token") or "")
        chat_id = str(config.get("chat_id") or "")
        red: Dict[str, Any] = {
            "chat_id": chat_id,
            "api_base": str(config.get("api_base") or "https://api.telegram.org"),
            "bot_token_masked": _mask_secret(tok),
            "has_bot_token": bool(tok),
        }
        if config.get("message_thread_id"):
            red["message_thread_id"] = int(config["message_thread_id"])
        return red, f"chat {chat_id}"

    if k in ("slack", "discord"):
        url = str(config.get("webhook_url") or "")
        masked = _mask_url(url) if url else ""
        red = {"webhook_url_masked": masked, "has_webhook_url": bool(url)}
        if k == "discord":
            red["username"] = str(config.get("username") or "Agent Board")
        return red, masked or f"{k} webhook"

    if k == "ntfy":
        server_url = str(config.get("server_url") or "https://ntfy.sh").rstrip("/")
        topic = str(config.get("topic") or "")
        auth = str(config.get("auth_token") or "")
        red = {
            "server_url": server_url,
            "topic": topic,
            "auth_token_masked": _mask_secret(auth),
            "has_auth_token": bool(auth),
        }
        return red, f"{server_url}/{topic}"

    url = str(config.get("url") or "")
    sec = str(config.get("secret") or "")
    safe_url = _redact_url_query(url) if url else ""
    red = {"url": safe_url, "secret_masked": _mask_secret(sec), "has_secret": bool(sec)}
    hdrs = config.get("headers") if isinstance(config.get("headers"), dict) else {}
    if hdrs:
        red["headers"] = {
            hk: (_mask_secret(hv) if any(t in hk.lower() for t in _SENSITIVE_HEADER_TOKENS) else hv)
            for hk, hv in hdrs.items()
        }
    return red, safe_url or "webhook"


def format_event_message(event: str, data: Dict[str, Any], board_url: str = "", board_name: str = "") -> Dict[str, Any]:
    task_id = str(data.get("task_id") or "")
    task_title = _clean_single_line(data.get("title") or task_id or "Untitled task", 160)
    role = _clean_single_line(data.get("role") or "", 64)
    priority = data.get("priority")
    prefix = f"[{board_name}] " if board_name else ""
    click_url = f"{board_url.rstrip('/')}/#task={task_id}" if board_url and task_id else (board_url.rstrip("/") if board_url else "")

    specs = {
        "task.gate_pending": ("Gate approval needed", f"Approve '{task_title}' before agents can claim it.", "high", 0xF59E0B, "4", "warning,lock"),
        "task.review": ("Ready for review", f"Handoff submitted for '{task_title}'. Review and sign off.", "normal", 0x3B82F6, "3", "eyes,memo"),
        "task.blocked": ("Task blocked", f"'{task_title}' is blocked and needs attention.", "high", 0xEF4444, "4", "octagonal_sign"),
        "task.unblocked": ("Task unblocked", f"'{task_title}' is now ready to pick up.", "normal", 0x10B981, "3", "white_check_mark,arrow_forward"),
        "task.stale": ("Stale task alert", f"'{task_title}' has been idle and needs triage.", "warn", 0xF97316, "3", "hourglass_flowing_sand"),
        "task.done": ("Task completed", f"'{task_title}' was marked done.", "low", 0x10B981, "2", "tada"),
        "task.approved": ("Task approved", f"'{task_title}' was approved.", "low", 0x10B981, "3", "white_check_mark"),
        "task.archived": ("Task archived", f"'{task_title}' was archived.", "low", 0x64748B, "2", "file_folder"),
        "schedule.triggered": ("Routine triggered", f"Recurring routine spawned '{task_title}'.", "low", 0x6366F1, "2", "repeat"),
        "notification.test": ("Test notification", "Push notification channel is configured and working.", "low", 0x0EA5E9, "3", "bell"),
    }
    label, summary, severity, color_int, ntfy_prio, ntfy_tags = specs.get(
        event, (f"Board event: {event}", f"Event '{event}' fired on '{task_title}'.", "normal", 0x64748B, "3", "bell")
    )
    lines: List[str] = []
    if task_id:
        lines.append(f"Task: {task_id} - {task_title}")
    if role:
        lines.append(f"Lane: {role}")
    if priority not in (None, ""):
        lines.append(f"Priority: P{priority}")
    for key, lbl, limit in (
        ("status", "Status", 64),
        ("kind", "Kind", 64),
        ("reason", "Reason", 240),
        ("note", "Note", 200),
        ("unblocked_by", "Unblocked by", 64),
        ("author", "By", 80),
        ("approver", "Approver", 80),
    ):
        if data.get(key):
            lines.append(f"{lbl}: {_clean_single_line(data[key], limit)}")
    if data.get("days_idle") not in (None, ""):
        lines.append(f"Idle: {data['days_idle']}d ({data.get('stale_level') or 'stale'})")
    return {
        "title": f"{prefix}{label}",
        "summary": summary,
        "details_lines": lines,
        "severity": severity,
        "color_int": color_int,
        "ntfy_priority": ntfy_prio,
        "ntfy_tags": ntfy_tags,
        "click_url": click_url,
    }


def build_adapter_request(
    kind: str,
    config: Dict[str, Any],
    event: str,
    data: Dict[str, Any],
    *,
    board_url: str = "",
    board_name: str = "",
    delivery_id: str = "",
) -> Tuple[str, bytes, Dict[str, str]]:
    k = str(kind or "").strip().lower()
    msg = format_event_message(event, data, board_url=board_url, board_name=board_name)
    ua = f"agent-board-webhook/{__version__}"

    if k == "telegram":
        base = str(config.get("api_base") or "https://api.telegram.org").rstrip("/")
        url = f"{base}/bot{config['bot_token']}/sendMessage"
        parts = [f"<b>{html.escape(msg['title'])}</b>", html.escape(msg["summary"])]
        if msg["details_lines"]:
            parts.append("\n".join(html.escape(line) for line in msg["details_lines"]))
        if msg["click_url"]:
            parts.append(f'<a href="{html.escape(msg["click_url"], quote=True)}">Open in Agent Board</a>')
        payload: Dict[str, Any] = {
            "chat_id": config["chat_id"],
            "text": "\n\n".join(parts),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if config.get("message_thread_id"):
            payload["message_thread_id"] = int(config["message_thread_id"])
        return url, json.dumps(payload, separators=(",", ":")).encode("utf-8"), {"Content-Type": "application/json", "User-Agent": ua}

    if k == "slack":
        body_text = "\n".join([f"*{msg['title']}*", msg["summary"], *msg["details_lines"]])
        if msg["click_url"]:
            body_text += f"\n<{msg['click_url']}|Open in Agent Board>"
        ctx_items = [f"Event: `{event}`"]
        if msg["click_url"]:
            ctx_items.append(f"<{msg['click_url']}|Open card>")
        blocks: List[Dict[str, Any]] = [
            {"type": "header", "text": {"type": "plain_text", "text": msg["title"][:150]}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join([msg["summary"], *msg["details_lines"]])[:2900]}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "  •  ".join(ctx_items)}]},
        ]
        payload = {"text": body_text, "blocks": blocks}
        return str(config["webhook_url"]), json.dumps(payload, separators=(",", ":")).encode("utf-8"), {"Content-Type": "application/json", "User-Agent": ua}

    if k == "discord":
        embed: Dict[str, Any] = {
            "title": msg["title"][:256],
            "description": msg["summary"][:2048],
            "color": msg["color_int"],
            "fields": [
                {"name": line.split(":", 1)[0][:64], "value": line.split(":", 1)[1].strip()[:1024] or "-", "inline": True}
                for line in msg["details_lines"][:10]
                if ":" in line
            ],
            "footer": {"text": f"agent-board · {event}"},
        }
        if msg["click_url"]:
            embed["url"] = msg["click_url"]
        payload = {"username": str(config.get("username") or "Agent Board"), "content": msg["summary"][:1900], "embeds": [embed]}
        return str(config["webhook_url"]), json.dumps(payload, separators=(",", ":")).encode("utf-8"), {"Content-Type": "application/json", "User-Agent": ua}

    if k == "ntfy":
        server_url = str(config.get("server_url") or "https://ntfy.sh").rstrip("/")
        url = f"{server_url}/{config['topic']}"
        text_body = "\n".join([msg["summary"], *msg["details_lines"]]).encode("utf-8")
        headers = {
            "Content-Type": "text/plain; charset=utf-8",
            "User-Agent": ua,
            "Title": _latin1_header(msg["title"], 200),
            "Priority": msg["ntfy_priority"],
            "Tags": msg["ntfy_tags"],
        }
        if msg["click_url"]:
            headers["Click"] = _latin1_header(msg["click_url"], 512)
        if config.get("auth_token"):
            headers["Authorization"] = f"Bearer {config['auth_token']}"
        return url, text_body, headers

    deliv_id = delivery_id or f"dlv_{secrets.token_hex(6)}"
    payload = {
        "event": event,
        "timestamp": int(time.time()),
        "delivery_id": deliv_id,
        "board_name": board_name,
        "board_url": board_url,
        "data": data,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": ua,
        "X-Agent-Board-Event": event,
        "X-Agent-Board-Delivery": deliv_id,
    }
    if config.get("secret"):
        headers["X-Agent-Board-Signature"] = sign_payload(raw, str(config["secret"]))
    for hk, hv in (config.get("headers") or {}).items():
        headers[str(hk)] = str(hv)
    return str(config["url"]), raw, headers
