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

import argparse, hashlib, json, os, socket, threading, time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

from board import __version__, admin_cards as admin_cards_mod, auth_guards, installs as installs_mod, profiles as profiles_mod, reliability as rel_mod
from board.admin_routes import handle_admin_route
from board.discovery import DEFAULT_DISCOVERY_PORT, DiscoveryBeacon, EnrollmentManager, is_private_client
from board.install_routes import handle_install_route
from board.worker_auth import handle_worker_auth_route; from board.sessions import handle_session_route
from board.mcp import (
    handle_mcp_jsonrpc, handle_oauth_authorize_post, handle_oauth_token_post, oauth_authorization_server,
    oauth_protected_resource, register_oauth_client, render_consent_html, resolve_mcp_identity,
)
from board.demo import seed_business_demo
from board.federation import FederationManager
from board.federation_routes import handle_federation_route
from board.importer import parse_sprint_plan
from board.notification_routes import handle_notification_route
from board.notifications import NotificationManager
from board.onboarding_routes import handle_onboarding_route
from board.playbook_routes import handle_playbook_route
from board.playbooks import PlaybookManager
from board.schedules import ScheduleManager
from board.security import SlidingRateLimiter, record_audit_event
from board.webhooks import register_board_context, unregister_board_context
from board.store import BoardError, BoardStore, default_archive_days, default_db_path
from board.tokens import (
    allowed_roles_for_read, authorized_for_role, authorized_for_task_action, authorized_to_read,
    can_approve_role, default_tokens_path, is_advisor, is_human, list_tokens, reads_all_lanes,
    redeem_invite, update_token,
)
from board.updater import check_for_update

WEB_DIR = Path(__file__).resolve().parent / "web"

