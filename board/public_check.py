"""Check a board's public address from outside, the way a hosted assistant reaches it.

``agent-board public-check https://board.example.com`` asks the public address,
not the local port, so a request goes out through DNS and the tunnel (Cloudflare
Tunnel, Tailscale Funnel or a reverse proxy) and back. It checks, in order:

1. the address is HTTPS and not a local address (hosted assistants need both),
2. DNS has a record for it,
3. the board answers ``/health`` through it (a down tunnel fails here),
4. ``/.well-known/oauth-protected-resource`` names this address, so OAuth
   clients such as Claude on the web are sent back to it,
5. ``/api/me`` without a token is refused, so the public address never signs a
   visitor in as the loopback local admin, and
6. ``/mcp`` without a token is refused with a ``WWW-Authenticate`` header that
   points at this address's metadata, which is how a hosted MCP client starts
   OAuth.

Each check says what to do when it fails. Stdlib only.
"""

from __future__ import annotations

import ipaddress
import json
import socket
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener

DEFAULT_TIMEOUT = 10.0

Check = Dict[str, Any]  # {"name", "ok", "detail"}


def _result(name: str, ok: Optional[bool], detail: str) -> Check:
    return {"name": name, "ok": ok, "detail": detail}


def _is_local_host(host: str) -> bool:
    if host in ("localhost",) or host.endswith(".localhost") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified


def _fetch(opener: Any, method: str, url: str, body: Optional[bytes], timeout: float) -> Tuple[int, Dict[str, str], bytes]:
    headers = {"Accept": "application/json", "User-Agent": "agent-board-public-check"}
    if body is not None:
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json, text/event-stream"
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, exc.read() or b""


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _unreachable_reason(status: Optional[int], err: str, base: str) -> str:
    if status == 530:
        return ("Cloudflare has no running tunnel for this address (HTTP 530). Start it: "
                "bash scripts/tunnel.sh run, or check: systemctl status agent-board-tunnel")
    if status in (502, 503, 504):
        return (f"The tunnel answered but could not reach the board (HTTP {status}). Is the board running, "
                "and does the tunnel point at its port?")
    if status is not None:
        return f"{base}/health answered HTTP {status}, not the board's health check. Does the tunnel point at the board?"
    return f"Could not reach {base} ({err}). Is the tunnel running?"


def run_checks(url: str, timeout: float = DEFAULT_TIMEOUT, allow_http: bool = False) -> List[Check]:
    """Run every check against ``url``. Later checks are skipped once one makes them pointless."""
    base = (url or "").strip().rstrip("/")
    results: List[Check] = []
    parsed = urlparse(base)
    host = parsed.hostname or ""
    if parsed.scheme not in ("http", "https") or not host or parsed.path not in ("", "/"):
        results.append(_result("address", False, f"'{url}' is not a site address like https://board.example.com."))
        return results
    if parsed.scheme != "https" and not allow_http:
        results.append(_result("address", False, "Hosted assistants need HTTPS. Use the https:// address of the tunnel."))
        return results
    if _is_local_host(host) and not allow_http:
        results.append(_result("address", False,
                               f"{host} is a local address, so this would not test the way in from outside. "
                               "Give the public address."))
        return results
    results.append(_result("address", True, base))

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80),
                                   type=socket.SOCK_STREAM)
        addrs = sorted({i[4][0] for i in infos})
        results.append(_result("dns", True, "resolves to " + ", ".join(addrs[:3])))
    except OSError as exc:
        results.append(_result("dns", False,
                               f"DNS has no record for {host} ({exc}). Run: bash scripts/tunnel.sh setup --hostname {host}"))
        return results

    # Talk to a loopback test address directly; follow the environment's proxy settings otherwise.
    opener = build_opener(ProxyHandler({})) if _is_local_host(host) else build_opener()

    try:
        status, _h, raw = _fetch(opener, "GET", f"{base}/health", None, timeout)
        err = ""
    except (URLError, OSError) as exc:
        status, raw, err = None, b"", str(getattr(exc, "reason", exc))
    health = _json(raw) if status == 200 else None
    if status == 200 and not (isinstance(health, dict) and health.get("service") == "agent-board"):
        results.append(_result("reachable", False,
                               f"{base}/health answered, but not as agent-board. Does the tunnel point at the board's port?"))
        return results
    if not (status == 200 and isinstance(health, dict)):
        results.append(_result("reachable", False, _unreachable_reason(status, err, base)))
        return results
    version = health.get("version") or "?"
    results.append(_result("reachable", True, f"agent-board {version} answered through {base}"))

    status, _h, raw = _fetch(opener, "GET", f"{base}/.well-known/oauth-protected-resource", None, timeout)
    meta = _json(raw) if status == 200 else None
    want = f"{base}/mcp"
    if not isinstance(meta, dict):
        results.append(_result("oauth metadata", False,
                               f"/.well-known/oauth-protected-resource answered HTTP {status}, not JSON metadata."))
    elif meta.get("resource") != want or base not in (meta.get("authorization_servers") or []):
        said = str(meta.get("resource") or "nothing").removesuffix("/mcp")
        results.append(_result(
            "oauth metadata", False,
            f"The board says its address is {said}, not {base}, so OAuth clients would be sent to the wrong place. "
            f"Set AGENT_BOARD_PUBLIC_URL={base} (or re-run the installer with --public-url {base}) and restart the board."))
    else:
        results.append(_result("oauth metadata", True, f"names {want}"))

    status, _h, raw = _fetch(opener, "GET", f"{base}/api/me", None, timeout)
    if status == 401:
        results.append(_result("token required", True, "a visitor without a token is refused (401)"))
    elif status == 200:
        results.append(_result(
            "token required", False,
            "The public address signs a visitor without a token in as the local admin. The tunnel is not marking "
            "requests as forwarded (X-Forwarded-For). Stop the tunnel now, or start the board with --no-local-admin."))
    else:
        results.append(_result("token required", False, f"/api/me without a token answered HTTP {status}, expected 401."))

    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                       "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "agent-board-public-check", "version": "1"}}}).encode()
    status, headers, _raw = _fetch(opener, "POST", f"{base}/mcp", init, timeout)
    challenge = headers.get("www-authenticate", "")
    want_meta = f'resource_metadata="{base}/.well-known/oauth-protected-resource"'
    if status != 401:
        results.append(_result("mcp sign-in", False, f"/mcp without a token answered HTTP {status}, expected 401."))
    elif want_meta not in challenge:
        results.append(_result(
            "mcp sign-in", False,
            f"/mcp asks for a token but points clients at '{challenge or 'nothing'}', not {base}. "
            f"Set AGENT_BOARD_PUBLIC_URL={base} and restart the board."))
    else:
        results.append(_result("mcp sign-in", True, "/mcp asks for a token and points OAuth clients here"))
    return results


def passed(results: List[Check]) -> bool:
    return bool(results) and all(r["ok"] for r in results)


def format_results(url: str, results: List[Check]) -> str:
    lines = [f"Checking {url} from outside:"]
    names = ["address", "dns", "reachable", "oauth metadata", "token required", "mcp sign-in"]
    seen = {r["name"] for r in results}
    for r in results:
        mark = "OK  " if r["ok"] else "FAIL"
        lines.append(f"  {mark}  {r['name']:<15} {r['detail']}")
    for name in names:
        if name not in seen:
            lines.append(f"  --    {name:<15} not checked (fix the failure above first)")
    lines.append("All checks passed." if passed(results) else "Not ready: fix the FAIL lines above.")
    return "\n".join(lines)
