#!/usr/bin/env python3
"""board/updater.py — Passive, 24h-cached GitHub update checker (stdlib only).

Queries GitHub Releases (falling back to tags) with a short timeout, caches the
result for 24 hours under XDG_STATE_HOME/agent-board/update_check.json, respects
AGENT_BOARD_NO_UPDATE_CHECK=1, and always fails open when offline or rate-limited.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-06T19:30:00Z
- Origin Host: workstation
- Conversation ID: cd041b02-28d5-4ef1-8984-958155fb0fb4
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

CACHE_TTL_SEC = 86400  # 24 hours
DEFAULT_REPO = "jwlehane/agent-board"
HTTP_TIMEOUT_SEC = 3


def parse_semver(v: str) -> Tuple[int, ...]:
    """Parse a semantic version string (e.g. 'v0.2.1' or '1.0.0-rc1') into an int tuple."""
    raw = (v or "").strip()
    if raw[:1] in ("v", "V"):
        raw = raw[1:]
    core = re.split(r"[-+]", raw, maxsplit=1)[0]
    parts = []
    for piece in core.split("."):
        m = re.match(r"^(\d+)", piece.strip())
        if m:
            parts.append(int(m.group(1)))
    return tuple(parts) if parts else (0,)


def _default_cache_dir() -> Path:
    xdg_state = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg_state) if xdg_state else (Path.home() / ".local/state")
    return base / "agent-board"


def _fetch_json(url: str, timeout: int = HTTP_TIMEOUT_SEC) -> Any:
    req = Request(
        url,
        headers={
            "User-Agent": "agent-board",
            "Accept": "application/vnd.github+json",
        },
        method="GET",
    )
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _safe_http_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return raw
    return ""


def _fetch_latest_from_github(repo: str) -> Optional[Tuple[str, str]]:
    """Return (latest_version, html_url) from GitHub releases or tags, or None on error."""
    releases_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        data = _fetch_json(releases_url)
        if isinstance(data, dict) and data.get("tag_name"):
            tag = str(data["tag_name"]).strip()
            latest = tag.lstrip("vV")
            fallback = f"https://github.com/{repo}/releases/tag/{tag}"
            url = _safe_http_url(str(data.get("html_url") or "")) or fallback
            return latest, url
    except HTTPError as exc:
        if exc.code != 404:
            return None
    except (URLError, TimeoutError, OSError, ValueError):
        return None

    tags_url = f"https://api.github.com/repos/{repo}/tags?per_page=1"
    try:
        tags = _fetch_json(tags_url)
        if isinstance(tags, list) and tags and isinstance(tags[0], dict) and tags[0].get("name"):
            tag = str(tags[0]["name"]).strip()
            latest = tag.lstrip("vV")
            url = f"https://github.com/{repo}/releases/tag/{tag}"
            return latest, url
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def check_for_update(
    current_version: str,
    cache_dir: Optional[Path] = None,
    repo: str = DEFAULT_REPO,
    force: bool = False,
) -> Dict[str, Any]:
    """Check GitHub for a newer agent-board release using a 24-hour local cache."""
    if os.environ.get("AGENT_BOARD_NO_UPDATE_CHECK", "").strip().lower() in ("1", "true", "yes"):
        return {"checked": False, "update_available": False, "disabled": True}

    cdir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
    cache_file = cdir / "update_check.json"
    now = int(time.time())

    if not force and cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("repo") == repo
                and (now - int(cached.get("checked_at", 0))) < CACHE_TTL_SEC
            ):
                latest = cached.get("latest")
                checked = bool(cached.get("checked", False))
                url = _safe_http_url(str(cached.get("url") or ""))
                update_avail = bool(checked and latest and parse_semver(str(latest)) > parse_semver(current_version))
                return {
                    "checked": checked,
                    "current": current_version,
                    "latest": latest,
                    "update_available": update_avail,
                    "url": url,
                }
        except (OSError, ValueError, TypeError):
            pass

    fetched = _fetch_latest_from_github(repo)
    if fetched is None:
        result = {
            "checked": False,
            "current": current_version,
            "latest": None,
            "update_available": False,
            "url": "",
        }
    else:
        latest_ver, html_url = fetched
        update_avail = parse_semver(latest_ver) > parse_semver(current_version)
        result = {
            "checked": True,
            "current": current_version,
            "latest": latest_ver,
            "update_available": update_avail,
            "url": html_url,
        }

    try:
        cdir.mkdir(parents=True, exist_ok=True)
        cache_payload = {
            "repo": repo,
            "checked_at": now,
            "checked": result["checked"],
            "latest": result["latest"],
            "url": result["url"],
        }
        cache_file.write_text(json.dumps(cache_payload, indent=2), encoding="utf-8")
    except OSError:
        pass

    return result