STATIC_WEB_ASSETS: Dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/playbooks.css": ("playbooks.css", "text/css; charset=utf-8"),
    "/focus.css": ("focus.css", "text/css; charset=utf-8"),
    "/workflow.css": ("workflow.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/decision-modal.js": ("decision-modal.js", "application/javascript; charset=utf-8"),
    "/playbook-editor.js": ("playbook-editor.js", "application/javascript; charset=utf-8"),
    "/ui-utils.js": ("ui-utils.js", "application/javascript; charset=utf-8"),
    "/workers-ui.js": ("workers-ui.js", "application/javascript; charset=utf-8"),
    "/tokens-ui.js": ("tokens-ui.js", "application/javascript; charset=utf-8"),
    "/notifications.js": ("notifications.js", "application/javascript; charset=utf-8"),
    "/swarms.js": ("swarms.js", "application/javascript; charset=utf-8"),
    "/initiatives.js": ("initiatives.js", "application/javascript; charset=utf-8"),
    "/deliverables.js": ("deliverables.js", "application/javascript; charset=utf-8"),
    "/playbooks.js": ("playbooks.js", "application/javascript; charset=utf-8"),
    "/federation.js": ("federation.js", "application/javascript; charset=utf-8"),
    "/onboarding.css": ("onboarding.css", "text/css; charset=utf-8"),
    "/onboarding.js": ("onboarding.js", "application/javascript; charset=utf-8"),
    "/cards.css": ("cards.css", "text/css; charset=utf-8"),
    "/card-ui.js": ("card-ui.js", "application/javascript; charset=utf-8"),
    "/recap-docs.js": ("recap-docs.js", "application/javascript; charset=utf-8"),
    "/byok.js": ("byok.js", "application/javascript; charset=utf-8"),
    "/pwa.js": ("pwa.js", "application/javascript; charset=utf-8"),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}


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
        stale_days: Optional[int] = None,
        stale_sweep_interval_sec: Optional[int] = None,
        allowed_enroll_lanes: Any = None,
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
        self.store.board_id = self.board_id
        self.enrollment_enabled = bool(enrollment_enabled)
        self.allow_remote_enroll = bool(allow_remote_enroll)
        self.rate_limiter = SlidingRateLimiter()
        self.enrollment = EnrollmentManager(auto_approve=auto_approve_enrollment, store=store, allowed_lanes=allowed_enroll_lanes)
        self.schedules = ScheduleManager(store)
        self.notifications = NotificationManager(store)
        self.playbooks = PlaybookManager(store)
        self.federation = FederationManager(store)
        register_board_context(store.db_path, board_url=self.public_url, board_name=self.board_name)
        self._scheduler_stop = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        self.stale_days, self.stale_sweep_interval_sec = stale_days, stale_sweep_interval_sec
        if scheduler_interval_sec and float(scheduler_interval_sec) > 0:
            interval, steps = float(scheduler_interval_sec), (
                self.schedules.tick_due_schedules,
                lambda: self.store.tick_stale_expiry(stale_days=self.stale_days, interval_sec=self.stale_sweep_interval_sec),
                lambda: self.notifications.tick_stale_alerts(board_url=self.public_url, board_name=self.board_name),
            )
            def _sched_loop() -> None:
                while not self._scheduler_stop.wait(interval):
                    for step in steps:
                        try:
                            step()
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

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else ""

    def _check_rate_limit(self, bucket: str, limit: int, window_sec: int = 60, key: Optional[str] = None) -> bool:
        cip = self._client_ip()
        allowed, retry = self.server.rate_limiter.check(bucket, cip if key is None else key, limit, window_sec)
        if allowed:
            return True
        record_audit_event(
            self.server.store, action="auth.rate_limited", actor=bucket,
            target=urlparse(self.path).path, client_ip=cip,
            detail={"bucket": bucket, "limit": limit, "window_sec": window_sec, "retry_after_sec": retry},
        )
        self._send_json(
            HTTPStatus.TOO_MANY_REQUESTS,
            {"error": "Rate limit exceeded. Try again shortly.", "retry_after_sec": retry},
            {"Retry-After": str(retry)},
        )
        return False

    def _require_auth(self, allow_local_ui: bool = False) -> Optional[Dict[str, Any]]:
        ident = resolve_mcp_identity(self.headers.get("Authorization"), self.server.tokens_path, store=self.server.store)
        if ident:
            return ident
        # A credential that was presented and failed never falls back to the
        # loopback identity: a stale or wrong token gets a clear 401.
        presented = bool((self.headers.get("Authorization") or "").strip())
        if presented and not self._check_rate_limit("auth_fail", 20, 60):
            return None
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

            if path in STATIC_WEB_ASSETS:
                fname, ctype = STATIC_WEB_ASSETS[path]
                asset_path = WEB_DIR / fname
                if not asset_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"{fname} not found"})
                    return
                hdrs = {"Service-Worker-Allowed": "/"} if path == "/sw.js" else None
                self._send_bytes(HTTPStatus.OK, ctype, asset_path.read_bytes(), hdrs)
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
                        "identity": {**ident, "approver_roles": ident.get("approver_roles")},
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
                allowed = allowed_roles_for_read(ident, expand_roles=self.server.store.expand_role_aliases)
                self._send_json(HTTPStatus.OK, self.server.store.standup_summary(hours=hours, allowed_roles=allowed, workspace=qs.get("workspace")))
                return

            if path == "/api/today":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                allowed = allowed_roles_for_read(ident, expand_roles=self.server.store.expand_role_aliases)
                visible = _parse_int(qs["visible"], "visible", minimum=1, maximum=50) if "visible" in qs else 5
                toks = list_tokens(self.server.tokens_path)
                self._send_json(HTTPStatus.OK, self.server.store.today(allowed_roles=allowed, visible=visible, active_tokens=toks, workspace=qs.get("workspace", ""), identity=ident))
                return

            if path == "/api/tasks":
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                req_role = qs.get("role")
                if req_role and not authorized_to_read(ident, req_role, resolve_lane=self.server.store.resolve_lane):
                    raise BoardError(f"Token not authorized for role '{req_role}'.", 403)
                allowed = allowed_roles_for_read(ident, expand_roles=self.server.store.expand_role_aliases)
                limit = _parse_int(qs["limit"], "limit", minimum=1) if "limit" in qs else 200
                include_archived = _parse_bool(qs["include_archived"], "include_archived") if "include_archived" in qs else False
                tasks = self.server.store.list_tasks(status=qs.get("status"), role=req_role, allowed_roles=allowed, limit=limit, include_archived=include_archived, workspace=qs.get("workspace"))
                self._send_json(HTTPStatus.OK, {"tasks": tasks})
                return

            if path in ("/api/install-runs", "/api/admin-runs", "/api/noc/n15") or (path.startswith("/api/tasks/") and (path.endswith("/install-runs") or path.endswith("/admin-runs"))):
                if handle_install_route(self, "GET", path, qs, None):
                    return
            if path.startswith("/api/runs/") or (path.startswith("/api/tasks/") and (path.endswith("/runs") or "/runs/" in path)):
                ident = self._require_auth(allow_local_ui=True)
                if not ident or handle_session_route(self, "GET", path, qs, ident):
                    return
            if path.startswith("/api/tasks/"):
                parts = path.strip("/").split("/")
                if len(parts) == 3:
                    ident = self._require_auth(allow_local_ui=True)
                    if not ident:
                        return
                    task_id = unquote(parts[2])
                    allowed = allowed_roles_for_read(ident, expand_roles=self.server.store.expand_role_aliases)
                    detail = self.server.store.get_task_detail(task_id, allowed_roles=allowed)
                    if not authorized_for_task_action(ident, detail["task"], "read", resolve_lane=self.server.store.resolve_lane):
                        raise BoardError("Token not authorized for this task's role.", 403)
                    self._send_json(HTTPStatus.OK, detail)
                    return

            if path.startswith("/api/workers/") and path.endswith("/quarantines"):
                ident = self._require_auth(allow_local_ui=True)
                if not ident or rel_mod.handle_reliability_route(self, "GET", path, qs, ident):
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

            if (path in ("/api/audit", "/api/lanes", "/api/harnesses", "/api/tokens", "/api/invites", "/api/schedules", "/api/worker-profiles")
                    or path.startswith("/api/worker-profiles/") or (path.startswith("/api/workers/") and path.endswith("/profile"))):
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                if handle_admin_route(self, "GET", path, qs, ident):
                    return

            if path.startswith("/api/notifications"):
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                if handle_notification_route(self, "GET", path, qs, ident):
                    return

            if path.startswith("/api/playbooks"):
                ident = self._require_auth(allow_local_ui=True)
                if not ident:
                    return
                if handle_playbook_route(self, "GET", path, qs, ident):
                    return

            if path == "/api/workspaces" or path.startswith("/api/federation"):
                ident = self._require_auth(allow_local_ui=True)
                if ident:
                    handle_federation_route(self, "GET", path, qs, ident)
                return

            if path.startswith("/api/onboarding"):
                ident = self._require_auth(allow_local_ui=True)
                if ident:
                    handle_onboarding_route(self, "GET", path, qs, ident)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            if exc.status_code == 403:
                rel_mod.maybe_auto_quarantine_on_http_403(self.server.store, locals().get("ident"), path, str(exc))
            self._send_json(exc.status_code, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_swarm_post(
        self, ident: Dict[str, Any], body: Dict[str, Any], author: str, parent_id: Optional[str] = None
    ) -> None:
        installs_mod.reject_install_request_in_payload(body, "swarms")
        pid = parent_id if parent_id is not None else (str(body.get("parent_id") or "").strip() or None)
        resolve_fn = self.server.store.resolve_lane
        if pid:
            parent_role = self.server.store.get_task_detail(pid)["task"]["role"]
            if not authorized_for_role(ident, parent_role, resolve_lane=resolve_fn):
                raise BoardError("Token not authorized for this parent task's role.", 403)
        else:
            parent_role = str(body.get("role") or ident.get("role") or "general")
            if not authorized_for_role(ident, parent_role, resolve_lane=resolve_fn):
                raise BoardError(f"Token not authorized to spawn swarm in role '{parent_role}'.", 403)
        subtasks = body.get("subtasks")
        if isinstance(subtasks, list):
            for st in subtasks:
                if isinstance(st, dict):
                    sr = str(st.get("role") or "").strip() or parent_role
                    if not authorized_for_role(ident, sr, resolve_lane=resolve_fn):
                        raise BoardError(f"Token not authorized to create subtask in role '{sr}'.", 403)
        synthesis = body.get("synthesis")
        if isinstance(synthesis, dict):
            syn_r = str(synthesis.get("role") or "").strip() or parent_role
            if not authorized_for_role(ident, syn_r, resolve_lane=resolve_fn):
                raise BoardError(f"Token not authorized to create synthesis task in role '{syn_r}'.", 403)
        prio = _parse_int(body["priority"], "priority") if "priority" in body and body["priority"] not in (None, "") else 3
        res = self.server.store.spawn_swarm(
            parent_id=pid, title=str(body.get("title") or ""), body=str(body.get("body") or ""),
            role=parent_role, priority=prio, repo=str(body.get("repo") or ""),
            workspace=str(body.get("workspace") or ""), subtasks=subtasks, synthesis=synthesis,
            created_by=str(body.get("created_by") or author),
            origin=profiles_mod.origin_from_identity(ident), identity=ident,
        )
        self._send_json(HTTPStatus.CREATED, res)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        try:
            # OAuth 2.1 endpoints
            if path == "/oauth/register":
                if not self._check_rate_limit("oauth", 30, 60):
                    return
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
                if not self._check_rate_limit("oauth", 30, 60):
                    return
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
                if not self._check_rate_limit("invite_claim", 10, 60):
                    return
                body = self._read_json()
                try:
                    res = redeem_invite(str(body.get("code") or ""), label=str(body.get("label") or ""),
                                        path=self.server.tokens_path)
                except ValueError as exc:
                    raise BoardError(str(exc), 400) from exc
                rec = res.get("record") or {}
                inv = res.get("invite") or {}
                record_audit_event(
                    self.server.store, action="invite.claimed",
                    actor=str(rec.get("label") or rec.get("prefix") or ""),
                    target=str(rec.get("prefix") or ""),
                    client_ip=self._client_ip(),
                    detail={"invite_id": inv.get("id", ""), "roles": rec.get("roles", []),
                            "admin": bool(rec.get("admin")), "human": bool(rec.get("human"))},
                )
                self._send_json(HTTPStatus.CREATED, res)
                return

            # Worker self-enrollment: private-network knock OR HTTPS redemption with a one-time join_code.
            # Never mints admin or human approver tokens.
            if path == "/api/workers/enroll":
                if not self._check_rate_limit("enroll", 20, 60):
                    return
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
                    if res.get("status") == "approved" and "capabilities" in body and res.get("worker_id"):
                        self.server.store.update_worker_config(str(res["worker_id"]), capabilities=body.get("capabilities"))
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
                if res.get("status") == "approved" and "capabilities" in body and res.get("worker_id"):
                    self.server.store.update_worker_config(str(res["worker_id"]), capabilities=body.get("capabilities"))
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
            if path.startswith("/api/playbooks") and handle_playbook_route(self, "POST", path, {}, ident):
                return
            if path.startswith("/api/federation") and handle_federation_route(self, "POST", path, {}, ident):
                return
            if path in ("/api/onboarding/apply", "/api/demo/clear"):
                author_hdr = str(ident.get("label") or ident.get("harness") or "admin")
                if handle_onboarding_route(self, "POST", path, {}, ident, author=author_hdr):
                    return
            if handle_install_route(self, "POST", path, {}, ident):
                return
            if handle_worker_auth_route(self, "POST", path, {}, ident):
                return
            if rel_mod.handle_reliability_route(self, "POST", path, {}, ident):
                return
            if handle_admin_route(self, "POST", path, {}, ident):
                return
            body = self._read_json()
            author = ident.get("label") or ident.get("harness") or "agent"
            harness = auth_guards.effective_harness(ident, body.get("harness"))
            is_admin = bool(ident.get("admin"))

            if path == "/api/swarms":
                self._handle_swarm_post(ident, body, author)
                return

            if path == "/api/tasks":
                role = str(body.get("role") or ident.get("role") or "general")
                if not authorized_for_role(ident, role, resolve_lane=self.server.store.resolve_lane):
                    raise BoardError(f"Token not authorized to create tasks in role '{role}'.", 403)
                auth_guards.assert_bound_worker_id(ident, body.get("worker_id"))
                priority = _parse_int(body["priority"], "priority") if "priority" in body else 1
                tier_exp = "tier" in body and body.get("tier") not in (None, "")
                task = self.server.store.create_task(
                    title=str(body.get("title") or ""), body=str(body.get("body") or ""), role=role,
                    tier=str(body.get("tier") or "notify"), priority=priority, repo=str(body.get("repo") or ""),
                    acceptance=str(body.get("acceptance") or ""), created_by=str(body.get("created_by") or author),
                    assigned_harness=str(body.get("assigned_harness") or ""), assigned_worker=str(body.get("assigned_worker") or ""),
                    reviewer_type=str(body.get("reviewer_type") or ""), depends_on=body.get("depends_on"),
                    parent_id=str(body["parent_id"]) if body.get("parent_id") is not None else None,
                    model_tier=str(body.get("model_tier") or "auto"), thinking_level=str(body.get("thinking_level") or "auto"),
                    branch_name=str(body.get("branch_name") or ""), workspace=str(body.get("workspace") or ""),
                    remote_ref=str(body.get("remote_ref") or ""), identity=ident, tier_explicit=tier_exp,
                    **admin_cards_mod.extract_create_task_kwargs(body, ident),
                )
                self._send_json(HTTPStatus.CREATED, {"task": task, "warnings": task.get("warnings", [])})
                return

            if path == "/api/tasks/next":
                req_roles = body.get("roles")
                roles = [str(r) for r in req_roles] if (isinstance(req_roles, list) and req_roles) else ([str(body["role"])] if body.get("role") else (["*"] if is_admin else list(ident.get("roles") or ["general"])))
                for r in roles:
                    if not authorized_for_role(ident, r, resolve_lane=self.server.store.resolve_lane):
                        raise BoardError(f"Token not authorized to claim role '{r}'.", 403)
                lease_sec = _parse_int(body["lease_sec"], "lease_sec", minimum=1) if "lease_sec" in body else 900
                include_reviews = _parse_bool(body["reviews"], "reviews") if "reviews" in body else False
                manual_claim = _parse_bool(body["manual"], "manual") if "manual" in body else False
                card = self.server.store.claim_next(
                    roles=roles, harness=harness,
                    worker_id=auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default=author),
                    lease_sec=lease_sec, include_reviews=include_reviews,
                    principal=str(ident.get("prefix") or ""),
                    bound_worker_id=auth_guards.get_bound_worker_id(ident), supports_install_v1=installs_mod.parse_supports_install_v1(body, self.headers),
                    manual=manual_claim, session_name=str(body.get("session_name") or ""),
                    token_allowed_roles=rel_mod.token_allowed_roles_for_identity(self.server.store, ident),
                    capabilities=body.get("capabilities"),
                )
                self._send_json(HTTPStatus.OK, {"task": card})
                return

            if path in ("/api/install-runs", "/api/admin-runs", "/api/noc/n15") or (path.startswith("/api/tasks/") and (path.endswith("/install-runs") or path.endswith("/admin-runs"))):
                if handle_install_route(self, "GET", path, qs, None):
                    return
            if path.startswith("/api/tasks/"):
                parts = path.strip("/").split("/")
                if len(parts) == 6 and parts[3] == "comments" and parts[5] == "redact":
                    if not self._require_admin(ident):
                        return
                    task_id = unquote(parts[2])
                    comment_id = _parse_int(unquote(parts[4]), "comment_id", minimum=1)
                    actor = str(ident.get("label") or ident.get("prefix") or ident.get("harness") or "admin")
                    res = self.server.store.redact_comment(
                        task_id,
                        comment_id,
                        actor=actor,
                        reason=str(body.get("reason") or ""),
                        client_ip=self._client_ip(),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return
                if len(parts) == 4:
                    task_id, verb = unquote(parts[2]), parts[3]
                    if verb == "swarm":
                        self._handle_swarm_post(ident, body, author, parent_id=task_id)
                        return
                    detail = self.server.store.get_task_detail(task_id)
                    # Commenting needs read access only; active claimers may work their claimed card.
                    # Approve is governed by _require_human + can_approve_role below.
                    if verb != "approve" and not authorized_for_task_action(ident, detail["task"], verb, resolve_lane=self.server.store.resolve_lane):
                        raise BoardError("Token not authorized for this task's role.", 403)
                    auth_guards.check_task_mutation_binding(ident, detail["task"], verb, body)
                    run_id = _parse_int(body["run_id"], "run_id", minimum=1) if body.get("run_id") not in (None, "") else None

                    if verb == "heartbeat":
                        lease_sec = _parse_int(body["lease_sec"], "lease_sec", minimum=1) if "lease_sec" in body else 900
                        hb_wid = auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default="")
                        hb_sn = body.get("session_name") if "session_name" in body else None
                        res = self.server.store.heartbeat_task(task_id, run_id=run_id, lease_sec=lease_sec, worker_id=hb_wid, session_name=hb_sn)
                    elif verb == "comment":
                        auto_unblk = _parse_bool(body["auto_unblock_on_comment"], "auto_unblock_on_comment") if body.get("auto_unblock_on_comment") is not None else None
                        is_hum_cmt = bool(is_human(ident) or str(ident.get("prefix") or "") == "local-admin")
                        res = self.server.store.add_comment(
                            task_id, author=author, body=str(body.get("body") or ""),
                            is_human_comment=is_hum_cmt, auto_unblock_on_comment=auto_unblk,
                        )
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
                            task_id=task_id, author=author, harness=harness,
                            observation=str(body.get("observation") or ""), conclusion=str(body.get("conclusion") or ""),
                            logic_chain=str(body.get("logic_chain") or ""), caveats=str(body.get("caveats") or ""),
                            verification_method=str(body.get("verification_method") or ""), artifacts=str(body.get("artifacts") or ""),
                            run_id=run_id, principal=str(ident.get("prefix") or ""),
                            deliverables=body.get("deliverables"), next_human_action=str(body.get("next_human_action") or ""),
                            evidence=body.get("evidence"),
                        )
                    elif verb == "review":
                        res = self.server.store.review_task(
                            task_id, reviewer=author, verdict=str(body.get("verdict") or ""),
                            notes=str(body.get("notes") or ""),
                            worker_id=auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default=author),
                            harness=harness, principal=str(ident.get("prefix") or ""),
                            run_id=run_id, reviewed_sha=str(body.get("reviewed_sha") or ""),
                        )
                    elif verb == "complete":
                        res = self.server.store.complete_task(
                            task_id=task_id,
                            author=author,
                            evidence=str(body.get("evidence") or ""),
                            run_id=run_id,
                            deliverables=body.get("deliverables"),
                            next_human_action=str(body.get("next_human_action") or ""),
                        )
                    elif verb == "ship":
                        res = self.server.store.ship_task(
                            task_id=task_id,
                            actor=author,
                            note=str(body.get("note") or ""),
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
                            task_id=task_id, author=author, kind=str(body.get("kind") or "needs_input"),
                            reason=str(body.get("reason") or ""), run_id=run_id,
                            worker_id=auth_guards.assert_bound_worker_id(ident, body.get("worker_id")),
                            log_tail=str(body.get("log_tail") or ""), failure_class=str(body.get("failure_class") or ""),
                            exit_code=_parse_int(body["exit_code"], "exit_code", minimum=0) if body.get("exit_code") not in (None, "") else None,
                        )
                    elif verb == "reroute":
                        res = self.server.store.reroute_task(
                            task_id=task_id, run_id=run_id,
                            target_role=str(body.get("target_role") or body.get("role") or ""),
                            reason=str(body.get("reason") or ""), observation=str(body.get("observation") or ""),
                            author=author, worker_id=auth_guards.assert_bound_worker_id(ident, body.get("worker_id")),
                            harness=harness,
                        )
                    elif verb == "unblock":
                        rel_mod.assert_can_unblock_task(self.server.store, ident, detail["task"])
                        res = self.server.store.unblock_or_requeue(task_id, author=author, note=str(body.get("note") or ""))
                    elif verb == "approve":
                        if not self._require_human(ident, "Approving a card"):
                            return
                        if not can_approve_role(ident, detail["task"]["role"], resolve_lane=self.server.store.resolve_lane):
                            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"This human token is scoped to approver lanes {ident.get('approver_roles')} and cannot approve '{detail['task']['role']}'.", "needs_human_scope": True})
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
                        tgt_st = str(body.get("status") or "done")
                        if tgt_st.strip().lower() == "ready":
                            rel_mod.assert_can_unblock_task(self.server.store, ident, detail["task"])
                        res = self.server.store.unarchive_task(task_id, author=author, target_status=tgt_st, note=str(body.get("note") or ""))
                    else:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown task verb: {verb}"})
                        return
                    self._send_json(HTTPStatus.OK, res)
                    return

            if path == "/api/workers/heartbeat":
                from board import routing as routing_mod
                worker = self.server.store.worker_heartbeat(
                    worker_id=auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default=author),
                    hostname=str(body.get("hostname") or "unknown"),
                    harness=harness,
                    roles=body.get("roles") if isinstance(body.get("roles"), list) else list(ident.get("roles") or ["general"]),
                    fallbacks=body.get("fallbacks") if isinstance(body.get("fallbacks"), list) else [],
                    status=str(body.get("status") or "idle"),
                    current_task_id=body.get("current_task_id"),
                    last_action=str(body.get("last_action") or ""),
                    mem_avail_mb=_parse_int(body["mem_avail_mb"], "mem_avail_mb", minimum=0) if body.get("mem_avail_mb") not in (None, "") else None,
                    version=str(body.get("version") or ""),
                    agent_type=str(body.get("agent_type") or "cli"), is_admin=is_admin,
                    **routing_mod.extract_heartbeat_kwargs(body),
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
                        target_worker_id=worker["id"],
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
                    from board import routing as routing_mod
                    worker = self.server.store.update_worker_config(
                        worker_id=worker_id,
                        paused=paused_val,
                        roles=body.get("roles") if isinstance(body.get("roles"), list) else None,
                        fallbacks=body.get("fallbacks") if isinstance(body.get("fallbacks"), list) else None,
                        **routing_mod.extract_worker_config_kwargs(body),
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
                                if auth_guards.token_matches_worker(tok_rec, worker_id):
                                    update_token(tok_rec["prefix"], roles=merged_roles, path=self.server.tokens_path)
                                    synced_tokens.append(tok_rec["prefix"])
                    self._send_json(HTTPStatus.OK, {"worker": worker, "synced_tokens": synced_tokens})
                    return

            if path == "/api/import/sprint-plan":
                if not self._require_admin(ident):
                    return
                installs_mod.reject_install_request_in_payload(body, "importer")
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

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            if exc.status_code == 403:
                rel_mod.maybe_auto_quarantine_on_http_403(self.server.store, locals().get("ident"), path, str(exc))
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
                if not authorized_for_role(ident, cur_role, resolve_lane=self.server.store.resolve_lane):
                    raise BoardError("Token not authorized for this task's role.", 403)
                body = self._read_json()
                auth_guards.assert_bound_worker_id(ident, body.get("worker_id"))
                author = ident.get("label") or ident.get("harness") or "agent"
                if "role" in body and body["role"] is not None:
                    target_role = str(body["role"]).strip()
                    if not authorized_for_role(ident, target_role, resolve_lane=self.server.store.resolve_lane):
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
                    branch_name=str(body["branch_name"]) if "branch_name" in body and body["branch_name"] is not None else None,
                    workspace=str(body["workspace"]) if "workspace" in body and body["workspace"] is not None else None,
                    remote_ref=str(body["remote_ref"]) if "remote_ref" in body and body["remote_ref"] is not None else None,
                    parent_id=str(body["parent_id"]) if body.get("parent_id") is not None else None,
                    has_parent_id=("parent_id" in body),
                    model_tier=str(body["model_tier"]) if "model_tier" in body and body["model_tier"] is not None else None,
                    thinking_level=str(body["thinking_level"]) if "thinking_level" in body and body["thinking_level"] is not None else None,
                    assigned_harness=str(body["assigned_harness"]) if "assigned_harness" in body and body["assigned_harness"] is not None else None,
                    assigned_worker=str(body["assigned_worker"]) if "assigned_worker" in body and body["assigned_worker"] is not None else None,
                    depends_on=body.get("depends_on"),
                    has_depends_on=("depends_on" in body),
                    author=author,
                    is_human=is_human(ident),
                    **admin_cards_mod.extract_update_task_kwargs(body, ident),
                )
                self._send_json(HTTPStatus.OK, res)
                return
            if (path.startswith("/api/runs/") or (path.startswith("/api/tasks/") and "/runs/" in path)) and handle_session_route(self, "PATCH", path, {}, ident):
                return
            if path.startswith("/api/playbooks") and handle_playbook_route(self, "PATCH", path, {}, ident):
                return
            if not self._require_admin(ident):
                return
            if path.startswith("/api/notifications") and handle_notification_route(self, "PATCH", path, {}, ident):
                return
            if path.startswith("/api/federation") and handle_federation_route(self, "PATCH", path, {}, ident):
                return
            if handle_admin_route(self, "PATCH", path, {}, ident):
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            if exc.status_code == 403:
                rel_mod.maybe_auto_quarantine_on_http_403(self.server.store, locals().get("ident"), path, str(exc))
            self._send_json(exc.status_code, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            ident = self._require_auth(allow_local_ui=True)
            if not ident:
                return
            if self._refuse_advisor_write(ident, path):
                return
            if path.startswith("/api/playbooks") and handle_playbook_route(self, "DELETE", path, {}, ident):
                return
            if not self._require_admin(ident):
                return
            parts = path.strip("/").split("/")
            if rel_mod.handle_reliability_route(self, "DELETE", path, {}, ident):
                return
            if handle_admin_route(self, "DELETE", path, {}, ident):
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
            if path.startswith("/api/notifications") and handle_notification_route(self, "DELETE", path, {}, ident):
                return
            if path.startswith("/api/federation") and handle_federation_route(self, "DELETE", path, {}, ident):
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        except BoardError as exc:
            if exc.status_code == 403:
                rel_mod.maybe_auto_quarantine_on_http_403(self.server.store, locals().get("ident"), path, str(exc))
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
