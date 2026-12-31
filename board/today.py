"""board/today.py: the few things on the board only a person can move, ranked.

An owner's attention is the scarce resource on a small business's board. The
board view shows everything; Today shows at most five things, in an order that
is written down here and nowhere else.

Pure: ``build`` takes snapshots (plain dicts and lists, already read by
``BoardStore.today``) and returns the payload. No I/O, so the ranking is tested
directly and any client can reuse it.

Tiers, highest first. The order is the policy:
  1. health     the board could not read something, or a backup check failed
  2. approval   gate/review/install/admin cards waiting on a human sign-off
  3. decision   silent or notify cards an agent handed off asking for a decision
  4. input      cards blocked on a person (needs_input) or on a missing capability
  5. uncovered  ready cards nobody is taking, or pair cards with no second agent
  6. stale      ready cards past their lane's idle limit, or stuck/stalled cards
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Iterable, List, Optional

from board.tokens import authorized_for_role, can_approve_role

VISIBLE = 5

TIERS = ("health", "approval", "decision", "input", "uncovered", "stale")
TIER_SCORE = {
    "health": 600,
    "approval": 500,
    "decision": 400,
    "input": 300,
    "uncovered": 200,
    "stale": 100,
}
PRIORITY_STEP = 15
MAX_WAIT_DAYS = 14.0
MAX_BONUS = 5 * PRIORITY_STEP + MAX_WAIT_DAYS

COVER_WINDOW_SEC = 3 * 86400
UNCOVERED_GRACE_SEC = 24 * 3600

SOURCE_LABELS = {
    "cards": "the cards",
    "workers": "which agents are online",
    "claims": "which agents have taken work recently",
    "health": "the backup checks",
}


def _dur(sec: Optional[int]) -> str:
    s = max(0, int(sec or 0))
    if s >= 86400:
        return f"{s // 86400}d"
    if s >= 3600:
        return f"{s // 3600}h"
    return f"{max(1, s // 60)}m"


def _bonus(priority: Any, wait_sec: Any) -> float:
    try:
        p = int(priority or 0)
    except (TypeError, ValueError):
        p = 0
    p = max(0, min(p, 5))
    days = max(0.0, float(wait_sec or 0) / 86400.0)
    return round(min(p * PRIORITY_STEP + min(days, MAX_WAIT_DAYS), MAX_BONUS), 2)


def _item(
    kind: str,
    tier: str,
    title: str,
    why: str,
    action: str,
    *,
    key: str,
    task_ids: Iterable[str] = (),
    lane: str = "",
    priority: int = 0,
    wait_sec: int = 0,
) -> Dict[str, Any]:
    ids = [str(t) for t in task_ids]
    return {
        "key": key,
        "kind": kind,
        "tier": tier,
        "title": title,
        "why": why,
        "action": {"label": action, "task_id": ids[0] if len(ids) == 1 else None, "lane": lane or None},
        "task_ids": ids,
        "lane": lane,
        "priority": int(priority or 0),
        "wait_sec": int(wait_sec or 0),
        "score": round(TIER_SCORE[tier] + _bonus(priority, wait_sec), 2),
    }


def _error_of(snapshot: Any) -> Optional[str]:
    if isinstance(snapshot, dict) and snapshot.get("error"):
        return str(snapshot["error"])
    return None


def blind_items(snapshots: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for src in ("cards", "workers", "claims", "health"):
        err = _error_of(snapshots.get(src))
        if err is None:
            continue
        what = SOURCE_LABELS[src]
        out.append(_item(
            "blind", "health", f"Can't tell {what}",
            f"The board could not read {what} ({err[:160]}). Today may be missing items until this is fixed.",
            "Run agent-board doctor, or ask whoever set up the board",
            key=f"blind:{src}", priority=5,
        ))
    return out


def health_items(checks: Any, now: int) -> List[Dict[str, Any]]:
    """Backup and restore checks recorded by ``agent-board backup`` and ``agent-board drill``."""
    if not isinstance(checks, list):
        return []
    out = []
    for c in checks:
        name = str(c.get("name") or "check")
        label = str(c.get("label") or name)
        checked_at = int(c.get("checked_at") or 0)
        max_age = int(c.get("max_age_sec") or 0)
        if not c.get("ok"):
            out.append(_item(
                "check_failed", "health", f"{label} failed",
                f"{str(c.get('detail') or 'No detail recorded.')[:220]} (checked {_dur(now - checked_at)} ago)",
                "Fix it, then run the check again",
                key=f"check_failed:{name}", priority=4, wait_sec=max(0, now - checked_at),
            ))
        elif max_age and now - checked_at > max_age:
            out.append(_item(
                "check_overdue", "health", f"{label} has not run for {_dur(now - checked_at)}",
                f"It should run at least every {_dur(max_age)}. Until it runs again, nobody knows it still works.",
                "Check the timer, then run it by hand",
                key=f"check_overdue:{name}", priority=2, wait_sec=max(0, now - checked_at - max_age),
            ))
    return out


def _awaits_start_approval(card: Dict[str, Any]) -> bool:
    if card.get("tier") != "gate" or card.get("status") != "ready":
        return False
    if card.get("unmet_dependencies"):
        return False
    return not (card.get("start_approved_by") or card.get("approved_by"))


def _awaits_install_approval(card: Dict[str, Any]) -> bool:
    return card.get("status") == "ready" and bool(card.get("install_needs_approval"))


def _awaits_admin_approval(card: Dict[str, Any]) -> bool:
    return card.get("status") == "ready" and bool(card.get("admin_needs_approval"))


def approval_items(cards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Gate, Review-Result, S13 install, and S14 admin cards a person must approve."""
    out = []
    for c in cards:
        wait = int(c.get("in_status_sec") or 0)
        role = str(c.get("role") or "")
        if _awaits_install_approval(c):
            prefix = "An agent asked. " if c.get("install_requested_origin") == "agent" else ""
            out.append(_item(
                "approve_install", "approval", str(c.get("title") or c.get("id")),
                f"{prefix}No agent can run this install until the owner approves. Waiting {_dur(wait)} in {c.get('role')}.",
                "Approve or decline the software install",
                key=f"install:{c['id']}", task_ids=[c["id"]], lane=role,
                priority=c.get("priority") or 0, wait_sec=wait,
            ))
        if _awaits_admin_approval(c):
            prefix = "An agent asked. " if c.get("admin_requested_origin") == "agent" else ""
            out.append(_item(
                "approve_admin", "approval", str(c.get("title") or c.get("id")),
                f"{prefix}No agent can run this card with admin until the owner approves. Waiting {_dur(wait)} in {c.get('role')}.",
                "Approve or decline admin access for this card",
                key=f"admin:{c['id']}", task_ids=[c["id"]], lane=role,
                priority=c.get("priority") or 0, wait_sec=wait,
            ))
        tier = c.get("tier")
        if tier not in ("gate", "review"):
            continue
        if _awaits_start_approval(c):
            kind = "approve_start"
            if c.get("created_by") == "setup-wizard":
                why = f"Owner setup step — open this card to finish setup, then tap Approve. Waiting {_dur(wait)} in {c.get('role')}."
                action = "Open setup step and tap Approve when done"
            else:
                why = f"No agent can start it until a person approves. Waiting {_dur(wait)} in {c.get('role')}."
                action = "Approve it so an agent can start, or close it"
        elif c.get("status") == "review":
            kind = "approve_result"
            headline = (c.get("result_summary") or c.get("latest_handoff_conclusion") or "").strip()
            why = (
                f"{headline} ({c.get('role')}, {_dur(wait)} ago)"
                if headline
                else f"Ready for your review in {c.get('role')} ({_dur(wait)} ago)."
            )
            action = "Approve the result, or send it back with a note"
        else:
            continue
        out.append(_item(
            kind, "approval", str(c.get("title") or c.get("id")), why, action,
            key=f"approval:{c['id']}", task_ids=[c["id"]], lane=role,
            priority=c.get("priority") or 0, wait_sec=wait,
        ))
    return out


