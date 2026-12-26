"""board/onboarding_routes.py — REST handlers for onboarding wizard & demo cleanup (stdlib only)."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any, Dict, List

from board.onboarding import build_onboarding_plan, clear_demo_or_setup, get_onboarding_catalog
from board.store import BoardError


def handle_onboarding_route(
    handler: Any,
    method: str,
    path: str,
    qs: Dict[str, List[str]],
    ident: Dict[str, Any],
    author: str = "admin",
) -> bool:
    """Handle /api/onboarding/* and /api/demo/clear routes. Returns True if matched."""
    if path not in ("/api/onboarding/catalog", "/api/onboarding/apply", "/api/demo/clear"):
        return False

    from board.server import _parse_bool

    store = handler.server.store
    public_url = getattr(handler.server, "public_url", "") or ""

    if path == "/api/onboarding/catalog" and method == "GET":
        handler._send_json(HTTPStatus.OK, get_onboarding_catalog(store, public_url=public_url))
        return True

    if path == "/api/onboarding/apply" and method == "POST":
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        if not isinstance(body, dict):
            raise BoardError("Request body must be a JSON object.", 400)
        res = build_onboarding_plan(store, body, public_url=public_url)
        handler._send_json(HTTPStatus.CREATED, res)
        return True

    if path == "/api/demo/clear" and method == "POST":
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        if not isinstance(body, dict):
            raise BoardError("Request body must be a JSON object.", 400)
        scope = str(body.get("scope") or "demo").strip().lower()
        include_open = _parse_bool(body["include_open"], "include_open") if "include_open" in body else False
        res = clear_demo_or_setup(store, scope=scope, include_open=include_open, author=author)
        handler._send_json(HTTPStatus.OK, res)
        return True

    return False
