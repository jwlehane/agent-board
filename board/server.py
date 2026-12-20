#!/usr/bin/env python3
"""board/server.py — Zero-dependency HTTP API, Web UI & Streamable HTTP MCP server.

Serves:
  - `/`                 Lightweight Kanban Board + Worker Monitor + DNS Setup UI
  - `/health`           Unauthenticated liveness probe
  - `/api/tasks*`       Scoped REST endpoints for cards, claims, heartbeats, handoffs
  - `/api/workers*`     Worker fleet heartbeat, status, pause/resume & role overrides
  - `/api/tokens*`      Admin token minting & revocation
  - `/mcp`              Streamable HTTP MCP endpoint (static bearer or OAuth 2.1)
  - `/.well-known/*`    OAuth 2.1 discovery metadata for remote MCP clients
  - `/oauth/*`          OAuth 2.1 Dynamic Client Registration, consent, and token exchange

Approval is a human act. ``POST /api/tasks/<id>/approve`` needs a token carrying
the ``human`` capability (or, with ``--local-human``, a direct loopback request).
Admin alone is not enough, MCP and OAuth identities are never human, and only a
human may mint or edit a human token.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T18:50:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

from board import __version__
from board.discovery import (
    DEFAULT_DISCOVERY_PORT,
    DiscoveryBeacon,
    EnrollmentManager,
    is_private_client,
)
from board.mcp import (
    handle_mcp_jsonrpc,
    handle_oauth_authorize_post,
    handle_oauth_token_post,
    oauth_authorization_server,
    oauth_protected_resource,
    register_oauth_client,
    render_consent_html,
    resolve_mcp_identity,
)
from board.demo import seed_business_demo
from board.importer import parse_sprint_plan
from board.notification_routes import handle_notification_route
from board.notifications import NotificationManager
from board.schedules import ScheduleManager
from board.webhooks import register_board_context, unregister_board_context
from board.store import BoardError, BoardStore, default_archive_days, default_db_path
from board.tokens import (
    authorized_for_role,
    authorized_to_read,
    create_invite,
    default_tokens_path,
    is_advisor,
    is_human,
    issue_token,
    list_invites,
    list_tokens,
    reads_all_lanes,
    redeem_invite,
    revoke_invite,
    revoke_token,
    update_token,
)
from board.updater import check_for_update

WEB_DIR = Path(__file__).resolve().parent / "web"


def _parse_int(val: Any, name: str, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    """Strictly parse an integer parameter, raising HTTP 400 BoardError on invalid input."""
    if isinstance(val, (bool, float)) or val is None or val == "":
        raise BoardError(f"Invalid integer for '{name}'.", 400)
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        raise BoardError(f"Invalid integer for '{name}'.", 400)
    if minimum is not None and parsed < minimum:
        raise BoardError(f"'{name}' must be >= {minimum}.", 400)
    if maximum is not None and parsed > maximum:
        raise BoardError(f"'{name}' must be <= {maximum}.", 400)
    return parsed


def _parse_bool(val: Any, name: str) -> bool:
    """Strictly parse a boolean parameter, raising HTTP 400 BoardError on invalid input."""
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    raise BoardError(f"Invalid boolean for '{name}'.", 400)


class AgentBoardServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: BoardStore,
        tokens_path: Path,
        public_url: str = "",
        local_admin: bool = False,
        local_human: bool = False,
        board_name: str = "",
        board_id: str = "",
        enrollment_enabled: bool = True,
        auto_approve_enrollment: bool = False,
        allow_remote_enroll: bool = False,
        discovery_port: int = 0,
        scheduler_interval_sec: float = 60.0,
    ):
        super().__init__(server_address, BoardHTTPHandler)
        self.store = store
        self.tokens_path = tokens_path
        self.public_url = public_url.rstrip("/")
        self.local_admin = local_admin
        # Treat direct loopback requests as a human approver. Off by default: any
        # process on this machine (including a local agent) could then approve.
        self.local_human = local_human
        self.started_at = int(time.time())
        host_short = (socket.gethostname() or "agent-board").split(".")[0]
        self.board_name = (board_name or os.environ.get("AGENT_BOARD_NAME") or host_short).strip()
        if board_id:
            self.board_id = board_id.strip()
        else:
            seed = f"{self.board_name}:{getattr(store, 'db_path', '')}:{self.server_address[1]}"
            self.board_id = "brd_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        self.enrollment_enabled = bool(enrollment_enabled)
        self.allow_remote_enroll = bool(allow_remote_enroll)
        self.enrollment = EnrollmentManager(auto_approve=auto_approve_enrollment)
        self.schedules = ScheduleManager(store)
        self.notifications = NotificationManager(store)
        register_board_context(store.db_path, board_url=self.public_url, board_name=self.board_name)
        self._scheduler_stop = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        if scheduler_interval_sec and float(scheduler_interval_sec) > 0:
            interval = float(scheduler_interval_sec)

            def _sched_loop() -> None:
                while not self._scheduler_stop.wait(interval):
                    try:
                        self.schedules.tick_due_schedules()
                    except Exception:
                        pass
                    try:
                        self.notifications.tick_stale_alerts(board_url=self.public_url, board_name=self.board_name)
                    except Exception:
                        pass

            self._scheduler_thread = threading.Thread(target=_sched_loop, name="agent-board-scheduler", daemon=True)
            self._scheduler_thread.start()
        self.beacon: Optional[DiscoveryBeacon] = None
        if discovery_port and int(discovery_port) > 0:
            beacon = DiscoveryBeacon(
                discovery_port=int(discovery_port),
                http_port=int(self.server_address[1]),
                board_id=self.board_id,
                board_name=self.board_name,
                public_url=self.public_url,
                enrollment_enabled=self.enrollment_enabled,
            )
            if beacon.start():
                self.beacon = beacon

    def server_close(self) -> None:
        self._scheduler_stop.set()
        unregister_board_context(self.store.db_path)
        if self.beacon is not None:
            self.beacon.stop()
            self.beacon = None
        super().server_close()


class BoardHTTPHandler(BaseHTTPRequestHandler):
    server: AgentBoardServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _base_url(self) -> str:
        if self.server.public_url:
            return self.server.public_url
        proto = self.headers.get("X-Forwarded-Proto") or "http"
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "127.0.0.1:8731"
        return f"{proto}://{host}"

    def _is_loopback(self) -> bool:
        ip = self.client_address[0] if self.client_address else ""
        return ip in ("127.0.0.1", "::1")

    def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"), extra_headers)

    def _read_body(self, max_bytes: int = 1_048_576) -> bytes:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return b""
        length = min(max_bytes, _parse_int(raw_len, "Content-Length", minimum=0))
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            raise BoardError("Invalid JSON request body.", 400)

    def _read_form(self) -> Dict[str, str]:
        raw = self._read_body().decode("utf-8", errors="replace")
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" in ctype:
            try:
                d = json.loads(raw)
                return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
            except ValueError:
                return {}
        parsed = parse_qs(raw, keep_blank_values=True)
        return {k: v[0] if v else "" for k, v in parsed.items()}

    def _require_auth(self, allow_local_ui: bool = False) -> Optional[Dict[str, Any]]:
        ident = resolve_mcp_identity(self.headers.get("Authorization"), self.server.tokens_path, store=self.server.store)
        if ident:
            return ident
        # A credential that was presented and failed never falls back to the
        # loopback identity: a stale or wrong token gets a clear 401.
        presented = bool((self.headers.get("Authorization") or "").strip())
        if allow_local_ui and not presented and self.server.local_admin and self._is_loopback():
            # Only trust loopback local_admin when not forwarded through a reverse proxy
            if not self.headers.get("X-Forwarded-For") and not self.headers.get("CF-Connecting-IP"):
                return {
                    "prefix": "local-admin",
                    "roles": ["*"],
                    "role": "admin",
                    "harness": "web-ui",
                    "admin": True,
                    "human": bool(self.server.local_human),
                    "label": "local-admin",
                }
        self._send_json(
            HTTPStatus.UNAUTHORIZED,
            {"error": "Unauthorized. Provide Authorization: Bearer abt_..."},
            {"WWW-Authenticate": f'Bearer resource_metadata="{self._base_url()}/.well-known/oauth-protected-resource"'},
        )
        return None

    def _require_admin(self, ident: Dict[str, Any]) -> bool:
        if not ident.get("admin") or is_advisor(ident):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Admin token required."})
            return False
        return True

    def _refuse_advisor_write(self, ident: Dict[str, Any], path: str) -> bool:
        """Advisor tokens read and comment; every other write is refused here, by name."""
        if not is_advisor(ident):
            return False
        parts = path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "comment":
            return False
        self._send_json(
            HTTPStatus.FORBIDDEN,
            {"error": "Advisor tokens are read-only. They can read every lane and comment on cards, nothing else.",
             "advisor": True},
        )
        return True

    def _require_human(self, ident: Dict[str, Any], action: str) -> bool:
        if not is_human(ident):
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "error": (
                        f"{action} requires a human approver token. Admin tokens, MCP and OAuth connections "
                        "cannot approve. Ask an approver for an invite link, or run on the server: "
                        "agent-board token invite"
                    ),
                    "needs_human": True,
                },
            )
            return False
        return True

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}

        try:
            if path == "/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "service": "agent-board",
                        "version": __version__,
                        "board_id": self.server.board_id,
                        "board_name": self.server.board_name,
                        "enrollment_enabled": self.server.enrollment_enabled,
                        "auto_approve": self.server.enrollment.auto_approve,
                        "uptime_sec": int(time.time()) - self.server.started_at,
                        "local_admin": (
                            self.server.local_admin
                            and self._is_loopback()
                            and not self.headers.get("X-Forwarded-For")
                            and not self.headers.get("CF-Connecting-IP")
                        ),
                    },
                )
                return

            if path in ("/", "/index.html"):
                html_path = WEB_DIR / "index.html"
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html_path.read_bytes())
                return

            if path == "/app.css":
                css_path = WEB_DIR / "app.css"
                if not css_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "app.css not found"})
                    return
                self._send_bytes(HTTPStatus.OK, "text/css; charset=utf-8", css_path.read_bytes())
                return

            if path == "/notifications.js":
                js_path = WEB_DIR / "notifications.js"
                if not js_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "notifications.js not found"})
                    return
                self._send_bytes(HTTPStatus.OK, "application/javascript; charset=utf-8", js_path.read_bytes())
                return

            if path == "/.well-known/oauth-protected-resource":
                self._send_json(HTTPStatus.OK, oauth_protected_resource(self._base_url()))
                return

            if path == "/.well-known/oauth-authorization-server":
                self._send_json(HTTPStatus.OK, oauth_authorization_server(self._base_url()))
                return

            if path == "/oauth/authorize":
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", render_consent_html(qs).encode("utf-8"))
                return

            if path == "/api/me":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "identity": ident,
                        "board_id": self.server.board_id,
                        "board_name": self.server.board_name,
                        "enrollment_enabled": self.server.enrollment_enabled,
                        "pending_workers_count": self.server.enrollment.pending_count() if ident.get("admin") else 0,
                        "public_url": self._base_url(),
                        "version": __version__,
                        "archive_days": self.server.store.archive_days,
                        "update": check_for_update(__version__),
                    },
                )
                return

            if path == "/api/standup":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                hours = _parse_int(qs["hours"], "hours", minimum=1) if "hours" in qs else 24
                allowed = None if reads_all_lanes(ident) else list(ident.get("roles") or [])
                self._send_json(HTTPStatus.OK, self.server.store.standup_summary(hours=hours, allowed_roles=allowed))
                return

            if path == "/api/today":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                allowed = None if reads_all_lanes(ident) else list(ident.get("roles") or [])
                visible = _parse_int(qs["visible"], "visible", minimum=1, maximum=50) if "visible" in qs else 5
                toks = list_tokens(self.server.tokens_path)
                self._send_json(HTTPStatus.OK, self.server.store.today(allowed_roles=allowed, visible=visible, active_tokens=toks))
                return

            if path == "/api/tasks":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                req_role = qs.get("role")
                if req_role:
                    resolved_req_role = self.server.store.resolve_lane(req_role)
                    if not (authorized_to_read(ident, req_role) or authorized_to_read(ident, resolved_req_role)):
                        raise BoardError(f"Token not authorized for role '{req_role}'.", 403)
                allowed = None if reads_all_lanes(ident) else list(ident.get("roles") or [])
                limit = _parse_int(qs["limit"], "limit", minimum=1) if "limit" in qs else 200
                include_archived = _parse_bool(qs["include_archived"], "include_archived") if "include_archived" in qs else False
                tasks = self.server.store.list_tasks(
                    status=qs.get("status"),
                    role=req_role,
                    allowed_roles=allowed,
                    limit=limit,
                    include_archived=include_archived,
                )
                self._send_json(HTTPStatus.OK, {"tasks": tasks})
                return

            if path.startswith("/api/tasks/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    ident = self._require_auth(allow_local_ui=True)
                    if not ident:
                        return
                    task_id = unquote(parts[2])
                    detail = self.server.store.get_task_detail(task_id)
                    if not authorized_to_read(ident, detail["task"]["role"]):
                        raise BoardError("Token not authorized for this task's role.", 403)
                    self._send_json(HTTPStatus.OK, detail)
                    return

            if path == "/api/workers":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                self._send_json(HTTPStatus.OK, {"workers": self.server.store.list_workers()})
                return

            if path == "/api/workers/pending":
                ident = self._require_auth(allow_local_ui=True)
                if not ident or not self._require_admin(ident):
                    return
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "pending": self.server.enrollment.list_pending(),
                        "join_codes": self.server.enrollment.list_join_codes(),
                        "enrollment_enabled": self.server.enrollment_enabled,
                        "auto_approve": self.server.enrollment.auto_approve,
                    },
                )
                return

            if path == "/api/workers/join-codes":
                ident = self._require_auth(allow_local_ui=True)
                if not ident or not self._require_admin(ident):
                    return
                self._send_json(HTTPStatus.OK, {"join_codes": self.server.enrollment.list_join_codes()})
                return

            if path == "/api/lanes":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                toks = list_tokens(self.server.tokens_path)
                self._send_json(HTTPStatus.OK, {"lanes": self.server.store.list_lanes(active_tokens=toks)})
                return

            if path == "/api/harnesses":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                toks = list_tokens(self.server.tokens_path)
                self._send_json(HTTPStatus.OK, {"harnesses": self.server.store.list_harnesses(active_tokens=toks)})
                return

            if path == "/api/tokens":
                ident = self._require_auth(allow_local_ui=True)
                if not ident or not self._require_admin(ident):
                    return
                self._send_json(HTTPStatus.OK, {"tokens": list_tokens(self.server.tokens_path)})
                return

            if path == "/api/invites":
                ident = self._require_auth(allow_local_ui=True)
                if not ident or not self._require_admin(ident):
                    return
                self._send_json(HTTPStatus.OK, {"invites": list_invites(self.server.tokens_path)})
                return

            if path == "/api/schedules":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                self._send_json(HTTPStatus.OK, {"schedules": self.server.schedules.list_schedules()})
                return

            if path.startswith("/api/notifications"):
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                if handle_notification_route(self, "GET", path, qs, ident):
                    return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            # OAuth 2.1 endpoints
            if path == "/oauth/register":
                self._send_json(HTTPStatus.CREATED, register_oauth_client(self._read_json(), store=self.server.store))
                return

            if path == "/oauth/authorize":
                form = self._read_form()
                status, payload, ctype = handle_oauth_authorize_post(form, self.server.tokens_path, store=self.server.store)
                if status == 302:
                    self._send_bytes(302, "text/plain; charset=utf-8", b"Redirecting...", {"Location": payload})
                else:
                    self._send_bytes(status, ctype or "text/html; charset=utf-8", payload.encode("utf-8"))
                return

            if path == "/oauth/token":
                status, data = handle_oauth_token_post(
                    self._read_form(),
                    tokens_path=self.server.tokens_path,
                    store=self.server.store,
                )
                self._send_json(status, data)
                return

            # Streamable HTTP MCP endpoint
            if path == "/mcp":
                ident = self._require_auth(allow_local_ui=False)
                if not ident:
                    return
                req = self._read_json()
                resp = handle_mcp_jsonrpc(req, ident, self.server.store)
                if resp is None:
                    self._send_bytes(HTTPStatus.ACCEPTED, "application/json; charset=utf-8", b"")
                else:
                    self._send_json(HTTPStatus.OK, resp)
                return

            # An approver link: the one-time code in the body is the credential, so this
            # runs before sign-in. It only ever mints the token the invite describes.
            if path == "/api/invites/redeem":
                body = self._read_json()
                try:
                    res = redeem_invite(str(body.get("code") or ""), label=str(body.get("label") or ""),
                                        path=self.server.tokens_path)
                except ValueError as exc:
                    raise BoardError(str(exc), 400) from exc
                self._send_json(HTTPStatus.CREATED, res)
                return

            # Worker self-enrollment: private-network knock OR HTTPS redemption with a one-time join_code.
            # Never mints admin or human approver tokens.
            if path == "/api/workers/enroll":
                if not self.server.enrollment_enabled:
                    raise BoardError("Worker self-enrollment is disabled on this board.", 403)
                body = self._read_json()
                client_ip = self.client_address[0] if self.client_address else ""
                join_code = str(body.get("join_code") or "").strip()
                mem_val = (
                    _parse_int(body["mem_avail_mb"], "mem_avail_mb", minimum=0)
                    if body.get("mem_avail_mb") not in (None, "")
                    else None
                )
                meta_obj = body.get("meta") if isinstance(body.get("meta"), dict) else {}
                if join_code:
                    res = self.server.enrollment.redeem_join_code(
                        join_code,
                        worker_id=str(body.get("worker_id") or ""),
                        hostname=str(body.get("hostname") or "unknown"),
                        harness=str(body.get("harness") or "custom"),
                        agent_type=str(body.get("agent_type") or "cli"),
                        mem_avail_mb=mem_val,
                        meta=meta_obj,
                        client_ip=client_ip,
                        repo_dir=str(body.get("repo_dir") or ""),
                        tokens_path=self.server.tokens_path,
                        store=self.server.store,
                        board_url=self._base_url(),
                    )
                    status_code = HTTPStatus.OK if res.get("status") == "approved" else HTTPStatus.CREATED
                    self._send_json(status_code, res)
                    return

                if not is_private_client(client_ip, self.headers, allow_remote=self.server.allow_remote_enroll):
                    raise BoardError(
                        "Direct worker enrollment is restricted to private/LAN/Tailscale peers. "
                        "Provide a one-time join_code to enroll over HTTPS.",
                        403,
                    )
                raw_roles = body.get("roles") if "roles" in body else body.get("requested_roles")
                if isinstance(raw_roles, str):
                    req_roles = [r.strip() for r in raw_roles.split(",") if r.strip()]
                elif isinstance(raw_roles, list):
                    req_roles = [str(r).strip() for r in raw_roles if str(r).strip()]
                else:
                    req_roles = ["general"]
                raw_fb = body.get("fallbacks") if "fallbacks" in body else body.get("requested_fallbacks")
                if isinstance(raw_fb, str):
                    req_fb = [r.strip() for r in raw_fb.split(",") if r.strip()]
                elif isinstance(raw_fb, list):
                    req_fb = [str(r).strip() for r in raw_fb if str(r).strip()]
                else:
                    req_fb = []
                res = self.server.enrollment.create_request(
                    worker_id=str(body.get("worker_id") or ""),
                    hostname=str(body.get("hostname") or "unknown"),
                    harness=str(body.get("harness") or "custom"),
                    requested_roles=req_roles,
                    requested_fallbacks=req_fb,
                    agent_type=str(body.get("agent_type") or "cli"),
                    mem_avail_mb=mem_val,
                    meta=meta_obj,
                    client_ip=client_ip,
                    repo_dir=str(body.get("repo_dir") or ""),
                    tokens_path=self.server.tokens_path,
                    store=self.server.store,
                    board_url=self._base_url(),
                )
                status_code = HTTPStatus.OK if res.get("status") == "approved" else HTTPStatus.CREATED
                self._send_json(status_code, res)
                return

            if path.startswith("/api/workers/enroll/") and path.endswith("/poll"):
                parts = path.strip("/").split("/")
                if len(parts) == 5:
                    if not self.server.enrollment_enabled:
                        raise BoardError("Worker self-enrollment is disabled on this board.", 403)
                    req_id = unquote(parts[3])
                    body = self._read_json()
                    res = self.server.enrollment.poll_request(req_id, str(body.get("claim_secret") or ""))
                    self._send_json(HTTPStatus.OK, res)
                    return

            # REST API endpoints
            ident = self._require_auth(allow_local_ui=True)
            if not ident:
                return
            if self._refuse_advisor_write(ident, path):
                return
            if path.startswith("/api/notifications") and handle_notification_route(self, "POST", path, {}, ident):
                return
            body = self._read_json()
            author = ident.get("label") or ident.get("harness") or "agent"
            harness = str(body.get("harness") or ident.get("harness") or "generic")
            is_admin = bool(ident.get("admin"))

            if path == "/api/tasks":
                role = str(body.get("role") or ident.get("role") or "general")
                resolved_role = self.server.store.resolve_lane(role)
                if not (authorized_for_role(ident, role) or authorized_for_role(ident, resolved_role)):
                    raise BoardError(f"Token not authorized to create tasks in role '{role}'.", 403)
                priority = _parse_int(body["priority"], "priority") if "priority" in body else 1
                task = self.server.store.create_task(
                    title=str(body.get("title") or ""),
                    body=str(body.get("body") or ""),
                    role=role,
                    tier=str(body.get("tier") or "notify"),
                    priority=priority,
                    repo=str(body.get("repo") or ""),
                    acceptance=str(body.get("acceptance") or ""),
                    created_by=str(body.get("created_by") or author),
                    assigned_harness=str(body.get("assigned_harness") or ""),
                    assigned_worker=str(body.get("assigned_worker") or ""),
                    reviewer_type=str(body.get("reviewer_type") or ""),
                    depends_on=body.get("depends_on"),
                )
                self._send_json(HTTPStatus.CREATED, {"task": task, "warnings": task.get("warnings", [])})
                return

            if path == "/api/tasks/next":
                req_roles = body.get("roles")
                if isinstance(req_roles, list) and req_roles:
                    roles = [str(r) for r in req_roles]
                elif body.get("role"):
                    roles = [str(body["role"])]
                else:
                    roles = ["*"] if is_admin else list(ident.get("roles") or ["general"])
                for r in roles:
                    if r != "*":
                        resolved_r = self.server.store.resolve_lane(r)
                        if not (authorized_for_role(ident, r) or authorized_for_role(ident, resolved_r)):
                            raise BoardError(f"Token not authorized to claim role '{r}'.", 403)
                lease_sec = _parse_int(body["lease_sec"], "lease_sec", minimum=1) if "lease_sec" in body else 900
                include_reviews = _parse_bool(body["reviews"], "reviews") if "reviews" in body else False
                card = self.server.store.claim_next(
                    roles=roles,
                    harness=harness,
                    worker_id=str(body.get("worker_id") or author),
                    lease_sec=lease_sec,
                    include_reviews=include_reviews,
                    principal=str(ident.get("prefix") or ""),
                )
                self._send_json(HTTPStatus.OK, {"task": card})
                return

            if path.startswith("/api/tasks/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    task_id, verb = unquote(parts[2]), parts[3]
                    detail = self.server.store.get_task_detail(task_id)
                    # Commenting needs read access only (an advisor may comment); every other
                    # verb needs the right to act in the card's lane.
                    allowed_here = (
                        authorized_to_read(ident, detail["task"]["role"])
                        if verb == "comment"
                        else authorized_for_role(ident, detail["task"]["role"])
                    )
                    if not allowed_here:
                        raise BoardError("Token not authorized for this task's role.", 403)
                    run_id = _parse_int(body["run_id"], "run_id", minimum=1) if body.get("run_id") not in (None, "") else None

                    if verb == "heartbeat":
                        lease_sec = _parse_int(body["lease_sec"], "lease_sec", minimum=1) if "lease_sec" in body else 900
                        res = self.server.store.heartbeat_task(task_id, run_id=run_id, lease_sec=lease_sec)
                    elif verb == "comment":
                        res = self.server.store.add_comment(task_id, author=author, body=str(body.get("body") or ""))
                    elif verb == "dead-end":
                        res = self.server.store.record_dead_end(
                            task_id,
                            author=author,
                            harness=harness,
                            approach=str(body.get("approach") or ""),
                            why_failed=str(body.get("why_failed") or ""),
                            evidence=str(body.get("evidence") or ""),
                        )
                    elif verb == "handoff":
                        res = self.server.store.handoff_task(
                            task_id=task_id,
                            author=author,
                            harness=harness,
                            observation=str(body.get("observation") or ""),
                            conclusion=str(body.get("conclusion") or ""),
                            logic_chain=str(body.get("logic_chain") or ""),
                            caveats=str(body.get("caveats") or ""),
                            verification_method=str(body.get("verification_method") or ""),
                            artifacts=str(body.get("artifacts") or ""),
                            run_id=run_id,
                            principal=str(ident.get("prefix") or ""),
                        )
                    elif verb == "review":
                        res = self.server.store.review_task(
                            task_id,
                            reviewer=author,
                            verdict=str(body.get("verdict") or ""),
                            notes=str(body.get("notes") or ""),
                            worker_id=str(body.get("worker_id") or author),
                            harness=harness,
                            principal=str(ident.get("prefix") or ""),
                            run_id=run_id,
                        )
                    elif verb == "complete":
                        res = self.server.store.complete_task(
                            task_id=task_id,
                            author=author,
                            evidence=str(body.get("evidence") or ""),
                            run_id=run_id,
                        )
                    elif verb == "assign":
                        res = self.server.store.assign_task(
                            task_id,
                            author=author,
                            assigned_harness=str(body.get("assigned_harness") or ""),
                            assigned_worker=str(body.get("assigned_worker") or ""),
                        )
                    elif verb == "block":
                        res = self.server.store.block_task(
                            task_id=task_id,
                            author=author,
                            kind=str(body.get("kind") or "needs_input"),
                            reason=str(body.get("reason") or ""),
                            run_id=run_id,
                        )
                    elif verb == "unblock":
                        res = self.server.store.unblock_or_requeue(task_id, author=author, note=str(body.get("note") or ""))
                    elif verb == "approve":
                        if not self._require_human(ident, "Approving a card"):
                            return
                        complete_if_review = _parse_bool(body["complete_if_review"], "complete_if_review") if "complete_if_review" in body else True
                        res = self.server.store.approve_task(
                            task_id,
                            approver=author,
                            complete_if_review=complete_if_review,
                            note=str(body.get("note") or ""),
                        )
                    elif verb == "archive":
                        res = self.server.store.archive_task(
                            task_id,
                            author=author,
                            reason=str(body.get("reason") or ""),
                            is_admin=is_admin,
                        )
                    elif verb == "unarchive":
                        res = self.server.store.unarchive_task(
                            task_id,
                            author=author,
                            target_status=str(body.get("status") or "done"),
                            note=str(body.get("note") or ""),
                        )
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown task verb: {verb}"})
                        return
                    self._send_json(HTTPStatus.OK, res)
                    return

            if path == "/api/workers/heartbeat":
                meta_payload: Optional[Dict[str, Any]] = None
                if isinstance(body.get("meta"), dict):
                    meta_payload = body["meta"]
                elif isinstance(body.get("meta_json"), str) and body["meta_json"].strip():
                    try:
                        parsed_meta = json.loads(body["meta_json"])
                        if isinstance(parsed_meta, dict):
                            meta_payload = parsed_meta
                        else:
                            raise BoardError("meta_json must decode to a JSON object.", 400)
                    except ValueError:
                        raise BoardError("Invalid JSON in 'meta_json'.", 400)
                elif isinstance(body.get("meta_json"), dict):
                    meta_payload = body["meta_json"]
                worker = self.server.store.worker_heartbeat(
                    worker_id=str(body.get("worker_id") or author),
                    hostname=str(body.get("hostname") or "unknown"),
                    harness=harness,
                    roles=body.get("roles") if isinstance(body.get("roles"), list) else list(ident.get("roles") or ["general"]),
                    fallbacks=body.get("fallbacks") if isinstance(body.get("fallbacks"), list) else [],
                    status=str(body.get("status") or "idle"),
                    current_task_id=body.get("current_task_id"),
                    last_action=str(body.get("last_action") or ""),
                    mem_avail_mb=_parse_int(body["mem_avail_mb"], "mem_avail_mb", minimum=0) if body.get("mem_avail_mb") not in (None, "") else None,
                    version=str(body.get("version") or ""),
                    agent_type=str(body.get("agent_type") or "cli"),
                    meta=meta_payload,
                )
                self._send_json(HTTPStatus.OK, {"worker": worker})
                return

            if path == "/api/workers/join-codes":
                if not self._require_admin(ident):
                    return
                ttl_min = _parse_int(body["ttl_minutes"], "ttl_minutes", minimum=1, maximum=1440) if "ttl_minutes" in body else 15
                req_app = _parse_bool(body["require_approval"], "require_approval") if "require_approval" in body else False
                rep_toks = _parse_bool(body["replace_tokens"], "replace_tokens") if "replace_tokens" in body else False
                res = self.server.enrollment.create_join_code(
                    roles=body.get("roles") or "general",
                    fallbacks=body.get("fallbacks"),
                    harness=str(body.get("harness") or ""),
                    label=str(body.get("label") or ""),
                    ttl_sec=ttl_min * 60,
                    require_approval=req_app,
                    replace_tokens=rep_toks,
                    created_by=author,
                )
                base_url = self._base_url()
                res["board_url"] = base_url
                wid_flag = f' --worker-id "{res["label"]}"' if res.get("label") else ""
                res["command"] = f'agent-worker --enroll --url "{base_url}" --join-code "{res["code"]}"{wid_flag}'
                self._send_json(HTTPStatus.CREATED, res)
                return

            if path.startswith("/api/workers/pending/"):
                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[4] in ("approve", "deny"):
                    if not self._require_admin(ident):
                        return
                    req_id = unquote(parts[3])
                    if parts[4] == "approve":
                        res = self.server.enrollment.approve_request(
                            req_id,
                            roles=body.get("roles") if "roles" in body else None,
                            fallbacks=body.get("fallbacks") if "fallbacks" in body else None,
                            harness=str(body["harness"]) if body.get("harness") else None,
                            label=str(body["label"]) if "label" in body else None,
                            admin=False,
                            tokens_path=self.server.tokens_path,
                            store=self.server.store,
                            board_url=self._base_url(),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    res = self.server.enrollment.deny_request(
                        req_id,
                        reason=str(body.get("reason") or "Denied by board administrator"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

            if path.startswith("/api/workers/") and path.endswith("/join-code"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    if not self._require_admin(ident):
                        return
                    worker_id = unquote(parts[2])
                    worker = self.server.store.get_worker(worker_id)
                    if worker is None:
                        raise BoardError(f"Worker '{worker_id}' not found.", 404)
                    roles_arg = body.get("roles") if body.get("roles") else (worker.get("roles") or ["general"])
                    fb_arg = body.get("fallbacks") if "fallbacks" in body else (worker.get("fallbacks") or [])
                    harness_arg = str(body.get("harness") or worker.get("harness") or "")
                    label_arg = str(body.get("label") or worker["id"])
                    ttl_min = _parse_int(body["ttl_minutes"], "ttl_minutes", minimum=1, maximum=1440) if "ttl_minutes" in body else 15
                    req_app = _parse_bool(body["require_approval"], "require_approval") if "require_approval" in body else False
                    rep_toks = _parse_bool(body["replace_tokens"], "replace_tokens") if "replace_tokens" in body else False
                    res = self.server.enrollment.create_join_code(
                        roles=roles_arg,
                        fallbacks=fb_arg,
                        harness=harness_arg,
                        label=label_arg,
                        ttl_sec=ttl_min * 60,
                        require_approval=req_app,
                        replace_tokens=rep_toks,
                        created_by=author,
                    )
                    base_url = self._base_url()
                    res["worker_id"] = worker["id"]
                    res["board_url"] = base_url
                    res["command"] = (
                        f'agent-worker --enroll --url "{base_url}" --join-code "{res["code"]}" '
                        f'--worker-id "{worker["id"]}"'
                    )
                    self._send_json(HTTPStatus.CREATED, res)
                    return

            if path.startswith("/api/workers/") and path.endswith("/config"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    if not self._require_admin(ident):
                        return
                    worker_id = unquote(parts[2])
                    paused_val = _parse_bool(body["paused"], "paused") if "paused" in body else None
                    sync_tokens = _parse_bool(body["sync_token_roles"], "sync_token_roles") if "sync_token_roles" in body else True
                    worker = self.server.store.update_worker_config(
                        worker_id=worker_id,
                        paused=paused_val,
                        roles=body.get("roles") if isinstance(body.get("roles"), list) else None,
                        fallbacks=body.get("fallbacks") if isinstance(body.get("fallbacks"), list) else None,
                    )
                    synced_tokens = []
                    if sync_tokens and ("roles" in body or "fallbacks" in body):
                        merged_roles = list(
                            dict.fromkeys(
                                [str(r).strip() for r in ((worker.get("roles") or []) + (worker.get("fallbacks") or [])) if str(r).strip()]
                            )
                        )
                        if merged_roles:
                            for tok_rec in list_tokens(self.server.tokens_path):
                                if tok_rec.get("admin") or tok_rec.get("human") or tok_rec.get("advisor"):
                                    continue
                                if str(tok_rec.get("label") or "").strip().lower() == worker_id.lower():
                                    update_token(tok_rec["prefix"], roles=merged_roles, path=self.server.tokens_path)
                                    synced_tokens.append(tok_rec["prefix"])
                    self._send_json(HTTPStatus.OK, {"worker": worker, "synced_tokens": synced_tokens})
                    return

            if path == "/api/import/sprint-plan":
                if not self._require_admin(ident):
                    return
                markdown = body.get("markdown")
                if not isinstance(markdown, str) or not markdown.strip():
                    raise BoardError("Send the plan as 'markdown' (a non-empty string).", 400)
                lane_level = _parse_int(body["lane_level"], "lane_level", minimum=1, maximum=6) if body.get("lane_level") not in (None, "") else None
                parsed = parse_sprint_plan(
                    markdown,
                    plan=str(body.get("plan") or ""),
                    source_name=str(body.get("source") or ""),
                    lane_level=lane_level,
                )
                res = self.server.store.import_plan(
                    parsed,
                    created_by=author,
                    dry_run=_parse_bool(body["dry_run"], "dry_run") if "dry_run" in body else False,
                    create_lanes=_parse_bool(body["create_lanes"], "create_lanes") if "create_lanes" in body else True,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/maintenance/sweep":
                if not self._require_admin(ident):
                    return
                stale_raw = body["stale_days"] if "stale_days" in body else 10
                stale_days = _parse_int(stale_raw, "stale_days", minimum=1, maximum=3650)
                apply_flag = _parse_bool(body["apply"], "apply") if "apply" in body else False
                res = self.server.store.sweep_stale_tasks(
                    stale_days=stale_days,
                    apply=apply_flag,
                    author=author,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/maintenance/archive":
                if not self._require_admin(ident):
                    return
                arch_raw = body["archive_days"] if body.get("archive_days") is not None else self.server.store.archive_days
                archive_days = _parse_int(arch_raw, "archive_days", minimum=0, maximum=3650)
                apply_flag = _parse_bool(body["apply"], "apply") if "apply" in body else False
                res = self.server.store.archive_done_tasks(
                    archive_days=archive_days,
                    apply=apply_flag,
                    author=author,
                )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/demo/business":
                if not self._require_admin(ident):
                    return
                self._send_json(HTTPStatus.CREATED, seed_business_demo(self.server.store))
                return

            if path == "/api/demo/seed":
                if not self._require_admin(ident):
                    return
                for lane_name, lane_label, lane_desc in (
                    ("backend", "Backend", "Server, API and data work."),
                    ("review", "Review", "Plans and changes waiting on a human decision."),
                    ("ops", "Ops", "Infrastructure, certificates and deploys."),
                ):
                    if self.server.store.get_lane(lane_name) is None:
                        self.server.store.create_lane(lane_name, display_name=lane_label, description=lane_desc)
                t1 = self.server.store.create_task(
                    title="Add retry backoff to webhook client",
                    body="Implement exponential backoff with jitter for 429/5xx responses and add unit tests.",
                    role="backend",
                    tier="notify",
                    priority=3,
                    acceptance="Unit tests pass with 0 flaky retries.",
                    created_by="demo-seed",
                )
                t2 = self.server.store.create_task(
                    title="Review Q4 dependency upgrade plan",
                    body="Verify breaking changes before upgrading runtime libraries.",
                    role="review",
                    tier="gate",
                    priority=4,
                    acceptance="Human approval recorded on board.",
                    created_by="demo-seed",
                )
                self.server.store.handoff_task(
                    t2["id"],
                    author="laptop-claude",
                    harness="claude",
                    observation="Audited 14 packages; 2 minor version bumps have deprecated flags.",
                    conclusion="Safe to merge once flag migrations are reviewed.",
                    verification_method="Full pytest & smoke suite passed in isolated worktree.",
                )
                t3 = self.server.store.create_task(
                    title="Investigate staging TLS certificate renewal",
                    body="Confirm DNS-01 challenge credentials for staging subdomain.",
                    role="ops",
                    tier="notify",
                    priority=2,
                    created_by="demo-seed",
                )
                self.server.store.block_task(
                    t3["id"],
                    author="devbox-agy",
                    kind="needs_input",
                    reason="Waiting on staging DNS zone ID from team lead.",
                )
                t4 = self.server.store.create_task(
                    title="Bootstrap CI workflow and README quickstart",
                    body="Set up automated test execution on push and pull requests.",
                    role="general",
                    tier="silent",
                    priority=1,
                    created_by="demo-seed",
                )
                self.server.store.complete_task(
                    t4["id"],
                    author="devbox-agy",
                    evidence="GitHub Actions workflow green.",
                )
                self.server.store.create_task(
                    title="Write release notes for the webhook retry change",
                    body="Any available Claude agent can pick this up; it is not tied to one machine.",
                    role="general",
                    tier="notify",
                    priority=2,
                    created_by="demo-seed",
                    assigned_harness="claude",
                )
                self.server.store.worker_heartbeat(
                    "laptop-claude",
                    "macbook-pro",
                    "claude-gui",
                    roles=["backend", "review"],
                    fallbacks=["general"],
                    status="idle",
                    last_action=f"Submitted handoff on {t2['id']}",
                    mem_avail_mb=12400,
                    agent_type="gui",
                )
                self.server.store.worker_heartbeat(
                    "devbox-agy",
                    "linux-vm",
                    "agy",
                    roles=["general", "ops"],
                    fallbacks=[],
                    status="idle",
                    last_action=f"Completed {t4['id']}",
                    mem_avail_mb=4200,
                    agent_type="cli",
                )
                self.server.store.worker_heartbeat(
                    "claude-duet-mobile",
                    "claude.ai",
                    "claude-duet",
                    roles=["review", "general"],
                    fallbacks=[],
                    status="idle",
                    last_action="Connected via Streamable HTTP MCP",
                    mem_avail_mb=None,
                    agent_type="cloud",
                )
                self._send_json(HTTPStatus.CREATED, {"ok": True, "seeded_tasks": 5, "seeded_workers": 3})
                return

            if path == "/api/lanes":
                if not self._require_admin(ident):
                    return
                min_mem = _parse_int(body["min_mem_mb"], "min_mem_mb", minimum=0) if body.get("min_mem_mb") not in (None, "") else 512
                warn_h = _parse_int(body["stale_warn_hours"], "stale_warn_hours", minimum=1) if body.get("stale_warn_hours") not in (None, "") else None
                exp_d = _parse_int(body["stale_expire_days"], "stale_expire_days", minimum=1) if body.get("stale_expire_days") not in (None, "") else None
                arch_d = _parse_int(body["archive_days"], "archive_days", minimum=0) if body.get("archive_days") not in (None, "") else None
                lane = self.server.store.create_lane(
                    name=str(body.get("name") or ""),
                    display_name=str(body.get("display_name") or ""),
                    description=str(body.get("description") or ""),
                    aliases=body.get("aliases"),
                    color=str(body.get("color") or ""),
                    default_tier=str(body.get("default_tier") or "notify"),
                    default_prompt=str(body.get("default_prompt") or ""),
                    min_mem_mb=min_mem,
                    stale_warn_hours=warn_h,
                    stale_expire_days=exp_d,
                    archive_days=arch_d,
                )
                self._send_json(HTTPStatus.CREATED, {"lane": lane})
                return

            if path == "/api/harnesses":
                if not self._require_admin(ident):
                    return
                env_val = body.get("default_env")
                if isinstance(env_val, str) and env_val.strip():
                    try:
                        env_val = json.loads(env_val)
                    except ValueError:
                        raise BoardError("Invalid JSON in 'default_env'.", 400)
                if env_val is not None and not isinstance(env_val, dict):
                    raise BoardError("'default_env' must be a JSON object.", 400)
                h = self.server.store.create_harness(
                    harness_id=str(body.get("id") or ""),
                    name=str(body.get("name") or ""),
                    agent_type=str(body.get("agent_type") or "cli"),
                    adapter=str(body.get("adapter") or "custom"),
                    default_cmd=str(body.get("default_cmd") or ""),
                    description=str(body.get("description") or ""),
                    default_env=env_val,
                )
                self._send_json(HTTPStatus.CREATED, {"harness": h})
                return

            if path == "/api/tokens":
                if not self._require_admin(ident):
                    return
                is_tok_admin = _parse_bool(body["admin"], "admin") if "admin" in body else False
                is_tok_human = _parse_bool(body["human"], "human") if "human" in body else False
                is_tok_advisor = _parse_bool(body["advisor"], "advisor") if "advisor" in body else False
                if is_tok_human and not self._require_human(ident, "Minting a human approver token"):
                    return
                try:
                    res = issue_token(
                        roles=body.get("roles") or "general",
                        harness=str(body.get("harness") or "generic"),
                        label=str(body.get("label") or ""),
                        admin=is_tok_admin,
                        path=self.server.tokens_path,
                        human=is_tok_human,
                        advisor=is_tok_advisor,
                    )
                except ValueError as exc:
                    raise BoardError(str(exc), 400) from exc
                self._send_json(HTTPStatus.CREATED, res)
                return

            if path == "/api/schedules":
                if not self._require_admin(ident):
                    return
                prio = _parse_int(body["priority"], "priority") if "priority" in body else 1
                skip_open = _parse_bool(body["skip_if_open"], "skip_if_open") if "skip_if_open" in body else True
                enabled = _parse_bool(body["enabled"], "enabled") if "enabled" in body else True
                sched = self.server.schedules.create_schedule(
                    name=str(body.get("name") or ""),
                    cadence=str(body.get("cadence") or ""),
                    title_template=str(body.get("title_template") or ""),
                    body_template=str(body.get("body_template") or ""),
                    role=str(body.get("role") or "general"),
                    tier=str(body.get("tier") or "notify"),
                    priority=prio,
                    assigned_harness=str(body.get("assigned_harness") or ""),
                    assigned_worker=str(body.get("assigned_worker") or ""),
                    repo=str(body.get("repo") or ""),
                    acceptance=str(body.get("acceptance") or ""),
                    skip_if_open=skip_open,
                    enabled=enabled,
                    created_by=author,
                )
                self._send_json(HTTPStatus.CREATED, {"schedule": sched})
                return

            if path.startswith("/api/schedules/") and path.endswith("/run"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    if not self._require_admin(ident):
                        return
                    sid = unquote(parts[2])
                    res = self.server.schedules.run_schedule_now(sid, author=author, force=True)
                    self._send_json(HTTPStatus.OK, res)
                    return

            if path == "/api/invites":
                # Same people who may mint a human token directly: a human approver with admin.
                if not self._require_admin(ident) or not self._require_human(ident, "Creating an approver link"):
                    return
                is_inv_admin = _parse_bool(body["admin"], "admin") if "admin" in body else True
                try:
                    hours = float(body.get("hours", 24))
                except (TypeError, ValueError) as exc:
                    raise BoardError("'hours' must be a number.", 400) from exc
                res = create_invite(
                    roles=body.get("roles") or "*",
                    label=str(body.get("label") or ""),
                    admin=is_inv_admin,
                    ttl_sec=int(hours * 3600),
                    created_by=str(ident.get("label") or ident.get("prefix") or ""),
                    path=self.server.tokens_path,
                )
                res["url"] = f"{self._base_url()}/#invite={res['code']}"
                self._send_json(HTTPStatus.CREATED, res)
                return

            inv_parts = path.strip("/").split("/")
            if len(inv_parts) == 4 and inv_parts[:2] == ["api", "invites"] and inv_parts[3] == "revoke":
                if not self._require_admin(ident) or not self._require_human(ident, "Cancelling an approver link"):
                    return
                if not revoke_invite(inv_parts[2], path=self.server.tokens_path):
                    raise BoardError(f"No pending approver link '{inv_parts[2]}'.", 404)
                self._send_json(HTTPStatus.OK, {"revoked": True, "id": inv_parts[2]})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            ident = self._require_auth(allow_local_ui=True)
            if not ident:
                return
            if self._refuse_advisor_write(ident, path):
                return
            parts = path.strip("/").split("/")
            if path.startswith("/api/tasks/") and len(parts) == 3:
                task_id = unquote(parts[2])
                detail = self.server.store.get_task_detail(task_id)
                cur_role = detail["task"]["role"]
                if not authorized_for_role(ident, cur_role):
                    raise BoardError("Token not authorized for this task's role.", 403)
                body = self._read_json()
                author = ident.get("label") or ident.get("harness") or "agent"
                if "role" in body and body["role"] is not None:
                    target_role = str(body["role"]).strip()
                    resolved_target = self.server.store.resolve_lane(target_role)
                    if not (authorized_for_role(ident, target_role) or authorized_for_role(ident, resolved_target)):
                        raise BoardError(f"Token not authorized to move tasks into role '{target_role}'.", 403)
                prio_val = _parse_int(body["priority"], "priority") if "priority" in body and body["priority"] not in (None, "") else None
                res = self.server.store.update_task(
                    task_id,
                    role=str(body["role"]) if "role" in body and body["role"] is not None else None,
                    title=str(body["title"]) if "title" in body and body["title"] is not None else None,
                    body=str(body["body"]) if "body" in body and body["body"] is not None else None,
                    priority=prio_val,
                    tier=str(body["tier"]) if "tier" in body and body["tier"] is not None else None,
                    acceptance=str(body["acceptance"]) if "acceptance" in body and body["acceptance"] is not None else None,
                    repo=str(body["repo"]) if "repo" in body and body["repo"] is not None else None,
                    assigned_harness=str(body["assigned_harness"]) if "assigned_harness" in body and body["assigned_harness"] is not None else None,
                    assigned_worker=str(body["assigned_worker"]) if "assigned_worker" in body and body["assigned_worker"] is not None else None,
                    depends_on=body.get("depends_on"),
                    has_depends_on=("depends_on" in body),
                    author=author,
                    is_human=is_human(ident),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if not self._require_admin(ident):
                return
            if path.startswith("/api/notifications") and handle_notification_route(self, "PATCH", path, {}, ident):
                return
            if path.startswith("/api/schedules/") and len(parts) == 3:
                sid = unquote(parts[2])
                body = self._read_json()
                fields_s: Dict[str, Any] = {}
                for key in ("name", "cadence", "role", "tier", "title_template", "body_template", "acceptance", "repo", "assigned_harness", "assigned_worker"):
                    if key in body:
                        fields_s[key] = body[key]
                if "priority" in body and body["priority"] not in (None, ""):
                    fields_s["priority"] = _parse_int(body["priority"], "priority")
                if "skip_if_open" in body:
                    fields_s["skip_if_open"] = _parse_bool(body["skip_if_open"], "skip_if_open")
                if "enabled" in body:
                    fields_s["enabled"] = _parse_bool(body["enabled"], "enabled")
                sched = self.server.schedules.update_schedule(sid, **fields_s)
                self._send_json(HTTPStatus.OK, {"ok": True, "schedule": sched})
                return
            if path.startswith("/api/lanes/") and len(parts) == 3:
                lane_name = unquote(parts[2])
                body = self._read_json()
                fields: Dict[str, Any] = {}
                for key in ("display_name", "description", "aliases", "color", "default_tier", "default_prompt"):
                    if key in body:
                        fields[key] = body[key]
                if "min_mem_mb" in body:
                    fields["min_mem_mb"] = _parse_int(body["min_mem_mb"], "min_mem_mb", minimum=0) if body["min_mem_mb"] not in (None, "") else 512
                if "stale_warn_hours" in body:
                    fields["stale_warn_hours"] = _parse_int(body["stale_warn_hours"], "stale_warn_hours", minimum=1) if body["stale_warn_hours"] not in (None, "") else None
                if "stale_expire_days" in body:
                    fields["stale_expire_days"] = _parse_int(body["stale_expire_days"], "stale_expire_days", minimum=1) if body["stale_expire_days"] not in (None, "") else None
                if "archive_days" in body:
                    fields["archive_days"] = _parse_int(body["archive_days"], "archive_days", minimum=0) if body["archive_days"] not in (None, "") else None
                lane = self.server.store.update_lane(lane_name, **fields)
                self._send_json(HTTPStatus.OK, {"ok": True, "lane": lane})
                return
            if path.startswith("/api/harnesses/") and len(parts) == 3:
                hid = unquote(parts[2])
                body = self._read_json()
                fields = {}
                for key in ("name", "agent_type", "adapter", "default_cmd", "description"):
                    if key in body:
                        fields[key] = body[key]
                if "default_env" in body:
                    env_val = body["default_env"]
                    if isinstance(env_val, str) and env_val.strip():
                        try:
                            env_val = json.loads(env_val)
                        except ValueError:
                            raise BoardError("Invalid JSON in 'default_env'.", 400)
                    fields["default_env"] = env_val
                harness_obj = self.server.store.update_harness(hid, **fields)
                self._send_json(HTTPStatus.OK, {"ok": True, "harness": harness_obj})
                return
            if path.startswith("/api/tokens/") and len(parts) == 3:
                prefix = unquote(parts[2])
                body = self._read_json()
                roles_val: Any = None
                if "roles" in body:
                    raw_roles = body["roles"]
                    if isinstance(raw_roles, str):
                        if not [r.strip() for r in raw_roles.split(",") if r.strip()]:
                            raise BoardError("roles must be a non-empty string or list.", 400)
                        roles_val = raw_roles
                    elif isinstance(raw_roles, list):
                        clean_roles = [str(r).strip() for r in raw_roles if str(r).strip()]
                        if not clean_roles:
                            raise BoardError("roles must be a non-empty string or list.", 400)
                        roles_val = clean_roles
                    else:
                        raise BoardError("roles must be a non-empty string or list.", 400)
                admin_val = _parse_bool(body["admin"], "admin") if "admin" in body else None
                human_val = _parse_bool(body["human"], "human") if "human" in body else None
                if human_val is not None and not self._require_human(ident, "Changing a token's human approver flag"):
                    return
                label_val = str(body["label"]) if "label" in body else None
                harness_val = str(body["harness"]) if "harness" in body else None
                try:
                    updated = update_token(
                        prefix,
                        roles=roles_val,
                        admin=admin_val,
                        label=label_val,
                        harness=harness_val,
                        path=self.server.tokens_path,
                        human=human_val,
                    )
                except ValueError as exc:
                    raise BoardError(str(exc), 400)
                if updated is None:
                    raise BoardError(f"Token '{prefix}' not found.", 404)
                self._send_json(HTTPStatus.OK, {"ok": True, "token": updated})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            ident = self._require_auth(allow_local_ui=True)
            if not ident or not self._require_admin(ident):
                return
            parts = path.strip("/").split("/")
            if path.startswith("/api/tokens/") and len(parts) == 3:
                prefix = unquote(parts[2])
                n = revoke_token(prefix, self.server.tokens_path)
                if n:
                    self.server.store.revoke_oauth_by_parent_prefix(prefix)
                self._send_json(HTTPStatus.OK, {"ok": True, "revoked": n})
                return
            if path.startswith("/api/workers/join-codes/") and len(parts) == 4:
                code_id = unquote(parts[3])
                if not self.server.enrollment.revoke_join_code(code_id):
                    raise BoardError(f"Join code '{code_id}' not found.", 404)
                self._send_json(HTTPStatus.OK, {"ok": True, "revoked": True, "id": code_id})
                return
            if path.startswith("/api/workers/") and len(parts) == 3:
                worker_id = unquote(parts[2])
                res = self.server.store.delete_worker(worker_id)
                self._send_json(HTTPStatus.OK, res)
                return
            if path.startswith("/api/lanes/") and len(parts) == 3:
                lane_name = unquote(parts[2])
                res = self.server.store.delete_lane(lane_name)
                self._send_json(HTTPStatus.OK, res)
                return
            if path.startswith("/api/harnesses/") and len(parts) == 3:
                hid = unquote(parts[2])
                res = self.server.store.delete_harness(hid)
                self._send_json(HTTPStatus.OK, res)
                return
            if path.startswith("/api/schedules/") and len(parts) == 3:
                sid = unquote(parts[2])
                res = self.server.schedules.delete_schedule(sid)
                self._send_json(HTTPStatus.OK, res)
                return
            if path.startswith("/api/notifications") and handle_notification_route(self, "DELETE", path, {}, ident):
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="agent-board-server", description="Run the agent-board HTTP + MCP + Web UI server")
    p.add_argument("--host", default=os.environ.get("AGENT_BOARD_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("AGENT_BOARD_PORT", "8731")))
    p.add_argument("--db", default=str(default_db_path()))
    p.add_argument("--tokens", default=str(default_tokens_path()))
    p.add_argument("--public-url", default=os.environ.get("AGENT_BOARD_PUBLIC_URL", ""))
    p.add_argument(
        "--archive-days",
        type=int,
        default=default_archive_days(),
        help="Auto-archive done tasks older than N days (default 7; 0 disables)",
    )
    p.add_argument(
        "--local-admin",
        action="store_true",
        default=os.environ.get("AGENT_BOARD_LOCAL_ADMIN", "1") == "1",
        help="Allow unauthenticated admin access from direct loopback (127.0.0.1/::1, non-proxied) for local Web UI",
    )
    p.add_argument("--no-local-admin", action="store_false", dest="local_admin")
    p.add_argument(
        "--local-human",
        action="store_true",
        default=os.environ.get("AGENT_BOARD_LOCAL_HUMAN", "0") == "1",
        help=(
            "Also treat direct loopback requests as a human approver. Only for single-user test setups: "
            "any local process, including a local agent, could then approve gate cards."
        ),
    )
    p.add_argument(
        "--board-name",
        default=os.environ.get("AGENT_BOARD_NAME", ""),
        help="Human-friendly name advertised via /health and LAN discovery (default: hostname)",
    )
    p.add_argument(
        "--discovery-port",
        type=int,
        default=int(os.environ.get("AGENT_BOARD_DISCOVERY_PORT", str(DEFAULT_DISCOVERY_PORT))),
        help=f"UDP port for LAN discovery beacon (default {DEFAULT_DISCOVERY_PORT}; 0 disables)",
    )
    p.add_argument(
        "--no-enrollment",
        action="store_false",
        dest="enrollment_enabled",
        default=os.environ.get("AGENT_BOARD_ENROLLMENT", "1") != "0",
        help="Disable worker self-enrollment (/api/workers/enroll)",
    )
    p.add_argument(
        "--auto-approve-enrollment",
        action="store_true",
        default=os.environ.get("AGENT_BOARD_AUTO_APPROVE", "0") == "1",
        help="Automatically approve enrollment requests from direct private/LAN/Tailscale peers (opt-in)",
    )
    p.add_argument(
        "--allow-remote-enroll",
        action="store_true",
        default=os.environ.get("AGENT_BOARD_ALLOW_REMOTE_ENROLL", "0") == "1",
        help="Allow unauthenticated knock requests through reverse proxies or non-private IPs (requires UI approval)",
    )
    args = p.parse_args(argv)

    store = BoardStore(args.db, archive_days=max(0, args.archive_days))
    srv = AgentBoardServer(
        (args.host, args.port),
        store=store,
        tokens_path=Path(args.tokens),
        public_url=args.public_url,
        local_admin=args.local_admin,
        local_human=args.local_admin and args.local_human,
        board_name=args.board_name,
        enrollment_enabled=args.enrollment_enabled,
        auto_approve_enrollment=args.auto_approve_enrollment,
        allow_remote_enroll=args.allow_remote_enroll,
        discovery_port=args.discovery_port,
    )
    beacon_info = f", udp_discovery={srv.beacon.bound_port}" if srv.beacon else ""
    print(
        f"agent-board v{__version__} listening on http://{args.host}:{args.port} "
        f"(name={srv.board_name}, db={args.db}, local_admin={args.local_admin}, "
        f"local_human={args.local_admin and args.local_human}, enrollment={args.enrollment_enabled}{beacon_info})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
