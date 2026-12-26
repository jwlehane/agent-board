#!/usr/bin/env python3
"""board/updater.py — Passive, 24h-cached GitHub update checker with release notes (stdlib only).

Queries GitHub Releases (falling back to tags) with a short timeout, caches the
result (including release title and notes) for 24 hours under
XDG_STATE_HOME/agent-board/update_check.json, detects the local install mode,
respects AGENT_BOARD_NO_UPDATE_CHECK=1, and always fails open when offline.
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
MAX_NOTES_LEN = 2500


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


def detect_install_mode() -> Dict[str, str]:
    """Detect how this instance was installed and return the best 1-line update command."""
    override = os.environ.get("AGENT_BOARD_INSTALL_MODE", "").strip().lower()
    if override == "docker" or (not override and Path("/.dockerenv").exists()):
        return {
            "mode": "docker",
            "label": "Docker Compose",
            "command": "docker compose pull && docker compose up -d",
        }
    if override == "desk" or (
        not override
        and (
            os.environ.get("AGENT_BOARD_PROFILE", "").strip().lower() == "desk"
            or Path("/etc/agent-board/desk.env").is_file()
        )
    ):
        return {
            "mode": "desk",
            "label": "Desk Server Install",
            "command": "git pull --ff-only && sudo bash install.sh --profile desk",
        }
    repo_root = Path(__file__).resolve().parent.parent
    if override == "pipx" or (not override and not (repo_root / ".git").exists()):
        return {
            "mode": "pipx",
            "label": "Packaged CLI (pipx / tarball)",
            "command": "pipx upgrade agent-board",
        }
    return {
        "mode": "git",
        "label": "Git Checkout",
        "command": "agent-board update --tagged",
    }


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


def _trim_notes(raw: Any) -> str:
    text = str(raw or "").strip()
    if len(text) <= MAX_NOTES_LEN:
        return text
    return text[:MAX_NOTES_LEN].rstrip() + "\n\n…"


def _fetch_latest_from_github(repo: str) -> Optional[Dict[str, str]]:
    """Return latest release dict from GitHub releases or tags, or None on error."""
    releases_url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        data = _fetch_json(releases_url)
        if isinstance(data, dict) and data.get("tag_name"):
            tag = str(data["tag_name"]).strip()
            latest = tag.lstrip("vV")
            fallback = f"https://github.com/{repo}/releases/tag/{tag}"
            url = _safe_http_url(str(data.get("html_url") or "")) or fallback
            return {
                "latest": latest,
                "url": url,
                "release_name": str(data.get("name") or f"v{latest}").strip()[:160],
                "notes": _trim_notes(data.get("body")),
            }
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
            return {
                "latest": latest,
                "url": f"https://github.com/{repo}/releases/tag/{tag}",
                "release_name": tag,
                "notes": "",
            }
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
    install = detect_install_mode()
    if os.environ.get("AGENT_BOARD_NO_UPDATE_CHECK", "").strip().lower() in ("1", "true", "yes"):
        return {
            "checked": False,
            "update_available": False,
            "disabled": True,
            "current": current_version,
            "install_mode": install["mode"],
            "install_label": install["label"],
            "update_command": install["command"],
        }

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
                    "release_name": str(cached.get("release_name") or ""),
                    "notes": _trim_notes(cached.get("notes")),
                    "install_mode": install["mode"],
                    "install_label": install["label"],
                    "update_command": install["command"],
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
            "release_name": "",
            "notes": "",
            "install_mode": install["mode"],
            "install_label": install["label"],
            "update_command": install["command"],
        }
    else:
        update_avail = parse_semver(fetched["latest"]) > parse_semver(current_version)
        result = {
            "checked": True,
            "current": current_version,
            "latest": fetched["latest"],
            "update_available": update_avail,
            "url": fetched["url"],
            "release_name": fetched["release_name"],
            "notes": fetched["notes"],
            "install_mode": install["mode"],
            "install_label": install["label"],
            "update_command": install["command"],
        }

    try:
        cdir.mkdir(parents=True, exist_ok=True)
        cache_payload = {
            "repo": repo,
            "checked_at": now,
            "checked": result["checked"],
            "latest": result["latest"],
            "url": result["url"],
            "release_name": result["release_name"],
            "notes": result["notes"],
        }
        cache_file.write_text(json.dumps(cache_payload, indent=2), encoding="utf-8")
    except OSError:
        pass

    return result