def decision_items(cards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for c in cards:
        if c.get("status") != "review" or c.get("tier") not in ("silent", "notify"):
            continue
        wait = int(c.get("in_status_sec") or 0)
        conclusion = (c.get("latest_handoff_conclusion") or "").strip()
        why = conclusion or f"An agent handed this off {_dur(wait)} ago and nobody has closed it."
        out.append(_item(
            "decision", "decision", str(c.get("title") or c.get("id")), why,
            "Decide: complete it, or requeue it with a note",
            key=f"decision:{c['id']}", task_ids=[c["id"]], lane=str(c.get("role") or ""),
            priority=c.get("priority") or 0, wait_sec=wait,
        ))
    return out


def input_items(cards: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for c in cards:
        if c.get("status") != "blocked" or c.get("block_kind") not in ("needs_input", "capability", "auth_blocked"):
            continue
        wait = int(c.get("in_status_sec") or 0)
        reason = (c.get("block_reason") or "").strip() or "No reason given."
        if c.get("block_kind") == "auth_blocked":
            why = f"Permission mismatch: {reason}"
            action = "Update worker token lanes, or move this card to an authorized lane"
        elif c.get("block_kind") == "capability":
            why = f"No agent here can do this: {reason}"
            action = "Give an agent what it needs, or do it yourself"
        else:
            why, action = reason, "Answer on the card, then requeue it"
        out.append(_item(
            "input", "input", str(c.get("title") or c.get("id")), why[:240], action,
            key=f"input:{c['id']}", task_ids=[c["id"]], lane=str(c.get("role") or ""),
            priority=c.get("priority") or 0, wait_sec=wait,
        ))
    return out


def _lanes_of(worker: Dict[str, Any]) -> List[str]:
    return [str(x).strip().lower() for x in (worker.get("lanes") or []) if str(x).strip()]


def _covers(worker: Dict[str, Any], lane: str) -> bool:
    lanes = _lanes_of(worker)
    return "*" in lanes or lane in lanes


def _is_claimable_ready(card: Dict[str, Any]) -> bool:
    return (
        card.get("status") == "ready"
        and not card.get("unmet_dependencies")
        and not _awaits_start_approval(card)
        and not _awaits_install_approval(card)
        and not _awaits_admin_approval(card)
    )


def _coverage_key(
    card: Dict[str, Any],
    workers: List[Dict[str, Any]],
    claims: List[Dict[str, Any]],
) -> Optional[tuple]:
    """Return a grouping key when nothing can take this ready card, else None."""
    lane = str(card.get("role") or "general").lower()
    pinned = str(card.get("assigned_worker") or "").lower()
    typed = str(card.get("assigned_harness") or "").lower()
    live = [w for w in workers if w.get("online") and not w.get("paused")]
    if pinned:
        if any(str(w.get("id") or "").lower() == pinned and _covers(w, lane) for w in live):
            return None
        if any(str(c.get("worker_id") or "").lower() == pinned for c in claims):
            return None
        return ("worker", str(card.get("assigned_worker")))
    if typed:
        if any(str(w.get("harness") or "").lower() == typed and _covers(w, lane) for w in live):
            return None
        if any(str(c.get("harness") or "").lower() == typed and str(c.get("role") or "").lower() == lane for c in claims):
            return None
        return ("type", str(card.get("assigned_harness")), lane)
    if any(_covers(w, lane) for w in live) or any(str(c.get("role") or "").lower() == lane for c in claims):
        return None
    return ("lane", lane)


def uncovered_items(
    cards: List[Dict[str, Any]],
    workers: Any,
    claims: Any,
    grace_sec: int = UNCOVERED_GRACE_SEC,
) -> tuple[List[Dict[str, Any]], set]:
    """Group ready cards nobody is taking. Returns (items, ids covered by an item)."""
    if not isinstance(workers, list) or not isinstance(claims, list):
        return [], set()
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for c in cards:
        if c.get("status") == "ready":
            if not _is_claimable_ready(c) or int(c.get("in_status_sec") or 0) < grace_sec:
                continue
            key = _coverage_key(c, workers, claims)
        elif (
            c.get("status") == "review"
            and c.get("tier") == "pair"
            and not c.get("reviewer_worker")
            and not c.get("approved_by")
            and int(c.get("in_status_sec") or 0) >= grace_sec
        ):
            key = ("reviewer", str(c.get("role") or "general").lower())
        else:
            continue
        if key is not None:
            groups.setdefault(key, []).append(c)

    window_days = max(1, COVER_WINDOW_SEC // 86400)
    out: List[Dict[str, Any]] = []
    grouped_ids: set = set()
    for key, group in groups.items():
        group.sort(key=lambda c: (-(int(c.get("priority") or 0)), -int(c.get("in_status_sec") or 0)))
        top, n = group[0], len(group)
        wait = max(int(c.get("in_status_sec") or 0) for c in group)
        prio = max(int(c.get("priority") or 0) for c in group)
        ids = [c["id"] for c in group]
        grouped_ids.update(ids)
        cards_word = "card" if n == 1 else "cards"
        wait_word = "waits" if n == 1 else "wait"
        them = "it" if n == 1 else "them"
        oldest = f"Top card: {top.get('title')} (waiting {_dur(int(top.get('in_status_sec') or 0))})."
        kind = key[0]
        if kind == "worker":
            title = f"{n} {cards_word} {wait_word} for worker {key[1]}"
            why = f"{'It is' if n == 1 else 'They are'} pinned to {key[1]}, which is not online and has not claimed anything in {window_days}d. {oldest}"
            action, lane = "Bring that worker back, or reassign the cards", str(top.get("role") or "")
        elif kind == "type":
            title = f"No {key[1]} agent is taking {key[2]} cards ({n} waiting)"
            why = f"No online {key[1]} worker covers {key[2]}, and no {key[1]} agent has claimed a {key[2]} card in {window_days}d. {oldest}"
            action, lane = f"Ask a {key[1]} assistant to do the next {key[2]} card, or reassign", key[2]
        elif kind == "reviewer":
            title = f"{n} pair {cards_word} in {key[1]} {wait_word} for a second agent"
            why = f"A builder handed {them} off and no other agent has picked up the review. {oldest}"
            action, lane = "Point a second agent at the board, or approve it yourself", key[1]
        else:
            title = f"Nobody is taking {key[1]} cards ({n} waiting)"
            why = f"No online worker covers {key[1]}, and no agent has claimed a {key[1]} card in {window_days}d. {oldest}"
            action, lane = f"Ask your assistant to do the next {key[1]} card, or start a worker for it", key[1]
        out.append(_item(
            f"uncovered_{kind}", "uncovered", title, why, action,
            key="uncovered:" + ":".join(str(k) for k in key),
            task_ids=ids, lane=lane, priority=prio, wait_sec=wait,
        ))
    return out, grouped_ids


def passive_lanes(cards: Any, workers: Any) -> List[Dict[str, Any]]:
    """Zero-grace detection of lanes with claimable ready work and zero autonomous ('auto') workers."""
    if not isinstance(cards, list) or not isinstance(workers, list):
        return []
    live = [w for w in workers if w.get("online") and not w.get("paused")]
    auto_live = [w for w in live if str(w.get("pull_mode") or "auto").strip().lower() == "auto"]
    by_lane: Dict[str, List[Dict[str, Any]]] = {}
    for c in cards:
        if _is_claimable_ready(c):
            by_lane.setdefault(str(c.get("role") or "general").lower(), []).append(c)
    out: List[Dict[str, Any]] = []
    for lane in sorted(by_lane):
        if any(_covers(w, lane) for w in auto_live):
            continue
        grp = sorted(by_lane[lane], key=lambda c: (-(int(c.get("priority") or 0)), -int(c.get("in_status_sec") or 0)))
        sess_cnt = sum(1 for w in live if _covers(w, lane))
        out.append({
            "lane": lane,
            "ready_cards": len(grp),
            "autonomous_workers": 0,
            "session_workers": sess_cnt,
            "mode": "session_only" if sess_cnt > 0 else "no_worker",
            "task_ids": [str(c["id"]) for c in grp],
        })
    return out


def tasks_for_caller(
    tasks: Any,
    identity: Optional[Dict[str, Any]],
    *,
    resolve_lane: Optional[Callable[[str], str]] = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """Rank immediately claimable build & pair-review cards for an agent/orchestrator caller."""
    if not isinstance(tasks, list) or not identity:
        return []
    if identity.get("advisor") or identity.get("read_only") or identity.get("human"):
        return []
    wid = str(identity.get("bound_worker_id") or identity.get("label") or "").strip().lower()
    harness = str(identity.get("harness") or "").strip().lower()
    principal = str(identity.get("prefix") or "").strip()
    generic_h = harness in ("", "generic", "cli", "web-ui")
    scored: List[tuple[tuple, Dict[str, Any]]] = []

    for c in tasks:
        role = str(c.get("role") or "general")
        prio = int(c.get("priority") or 0)
        wait = int(c.get("in_status_sec") or 0)
        if _is_claimable_ready(c):
            pin = str(c.get("assigned_worker") or "").strip().lower()
            req_h = str(c.get("assigned_harness") or "").strip().lower()
            is_pin = bool(pin and wid and pin == wid)
            if pin and not is_pin:
                continue
            if req_h and not generic_h and req_h != harness:
                continue
            if not is_pin and not authorized_for_role(identity, role, resolve_lane=resolve_lane):
                continue
            kind = "pinned_build" if is_pin else "claim_build"
            scored.append(((0 if is_pin else 2, -prio, -wait, str(c.get("id"))), {
                "id": c["id"], "title": c.get("title") or c["id"], "role": role,
                "tier": c.get("tier") or "notify", "priority": prio, "kind": kind,
            }))
        elif (
            c.get("status") == "review"
            and c.get("tier") == "pair"
            and not c.get("reviewer_worker")
            and not c.get("approved_by")
        ):
            if not authorized_for_role(identity, role, resolve_lane=resolve_lane):
                continue
            builders = {str(c.get(k) or "").strip().lower() for k in ("builder_worker", "worker_id") if c.get(k)}
            if wid and wid in builders:
                continue
            if principal.startswith("abt_") and principal in {c.get("builder_principal"), c.get("claim_principal")}:
                continue
            rtype = str(c.get("reviewer_type") or "").strip().lower()
            built_h = str(c.get("builder_harness") or c.get("harness") or "").strip().lower()
            if rtype == "other-type" and built_h and not generic_h and harness == built_h:
                continue
            if rtype and rtype != "other-type" and not generic_h and harness != rtype:
                continue
            scored.append(((1, -prio, -wait, str(c.get("id"))), {
                "id": c["id"], "title": c.get("title") or c["id"], "role": role,
                "tier": "pair", "priority": prio, "kind": "claim_review",
            }))

    scored.sort(key=lambda pair: pair[0])
    return [item for _, item in scored[:max(1, int(limit))]]


def stale_items(cards: List[Dict[str, Any]], skip_ids: set) -> List[Dict[str, Any]]:
    stalled = [c for c in cards if c.get("status") == "blocked" and c.get("block_kind") == "transient"]
    stuck = [
        c for c in cards
        if c.get("status") == "blocked"
        and (c.get("block_kind") == "stale" or (c.get("block_kind") == "dependency" and c.get("stale_level") in ("warn", "danger")))
    ]
    idle = [
        c for c in cards
        if _is_claimable_ready(c) and c.get("stale_level") in ("warn", "danger") and c["id"] not in skip_ids
    ]
    out: List[Dict[str, Any]] = []
    specs = (
        ("stalled", stalled, "{n} {cards} stopped when their agent went quiet", "Requeue them so an agent can pick them up again"),
        ("stuck", stuck, "{n} blocked {cards} have not moved in days", "Check what they wait on, or close them"),
        ("idle", idle, "{n} ready {cards} have waited past their lane's limit", "Reprioritize, assign, or close them"),
    )
    for kind, group, title_tpl, action in specs:
        if not group:
            continue
        group = sorted(group, key=lambda c: (-(int(c.get("priority") or 0)), -int(c.get("idle_sec") or 0)))
        top, n = group[0], len(group)
        wait = max(int(c.get("idle_sec") or 0) for c in group)
        title = title_tpl.format(n=n, cards="card" if n == 1 else "cards")
        lanes = sorted({str(c.get("role") or "") for c in group})
        why = f"Top card: {top.get('title')} in {top.get('role')}, idle {_dur(int(top.get('idle_sec') or 0))}."
        if kind == "stalled" and top.get("block_reason"):
            why = f"{why} {top.get('block_reason')}."
        out.append(_item(
            f"stale_{kind}", "stale", title, why, action,
            key=f"stale:{kind}", task_ids=[c["id"] for c in group],
            lane=lanes[0] if len(lanes) == 1 else "",
            priority=max(int(c.get("priority") or 0) for c in group), wait_sec=wait,
        ))
    return out


def build(
    snapshots: Dict[str, Any],
    now: Optional[int] = None,
    visible: int = VISIBLE,
    grace_sec: int = UNCOVERED_GRACE_SEC,
    workspace: str = "",
    identity: Optional[Dict[str, Any]] = None,
    resolve_lane: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    """Rank every source into one list. Returns the payload for ``GET /api/today``."""
    now_ts = int(time.time()) if now is None else int(now)
    items: List[Dict[str, Any]] = []
    items += blind_items(snapshots)
    items += health_items(snapshots.get("health"), now_ts)
    from board import reliability as rel_mod
    items += rel_mod.degraded_worker_health_items(snapshots.get("workers"), now_ts)
    n15 = snapshots.get("admin_n15")
    if isinstance(n15, dict) and n15.get("ok") is False:
        items.append(_item(
            "admin_audit_alert", "health", "Admin audit check (N15) flagged issues",
            str(n15.get("summary") or "Missing or unverified admin audit receipt.")[:240],
            str(n15.get("recommended_action") or "Inspect root-owned admin logs."),
            key="noc:n15", priority=4,
        ))

    cards = snapshots.get("cards")
    if isinstance(cards, list):
        ws = (workspace or "").strip().lower()
        if ws:
            cards = [c for c in cards if (c.get("workspace") or "").strip().lower() == ws]
        items += approval_items(cards)
        items += decision_items(cards)
        from board.deliverables import awaiting_ship_today_items
        items += awaiting_ship_today_items(cards, now_ts)
        items += input_items(cards)
        unc, grouped = uncovered_items(cards, snapshots.get("workers"), snapshots.get("claims"), grace_sec=grace_sec)
        items += unc
        items += stale_items(cards, grouped)

    if identity is not None:
        from board.installs import is_owner_install_approver
        for it in items:
            if it["tier"] == "approval":
                it["can_approve"] = (
                    is_owner_install_approver(identity)
                    if it["kind"] in ("approve_install", "approve_admin")
                    else bool(can_approve_role(identity, it.get("lane"), resolve_lane=resolve_lane))
                )

    items.sort(key=lambda i: (-i["score"], i["key"]))
    for rank, it in enumerate(items, 1):
        it["rank"] = rank
    counts = {t: 0 for t in TIERS}
    for it in items:
        counts[it["tier"]] += 1
    blind = any(it["kind"] == "blind" for it in items)
    res: Dict[str, Any] = {
        "generated_at": now_ts,
        "top": items[:visible],
        "more": items[visible:],
        "total": len(items),
        "counts": counts,
        "blind": blind,
        "passive_lanes": passive_lanes(cards, snapshots.get("workers")),
        "message": (
            "The board could not read everything; see the first item."
            if blind
            else ("Nothing needs you right now." if not items else "")
        ),
    }
    if identity is not None:
        res["for_you"] = tasks_for_caller(cards, identity, resolve_lane=resolve_lane)
    return res
