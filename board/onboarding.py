"""board/onboarding.py — Account-first setup wizard, BYOK presets & demo cleanup (stdlib only)."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from board.store import BoardError, BoardStore

DEMO_CREATED_BY: Tuple[str, ...] = ("business-demo", "demo-seed")
SETUP_CREATED_BY = "setup-wizard"
DEMO_WORKER_IDS: Tuple[str, ...] = (
    "office-claude",
    "books-claude",
    "yard-codex",
    "laptop-claude",
    "devbox-agy",
)
CLOUD_HARNESSES = {"claude-duet", "codex-web", "dot", "instinct", "grokbot", "devin", "copilot-cloud"}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

from board.onboarding_catalog import ACCOUNT_CATALOG, BYOK_PROVIDERS, STYLE_PRESETS

_ACCOUNT_INDEX: Dict[str, Dict[str, Any]] = {
    acct["id"]: {**acct, "provider": group["provider"], "provider_name": group["name"]}
    for group in ACCOUNT_CATALOG
    for acct in group["accounts"]
}
_STYLE_INDEX: Dict[str, Dict[str, Any]] = {s["id"]: s for s in STYLE_PRESETS}


def _clean_slug_list(raw: Any, fallback: Optional[List[str]] = None) -> List[str]:
    if not isinstance(raw, list):
        return list(fallback or [])
    out: List[str] = []
    for item in raw:
        s = str(item or "").strip().lower()
        if s == "*" and "*" not in out:
            out.append("*")
        elif s and _SLUG_RE.match(s) and s not in out:
            out.append(s)
    return out or list(fallback or [])


def _pick_default_roles(role_hint: List[str], selected_lanes: List[str], is_lead: bool) -> List[str]:
    if is_lead or "*" in role_hint:
        return ["*"]
    matched = [r for r in role_hint if r in selected_lanes]
    if matched:
        return matched
    return [selected_lanes[0]] if selected_lanes else ["general"]


def get_onboarding_catalog(store: BoardStore, public_url: str = "") -> Dict[str, Any]:
    """Return onboarding presets, BYOK provider templates, and demo/setup board state."""
    clean_url = (public_url or "").strip().rstrip("/")
    conn = store._connect()
    try:
        demo_ph = ",".join("?" for _ in DEMO_CREATED_BY)
        demo_count = int(
            conn.execute(f"SELECT COUNT(*) FROM tasks WHERE created_by IN ({demo_ph})", DEMO_CREATED_BY).fetchone()[0]
        )
        setup_rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks WHERE created_by=? GROUP BY status",
            (SETUP_CREATED_BY,),
        ).fetchall()
    finally:
        conn.close()
    setup_open = sum(int(r["n"]) for r in setup_rows if r["status"] not in ("done", "archived"))
    setup_done = sum(int(r["n"]) for r in setup_rows if r["status"] == "done")
    return {
        "style_presets": STYLE_PRESETS,
        "account_catalog": ACCOUNT_CATALOG,
        "byok_providers": BYOK_PROVIDERS,
        "is_https": clean_url.startswith("https://"),
        "public_url": clean_url,
        "demo_present": demo_count > 0,
        "demo_count": demo_count,
        "setup_present": (setup_open + setup_done) > 0,
        "setup_open_count": setup_open,
        "setup_done_count": setup_done,
    }


def resolve_accounts_to_tools(account_ids: List[str], selected_lanes: List[str]) -> Dict[str, Any]:
    """Map selected account IDs into deduplicated tool recommendations + BYOK suggestion."""
    seen: Dict[str, Dict[str, Any]] = {}
    suggest_byok = False
    suggested_byok_provider = "openrouter"
    for raw_id in account_ids or []:
        acct = _ACCOUNT_INDEX.get(str(raw_id or "").strip().lower())
        if not acct:
            continue
        if acct.get("suggest_byok"):
            suggest_byok = True
            if acct["id"] == "deepseek_api":
                suggested_byok_provider = "deepseek"
            elif acct["id"] == "ollama_local" and suggested_byok_provider == "openrouter":
                suggested_byok_provider = "ollama"
        for tool in acct.get("tools") or []:
            if tool.get("optional"):
                continue
            hid = tool["harness"]
            if hid in seen:
                continue
            is_lead = bool(tool.get("is_lead"))
            seen[hid] = {
                "harness": hid,
                "label": tool["label"],
                "is_lead": is_lead,
                "roles": _pick_default_roles(list(tool.get("role_hint") or []), selected_lanes, is_lead),
                "reason": tool.get("reason") or "",
                "source_account": acct["label"],
            }
    tools = sorted(seen.values(), key=lambda t: (0 if t["is_lead"] else 1, t["harness"]))
    return {"tools": tools, "suggest_byok": suggest_byok, "byok_provider": suggested_byok_provider}


def _tool_setup_body(harness: str, label: str, roles: List[str], is_lead: bool, reason: str, is_https: bool) -> str:
    roles_csv = ",".join(roles) if roles else "general"
    role_text = "all departments/lanes (`*`)" if "*" in roles else ", ".join(f"`{r}`" for r in roles)
    lead_note = (
        "\n\n**Lead Assistant role:** Scoped to all lanes so it can plan, triage, and coordinate—while still never able to approve your human `gate` cards."
        if is_lead else ""
    )
    if harness == "agy-headless":
        steps = (
            "Your paid Google AI Pro/Ultra plan includes **Antigravity** (`agy-headless`), which runs quietly in the background without opening a browser.\n\n"
            "1. Click **Open Connect Agent** below to issue a scoped token for `" + label + "`.\n"
            "2. Run the generated `worker-install.sh` command on your Linux/VM machine (or generate a Join Code).\n"
            "3. Confirm it checks in on the **Workers** tab.\n\n"
            "*Interactive companions (Antigravity CLI v1.6.1+ / v1.6.2+):*\n"
            "- **Browser diff review:** `agy --hub` (`http://localhost:4400`, or remote via `ssh -L 4400:localhost:4400 <host>` / `--remote-control`) with local `agent-board-mcp`.\n"
            "- **Terminal cockpit:** `agy agentview --needs-you` (backed by `agy server` so active turns survive SSH drops; use `--remote-agent` for cloud runs)."
        )
    elif harness == "agy-ide":
        steps = (
            f"Connect **{label}** (`agy-ide`) privately over local stdio `agent-board-mcp` to use Antigravity interactively across desktop, browser, or SSH.\n\n"
            "1. Click **Open Connect Agent** below to issue a scoped token and copy the `agent-board-mcp` JSON.\n"
            "2. Add it to your Antigravity MCP config.\n"
            "3. Launch whichever mode fits:\n"
            "   - **Browser workspace (headless Linux/WSL):** `agy --hub` (local `http://localhost:4400`, or remote via `ssh -L 4400:localhost:4400 <host>` / `--remote-control`).\n"
            "   - **Persistent terminal cockpit:** `agy agentview --needs-you` (backed by `agy server`; survives `/detach` and SSH drops; `--remote-agent` monitors cloud runs)."
        )
    elif harness == "instinct":
        https_note = "" if is_https else " *(Complete the HTTPS setup card first.)*"
        steps = (
            f"Connect **{label}** (`instinct`) over HTTPS `/mcp`{https_note}. Custom MCP settings vary by Instinct account tier:\n\n"
            "1. Click **Open Connect Agent** below to issue a **scoped non-human Bearer token** (never an Owner Approver key).\n"
            "2. Check **Connected Apps / Integrations** in Instinct for a custom MCP URL field and paste your HTTPS `/mcp` URL.\n"
            "3. If your tier does not show a manual URL box, prompt Instinct directly with your HTTPS `/mcp` URL and scoped Bearer header."
        )
    elif harness in CLOUD_HARNESSES:
        https_note = "" if is_https else " *(Complete the HTTPS setup card first.)*"
        steps = (
            f"Connect **{label}** (`{harness}`) over HTTPS `/mcp`{https_note}.\n\n"
            "1. Click **Open Connect Agent** below to create its scoped token.\n"
            "2. Copy the `/mcp` connector URL shown and paste it into the assistant's connector settings.\n"
            "3. Complete OAuth sign-in or paste the Bearer token."
        )
    else:
        steps = (
            f"Connect **{label}** (`{harness}`) so it can pick up tasks for {role_text}.\n\n"
            "1. Click **Open Connect Agent** below to issue a scoped token.\n"
            "2. Run the generated install command or paste the MCP JSON into your tool.\n"
            "3. Confirm it appears on the **Workers** tab."
        )
    extra = f"\n\n*{reason}*" if reason else ""
    directive = (
        f"setup:connect:{quote(harness, safe='')}:label={quote(label, safe='')}&roles={quote(roles_csv, safe=',')}"
        + ("&lead=1" if is_lead else "")
    )
    return f"{steps}{lead_note}{extra}\n\n> Setup action: `{directive}`"


def build_onboarding_plan(store: BoardStore, payload: Dict[str, Any], public_url: str = "") -> Dict[str, Any]:
    """Create chosen lanes and dependency-chained actionable setup cards on the board."""
    mode = str(payload.get("mode") or "guided").strip().lower()
    if mode not in ("guided", "technical"):
        raise BoardError("Invalid mode (use 'guided' or 'technical').", 400)
    style_id = str(payload.get("style") or "business").strip().lower()
    style = _STYLE_INDEX.get(style_id, STYLE_PRESETS[0])
    style_lane_map = {ln["name"]: ln for ln in style["lanes"]}

    raw_lanes = payload.get("lanes")
    selected_lanes: List[Dict[str, Any]] = []
    if isinstance(raw_lanes, list) and raw_lanes:
        for item in raw_lanes:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip().lower()
                if not name or not _SLUG_RE.match(name):
                    continue
                base = style_lane_map.get(name, {})
                selected_lanes.append({
                    "name": name,
                    "display_name": str(item.get("display_name") or base.get("display_name") or name.title()).strip(),
                    "default_tier": str(item.get("default_tier") or base.get("default_tier") or "notify").strip().lower(),
                    "description": str(item.get("description") or base.get("description") or "").strip(),
                })
            else:
                name = str(item or "").strip().lower()
                if name and _SLUG_RE.match(name):
                    base = style_lane_map.get(name, {})
                    selected_lanes.append({
                        "name": name,
                        "display_name": str(base.get("display_name") or name.title()),
                        "default_tier": str(base.get("default_tier") or "notify"),
                        "description": str(base.get("description") or ""),
                    })
    else:
        selected_lanes = [dict(ln) for ln in style["lanes"]]

    lane_names = [ln["name"] for ln in selected_lanes] or ["general"]
    first_lane = lane_names[0]
    lanes_created: List[str] = []
    for ln in selected_lanes:
        if store.get_lane(ln["name"]) is None:
            tier = ln["default_tier"] if ln["default_tier"] in ("silent", "notify", "pair", "review", "gate") else "notify"
            store.create_lane(
                ln["name"],
                display_name=ln["display_name"],
                description=ln["description"],
                default_tier=tier,
            )
            lanes_created.append(ln["name"])

    account_ids = [str(a).strip().lower() for a in (payload.get("accounts") or []) if str(a).strip()]
    resolved = resolve_accounts_to_tools(account_ids, lane_names)
    tools: List[Dict[str, Any]] = []
    raw_tools = payload.get("tools")
    if isinstance(raw_tools, list) and raw_tools:
        for rt in raw_tools:
            if not isinstance(rt, dict):
                continue
            hid = str(rt.get("harness") or "").strip().lower()
            if not hid or not _SLUG_RE.match(hid):
                continue
            is_lead = bool(rt.get("is_lead"))
            roles = ["*"] if is_lead else _clean_slug_list(rt.get("roles"), [first_lane])
            raw_lbl = str(rt.get("label") or f"{hid}-worker").strip()[:64]
            tools.append({
                "harness": hid,
                "label": raw_lbl or f"{hid}-worker",
                "is_lead": is_lead,
                "roles": roles,
                "reason": str(rt.get("reason") or "").strip(),
            })
        tools.sort(key=lambda t: (0 if t["is_lead"] else 1, t["harness"]))
    else:
        tools = resolved["tools"]

    include_approver = bool(payload.get("include_approver", True))
    include_notifications = bool(payload.get("include_notifications", True))
    include_byok = bool(payload.get("include_byok", resolved["suggest_byok"]))
    byok_provider = str(payload.get("byok_provider") or resolved["byok_provider"] or "openrouter").strip().lower()
    is_https = (public_url or "").strip().lower().startswith("https://")
    needs_https = (not is_https) and any(t["harness"] in CLOUD_HARNESSES for t in tools)

    created_tasks: List[Dict[str, Any]] = []
    setup_ids: List[str] = []

    def _add(title: str, body: str, role: str, tier: str, prio: int, depends_on: Optional[List[str]] = None) -> Dict[str, Any]:
        target_role = role if role in lane_names else first_lane
        t = store.create_task(
            title=title,
            body=body,
            role=target_role,
            tier=tier,
            priority=prio,
            created_by=SETUP_CREATED_BY,
            depends_on=depends_on,
        )
        created_tasks.append(t)
        return t

    if include_approver:
        t = _add(
            "Claim your Owner Approve key",
            "This board separates **who does the work** from **who approves important work**. "
            "Agents can never approve their own `gate` cards.\n\n"
            "1. Click **Create My Owner Approve Link** below.\n"
            "2. Open the one-time link on your phone or browser and save the token in your password manager.\n"
            "3. Come back here and tap **Approve** to try your first approval."
            "\n\n> Setup action: `setup:invite`",
            first_lane,
            "gate",
            5,
        )
        setup_ids.append(t["id"])

    if needs_https:
        t = _add(
            "Turn on secure web access (HTTPS) for phone & web assistants",
            "Hosted assistants like **Claude Duet**, **ChatGPT Web**, **Dot**, and **Grok Bot** need a public `https://` address to reach `/mcp`.\n\n"
            "1. Click **Open HTTPS & Tunnel Setup** below.\n"
            "2. Run `bash scripts/tunnel.sh setup --hostname board.yourdomain.com` (zero open router ports).\n"
            "3. Verify with `agent-board public-check https://board.yourdomain.com`."
            "\n\n> Setup action: `setup:https`",
            "ops" if "ops" in lane_names else ("tech" if "tech" in lane_names else first_lane),
            "notify",
            5,
        )
        setup_ids.append(t["id"])

    for tool in tools:
        title = (
            f"Connect Lead Assistant: {tool['label']} ({tool['harness']})"
            if tool["is_lead"]
            else f"Connect {tool['label']} ({tool['harness']})"
        )
        body = _tool_setup_body(tool["harness"], tool["label"], tool["roles"], tool["is_lead"], tool["reason"], is_https)
        card_lane = first_lane if "*" in tool["roles"] else tool["roles"][0]
        t = _add(title, body, card_lane, "notify", 4 if tool["is_lead"] else 3)
        setup_ids.append(t["id"])

    if include_byok:
        t = _add(
            f"Configure BYOK / OpenRouter worker ({byok_provider})",
            "Set up a pay-as-you-go or local model worker via `opencode` or `aider` using `~/.config/agent-board/secrets.env` (`chmod 600`). "
            "Never paste API keys into board comments.\n\n"
            "Click **Open BYOK Configurator** below to copy your ready-made config and tier model mappings."
            f"\n\n> Setup action: `setup:byok:provider={quote(byok_provider, safe='')}`",
            "tech" if "tech" in lane_names else ("backend" if "backend" in lane_names else first_lane),
            "notify",
            3,
        )
        setup_ids.append(t["id"])

    if include_notifications:
        t = _add(
            "Turn on phone alerts & install the mobile app",
            "Get pinged on Telegram, Slack, Discord, or ntfy whenever a card waits for your approval or needs an answer—and add Agent Board to your phone's home screen.\n\n"
            "Click **Open Phone Alerts Setup** below to add a channel."
            "\n\n> Setup action: `setup:notifications`",
            first_lane,
            "notify",
            2,
        )
        setup_ids.append(t["id"])

    _add(
        "Run your first real task (Draft \u2192 Peer Review)",
        "All earlier setup cards are ready! Launch the **1st Handoff** playbook: pick something real you want drafted, "
        "let Helper A write the first draft, let Helper B review and sharpen it with feedback, and approve the finished result in **Focus**.\n\n"
        "Tip: click **Archive Setup Cards** in the banner above once you are ready for a clean board."
        "\n\n> Setup action: `setup:playbook:first-handoff`",
        first_lane,
        "notify",
        2,
        depends_on=setup_ids if setup_ids else None,
    )

    return {
        "ok": True,
        "mode": mode,
        "style": style["id"],
        "lanes_created": lanes_created,
        "tasks": created_tasks,
        "created_count": len(created_tasks),
        "needs_https": needs_https,
    }


def clear_demo_or_setup(
    store: BoardStore,
    scope: str = "demo",
    include_open: bool = False,
    author: str = "admin",
) -> Dict[str, Any]:
    """Safely remove demo data or archive setup-wizard cards without touching real user work."""
    clean_scope = (scope or "demo").strip().lower()
    if clean_scope not in ("demo", "setup"):
        raise BoardError("Invalid scope (use 'demo' or 'setup').", 400)

    if clean_scope == "demo":
        with store._lock:
            conn = store._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                ph = ",".join("?" for _ in DEMO_CREATED_BY)
                ids = [
                    str(r["id"])
                    for r in conn.execute(f"SELECT id FROM tasks WHERE created_by IN ({ph})", DEMO_CREATED_BY).fetchall()
                ]
                if ids:
                    tph = ",".join("?" for _ in ids)
                    for tbl in ("comments", "runs", "handoffs", "dead_ends", "events"):
                        conn.execute(f"DELETE FROM {tbl} WHERE task_id IN ({tph})", ids)
                    conn.execute(
                        f"DELETE FROM task_dependencies WHERE task_id IN ({tph}) OR depends_on_id IN ({tph})",
                        ids + ids,
                    )
                    conn.execute(f"DELETE FROM tasks WHERE id IN ({tph})", ids)
                wph = ",".join("?" for _ in DEMO_WORKER_IDS)
                cur_w = conn.execute(f"DELETE FROM workers WHERE id IN ({wph})", DEMO_WORKER_IDS)
                removed_workers = int(cur_w.rowcount or 0)
                used_lanes = {
                    str(r["role"]).strip().lower()
                    for r in conn.execute("SELECT DISTINCT lower(role) AS role FROM tasks WHERE role IS NOT NULL").fetchall()
                    if str(r["role"]).strip()
                }
                for wr in conn.execute("SELECT roles_json, fallbacks_json FROM workers").fetchall():
                    for col in ("roles_json", "fallbacks_json"):
                        try:
                            vals = json.loads(wr[col] or "[]")
                            if isinstance(vals, list):
                                used_lanes.update(str(v).strip().lower() for v in vals if str(v).strip())
                        except ValueError:
                            pass
                used_lanes.add("general")
                removed_lanes: List[str] = []
                for lr in conn.execute("SELECT name FROM lanes").fetchall():
                    lname = str(lr["name"]).strip().lower()
                    if lname and lname not in used_lanes and "*" not in used_lanes:
                        conn.execute("DELETE FROM lanes WHERE lower(name)=?", (lname,))
                        removed_lanes.append(lname)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {
            "ok": True,
            "scope": "demo",
            "removed_tasks": len(ids),
            "removed_workers": removed_workers,
            "removed_lanes": removed_lanes,
        }

    # scope == "setup": archive done setup-wizard cards (and open ones only if requested)
    conn = store._connect()
    try:
        if include_open:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE created_by=? AND status != 'archived'",
                (SETUP_CREATED_BY,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE created_by=? AND status = 'done'",
                (SETUP_CREATED_BY,),
            ).fetchall()
        target_ids = [str(r["id"]) for r in rows]
    finally:
        conn.close()

    archived = 0
    for tid in target_ids:
        store.archive_task(tid, author=author, reason="Setup complete — archived from banner", is_admin=True)
        archived += 1
    return {"ok": True, "scope": "setup", "archived_tasks": archived}
