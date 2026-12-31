"""A business demo board: Hillside Landscaping, a made-up 12-person company.

The cards come from the sample sprint plan (``docs/examples/sprint-plan.md``),
imported the same way an owner would import their own. Three agents then work
it through the ordinary store calls, so the board lands in the states an owner
meets on a normal morning:

- a mulch-supplier recommendation waiting for the owner's approval,
- two gate cards waiting for the owner to approve the start,
- a draft services page handed back for a decision,
- a bookkeeping question only the owner can answer,
- a crew schedule built by one agent, waiting a day for a second agent to check it,
- a quote in progress, and finished work in Done.

So Today has six things to say: five on the first screen and one behind
"Show 1 more". Times are moved back (the plan was imported three days ago) so
waits read like a real board. No backup or health result is faked.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from board.importer import parse_sprint_plan
from board.store import BoardError, BoardStore

DEMO_PLAN_PATH = Path(__file__).resolve().parent.parent / "docs" / "examples" / "sprint-plan.md"
DEMO_CREATED_BY = "business-demo"
HOUR = 3600

# (worker id, hostname, harness, agent kind, lanes)
DEMO_WORKERS = [
    ("office-claude", "office-pc", "claude", "cli", ["sales", "marketing"]),
    ("books-claude", "claude.ai", "claude", "cloud", ["books"]),
    ("yard-codex", "office-mini", "codex", "cli", ["operations"]),
]

# Title -> (hours since created, hours in its current status). Cards not listed
# keep the import time minus three days for both.
_AGES = {
    "Email the spring price list to last year's 40 customers": (72, 26),
    "Pick a mulch supplier for April": (72, 3),
    "Chase the overdue Jensen invoice ($1,840)": (72, 50),
    "Reconcile the November and December bank statements": (72, 5),
    "Build the crew schedule for weeks 14 to 17": (72, 30),
    "Rewrite the services page for the spring offer": (72, 2),
    "Service the two mowers before April 1": (72, 20),
    "Categorize Q1 receipts": (72, 8),
    "Quote the Smith Street retaining wall": (72, 1),
}
_DEFAULT_AGE = (72, 72)


def demo_loaded(store: BoardStore) -> bool:
    conn = store._connect()
    try:
        row = conn.execute("SELECT 1 FROM tasks WHERE created_by=? LIMIT 1", (DEMO_CREATED_BY,)).fetchone()
        return row is not None
    finally:
        conn.close()


def _claim(store: BoardStore, worker: str, harness: str, lanes: List[str], want: str, ids: Dict[str, str]) -> Dict[str, Any]:
    got = store.claim_next(lanes, harness, worker_id=worker, lease_sec=7200)
    if not got or got.get("id") != ids[want]:
        raise BoardError(f"Business demo: expected {worker} to claim '{want}', got {got and got.get('title')!r}.", 500)
    return got


def seed_business_demo(store: BoardStore, plan_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load the demo onto ``store``. Refuses (409) if it is already there."""
    if demo_loaded(store):
        raise BoardError("The business demo is already on this board.", 409)
    path = Path(plan_path) if plan_path else DEMO_PLAN_PATH
    try:
        markdown = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BoardError(f"Could not read the demo plan {path.name}: {exc}", 500) from exc
    parsed = parse_sprint_plan(markdown, source_name="hillside-landscaping")
    # Check the plan still has every card the story moves before writing anything.
    titles = {c["title"] for lane in parsed["lanes"] for c in lane["cards"]}
    missing = [t for t in _AGES if t not in titles]
    if missing:
        raise BoardError(f"Business demo: the plan no longer has {missing[0]!r}.", 500)
    imported = store.import_plan(parsed, created_by=DEMO_CREATED_BY)
    ids = {c["title"]: c["id"] for c in imported["created"]}

    def beat(worker: str, status: str = "idle", task: Optional[str] = None, action: str = "") -> None:
        w = next(x for x in DEMO_WORKERS if x[0] == worker)
        store.worker_heartbeat(worker, w[1], w[2], roles=w[4], fallbacks=[], status=status,
                               current_task_id=task, last_action=action, agent_type=w[3])

    for w in DEMO_WORKERS:
        beat(w[0], action="Connected")

    # Operations: the owner approved the mulch question; the agent came back with a pick.
    mulch = ids["Pick a mulch supplier for April"]
    store.approve_task(mulch, approver="owner", complete_if_review=False, note="Go ahead and compare them.")
    run = _claim(store, "yard-codex", "codex", ["operations"], "Pick a mulch supplier for April", ids)
    store.handoff_task(
        mulch, author="yard-codex", harness="codex", run_id=run.get("run_id"),
        observation=("Supplier A: $38.00/yd, delivers Tuesday and Thursday only. "
                     "Supplier B: $41.30/yd, any weekday with two days' notice. April need is about 80 yd."),
        conclusion=("Choose Supplier B. It costs about $264 more for April, and weekday delivery saves a "
                    "crew half-day on each of the three Monday jobs."),
        verification_method="Prices from both suppliers' March quotes; job dates from the April schedule.",
    )

    # Operations: a pair card. One agent built it; nobody else covers the lane to check it.
    crew = "Build the crew schedule for weeks 14 to 17"
    run = _claim(store, "yard-codex", "codex", ["operations"], crew, ids)
    store.handoff_task(
        ids[crew], author="yard-codex", harness="codex", run_id=run.get("run_id"),
        observation="Four crews of three, weeks 14 to 17. Two jobs overlap on April 9; Crew C moves to the 10th.",
        conclusion="Schedule is ready for a second agent to check against the job list.",
    )
    store.complete_task(ids["Service the two mowers before April 1"], author="crew-lead",
                        evidence="Both mowers serviced; blades sharpened, oil and filters changed.")

    # Books: one question for the owner, one job finished.
    rec = "Reconcile the November and December bank statements"
    run = _claim(store, "books-claude", "claude", ["books"], rec, ids)
    store.block_task(
        ids[rec], author="books-claude", kind="needs_input", run_id=run.get("run_id"),
        reason=("Two card charges at Home Depot on December 9 ($612.40 and $1,140.00) have no receipt. "
                "Were they for the Oak Lane job, or personal?"),
    )
    run = _claim(store, "books-claude", "claude", ["books"], "Categorize Q1 receipts", ids)
    store.complete_task(ids["Categorize Q1 receipts"], author="books-claude", run_id=run.get("run_id"),
                        evidence="214 receipts categorized; 3 duplicates flagged in the notes column.")

    # Marketing: a draft handed back for the owner to decide.
    page = "Rewrite the services page for the spring offer"
    run = _claim(store, "office-claude", "claude", ["marketing"], page, ids)
    store.handoff_task(
        ids[page], author="office-claude", harness="claude", run_id=run.get("run_id"),
        observation="Drafted a shorter services page: four services, one spring offer (10% off first mow), one call button.",
        conclusion="Ready to publish if the 10% offer is right. The old page stays live until you decide.",
    )

    # Sales: a quote in progress.
    quote = "Quote the Smith Street retaining wall"
    _claim(store, "office-claude", "claude", ["sales"], quote, ids)
    store.add_comment(ids[quote], author="office-claude",
                      body="From the site photos: about 42 ft long, 4 ft high at the tallest point. Pricing block now.")
    beat("office-claude", status="running", task=ids[quote], action=f"Working on {ids[quote]}")
    beat("yard-codex", action="Handed off the crew schedule")
    beat("books-claude", action="Asked the owner about two December charges")

    now = int(time.time())
    conn = store._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for title, tid in ids.items():
            age_h, status_h = _AGES.get(title, _DEFAULT_AGE)
            created_at, changed_at = now - age_h * HOUR, now - status_h * HOUR
            conn.execute(
                "UPDATE tasks SET created_at=?, status_changed_at=?, updated_at=?, "
                "started_at=CASE WHEN started_at IS NULL THEN NULL ELSE ? END, "
                "completed_at=CASE WHEN completed_at IS NULL THEN NULL ELSE ? END WHERE id=?",
                (created_at, changed_at, changed_at, changed_at, changed_at, tid),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    return {
        "ok": True,
        "business": "Hillside Landscaping",
        "plan": parsed.get("plan"),
        "seeded_tasks": len(ids),
        "seeded_workers": len(DEMO_WORKERS),
        "lanes_created": imported.get("lanes_created") or [],
    }


def seed_dev_demo(store: BoardStore) -> Dict[str, Any]:
    """Seed the lightweight developer demo board (extracted from server.py)."""
    for lane_name, lane_label, lane_desc in (
        ("backend", "Backend", "Server, API and data work."),
        ("review", "Review", "Plans and changes waiting on a human decision."),
        ("ops", "Ops", "Infrastructure, certificates and deploys."),
    ):
        if store.get_lane(lane_name) is None:
            store.create_lane(lane_name, display_name=lane_label, description=lane_desc)
    store.create_task(
        title="Add retry backoff to webhook client",
        body="Implement exponential backoff with jitter for 429/5xx responses and add unit tests.",
        role="backend",
        tier="notify",
        priority=3,
        acceptance="Unit tests pass with 0 flaky retries.",
        created_by="demo-seed",
    )
    t2 = store.create_task(
        title="Review Q4 dependency upgrade plan",
        body="Verify breaking changes before upgrading runtime libraries.",
        role="review",
        tier="gate",
        priority=4,
        acceptance="Human approval recorded on board.",
        created_by="demo-seed",
    )
    store.handoff_task(
        t2["id"],
        author="laptop-claude",
        harness="claude",
        observation="Audited 14 packages; 2 minor version bumps have deprecated flags.",
        conclusion="Safe to merge once flag migrations are reviewed.",
        verification_method="Full pytest & smoke suite passed in isolated worktree.",
    )
    t3 = store.create_task(
        title="Investigate staging TLS certificate renewal",
        body="Confirm DNS-01 challenge credentials for staging subdomain.",
        role="ops",
        tier="notify",
        priority=2,
        created_by="demo-seed",
    )
    store.block_task(
        t3["id"],
        author="devbox-agy",
        kind="needs_input",
        reason="Waiting on staging DNS zone ID from team lead.",
    )
    t4 = store.create_task(
        title="Bootstrap CI workflow and README quickstart",
        body="Set up automated test execution on push and pull requests.",
        role="general",
        tier="silent",
        priority=1,
        created_by="demo-seed",
    )
    store.complete_task(t4["id"], author="devbox-agy", evidence="GitHub Actions workflow green.")
    store.create_task(
        title="Write release notes for the webhook retry change",
        body="Any available Claude agent can pick this up; it is not tied to one machine.",
        role="general",
        tier="notify",
        priority=2,
        created_by="demo-seed",
        assigned_harness="claude",
    )
    store.worker_heartbeat(
        "laptop-claude", "macbook-pro", "claude-gui",
        roles=["backend", "review"], fallbacks=["general"], status="idle",
        last_action=f"Submitted handoff on {t2['id']}", mem_avail_mb=12400, agent_type="gui",
    )
    store.worker_heartbeat(
        "devbox-agy", "linux-vm", "agy",
        roles=["general", "ops"], fallbacks=[], status="idle",
        last_action=f"Completed {t4['id']}", mem_avail_mb=4200, agent_type="cli",
    )
    store.worker_heartbeat(
        "claude-duet-mobile", "claude.ai", "claude-duet",
        roles=["review", "general"], fallbacks=[], status="idle",
        last_action="Connected via Streamable HTTP MCP", mem_avail_mb=None, agent_type="cloud",
    )
    return {"ok": True, "seeded_tasks": 5, "seeded_workers": 3}
