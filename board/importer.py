"""board/importer.py: turn a Markdown sprint plan into lanes and cards (stdlib only).

The plan a client leaves a strategy sprint with is a document. This parser reads
its Markdown export and returns lanes and cards; ``BoardStore.import_plan`` writes
them. Parsing is pure, so the rules below are tested directly.

The format, by example::

    # Spring Sprint plan                     <- plan name (part of every card's key)

    ## Sales                                 <- a lane ("sales")
    Winning back last year's customers.      <- lane description, used if the lane is new

    - Email the spring price list [gate] [p3]
      Use the 2026 price sheet.              <- indented lines become the card body
      - Done when: the email went to all 40  <- "Done when:" / "Acceptance:" lines
    - [ ] Quote the Smith job [for:claude]   <- checkboxes are fine; [x] items are skipped

Rules:

- ``##`` headings are lanes. When the file has no ``##`` headings, ``#`` headings
  are, and the plan name comes from ``--plan`` or the file name. Deeper headings
  are section labels inside a lane: their bullets stay in that lane.
- A top-level bullet (``-``, ``*``, ``+`` or ``1.``) is a card. Tags in square
  brackets set the tier (``[gate]``, ``[pair]``, ``[notify]``, ``[silent]``), the
  priority (``[p0]`` to ``[p5]``) or an agent type (``[for:claude]``). Other
  bracketed text stays in the title.
- Each card's key is the plan name, the lane and the title. Importing the same
  plan again skips every card whose key is already on the board, including done
  and archived ones, so a re-import only adds what is new.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional

VALID_TIERS = ("gate", "pair", "notify", "silent")

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.*)$")
_CHECKBOX_RE = re.compile(r"^\[( |x|X)\]\s+")
_TAG_RE = re.compile(
    r"\[\s*(gate|pair|notify|silent|p[0-5]|priority\s*:\s*[0-5]|for\s*:\s*[A-Za-z0-9._-]+)\s*\]",
    re.I,
)
_ACCEPT_RE = re.compile(r"^(?:[-*+]\s+)?(?:\*\*)?(done when|acceptance(?: criteria)?)(?:\*\*)?\s*:\s*(.*)$", re.I)
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9._-]+")


def slugify(text: str, max_len: int = 64) -> str:
    """Lowercase lane-safe slug: letters, digits, '.', '_' and '-'."""
    s = _SLUG_STRIP_RE.sub("-", (text or "").strip().lower()).strip("-._")
    s = re.sub(r"-{2,}", "-", s)
    return s[:max_len].strip("-._")


def _clean_heading(text: str) -> str:
    t = (text or "").strip()
    t = re.sub(r"^\*\*(.*)\*\*$", r"\1", t)
    t = re.sub(r"^__(.*)__$", r"\1", t)
    return t.strip()


def _normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def card_key(plan_slug: str, lane: str, title: str) -> str:
    digest = hashlib.sha256(f"{lane}\n{_normalize_title(title)}".encode("utf-8")).hexdigest()[:16]
    return f"plan:{plan_slug}:{lane}:{digest}"


def _parse_tags(text: str) -> tuple[str, Optional[str], Optional[int], Optional[str]]:
    tier: Optional[str] = None
    priority: Optional[int] = None
    agent_type: Optional[str] = None
    for m in _TAG_RE.finditer(text):
        tag = re.sub(r"\s+", "", m.group(1).lower())
        if tag in VALID_TIERS:
            tier = tag
        elif tag.startswith("priority:"):
            priority = int(tag.split(":", 1)[1])
        elif tag.startswith("for:"):
            agent_type = tag.split(":", 1)[1]
        elif re.fullmatch(r"p[0-5]", tag):
            priority = int(tag[1])
    title = re.sub(r"\s{2,}", " ", _TAG_RE.sub("", text)).strip()
    title = re.sub(r"^\*\*(.*)\*\*$", r"\1", title).strip()
    return title, tier, priority, agent_type


def _dedent(lines: List[str]) -> List[str]:
    indents = [len(ln) - len(ln.lstrip(" ")) for ln in lines if ln.strip()]
    cut = min(indents) if indents else 0
    return [ln[cut:] if len(ln) >= cut else ln.lstrip(" ") for ln in lines]


def parse_sprint_plan(
    markdown: str,
    plan: str = "",
    source_name: str = "",
    lane_level: Optional[int] = None,
    default_lane: str = "general",
) -> Dict[str, Any]:
    """Parse a Markdown plan. Returns ``{"plan", "plan_slug", "lanes": [...], "warnings": [...]}``.

    Each lane is ``{"name", "display_name", "description", "cards": [...]}`` and each
    card ``{"title", "tier", "priority", "agent_type", "body", "acceptance", "key", "line"}``.
    ``tier`` and ``priority`` are None when the plan does not set them.
    """
    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    if re.search(r"^\s*(?:[-*]\s*)?install_request(?:_json)?\s*[:=]", text, flags=re.IGNORECASE | re.MULTILINE):
        from board.store import BoardError
        raise BoardError("install_request is not allowed in importer (S13).", 400)
    lines = text.split("\n")
    warnings: List[str] = []

    # Skip fenced code blocks entirely: a bullet inside one is an example, not a card.
    in_fence = False
    visible: List[tuple[int, str]] = []
    for idx, ln in enumerate(lines, 1):
        if ln.lstrip().startswith("```") or ln.lstrip().startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence:
            visible.append((idx, ln))

    heading_levels = [len(m.group(1)) for _, ln in visible if (m := _HEADING_RE.match(ln))]
    if lane_level is None:
        lane_level = 2 if 2 in heading_levels else 1
    if lane_level not in (1, 2, 3, 4, 5, 6):
        raise ValueError("lane_level must be between 1 and 6.")

    plan_name = (plan or "").strip()
    if not plan_name and lane_level > 1:
        for _, ln in visible:
            m = _HEADING_RE.match(ln)
            if m and len(m.group(1)) < lane_level:
                plan_name = _clean_heading(m.group(2))
                break
    if not plan_name:
        stem = re.sub(r"\.(md|markdown|txt)$", "", (source_name or "").rsplit("/", 1)[-1], flags=re.I)
        plan_name = stem or "plan"
    plan_slug = slugify(plan_name) or "plan"

    lanes: List[Dict[str, Any]] = []
    by_name: Dict[str, Dict[str, Any]] = {}
    seen_keys: Dict[str, int] = {}

    def lane_for(display: str, line_no: int) -> Optional[Dict[str, Any]]:
        name = slugify(display)
        if not name:
            warnings.append(f"Line {line_no}: heading '{display}' makes no usable lane name; its bullets are skipped.")
            return None
        if name not in by_name:
            by_name[name] = {"name": name, "display_name": display, "description": "", "cards": []}
            lanes.append(by_name[name])
        return by_name[name]

    current_lane: Optional[Dict[str, Any]] = None
    lane_started = False  # saw a lane heading (or fell back to default_lane)
    card: Optional[Dict[str, Any]] = None
    card_indent = 0
    card_body: List[str] = []
    desc_lines: List[str] = []
    skipped_done = 0

    def finish_card() -> None:
        nonlocal card, card_body
        if card is None:
            return
        body_lines: List[str] = []
        accept: List[str] = []
        for raw in _dedent(card_body):
            m = _ACCEPT_RE.match(raw.strip())
            if m:
                if m.group(2).strip():
                    accept.append(m.group(2).strip())
            else:
                body_lines.append(raw.rstrip())
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        card["body"] = "\n".join(body_lines)
        card["acceptance"] = "\n".join(accept)
        card = None
        card_body = []

    def finish_description() -> None:
        nonlocal desc_lines
        if current_lane is not None and desc_lines and not current_lane["description"]:
            current_lane["description"] = " ".join(x.strip() for x in desc_lines if x.strip())[:500]
        desc_lines = []

    for line_no, ln in visible:
        hm = _HEADING_RE.match(ln)
        if hm:
            finish_card()
            finish_description()
            level = len(hm.group(1))
            if level == lane_level:
                current_lane = lane_for(_clean_heading(hm.group(2)), line_no)
                lane_started = True
            continue

        bm = _BULLET_RE.match(ln)
        indent = len(bm.group(1)) if bm else len(ln) - len(ln.lstrip(" "))
        is_top_bullet = bool(bm) and (card is None or indent <= card_indent)

        if is_top_bullet:
            finish_card()
            finish_description()
            if not lane_started:
                current_lane = lane_for(default_lane, line_no)
                lane_started = True
                warnings.append(f"Line {line_no}: bullets before the first lane heading go to lane '{default_lane}'.")
            if current_lane is None:
                continue
            raw = bm.group(2).strip()
            cb = _CHECKBOX_RE.match(raw)
            if cb:
                raw = raw[cb.end():]
                if cb.group(1).lower() == "x":
                    skipped_done += 1
                    # Swallow its sub-lines too, by tracking a throwaway card.
                    card = {"_discard": True}
                    card_indent = indent
                    card_body = []
                    continue
            title, tier, priority, agent_type = _parse_tags(raw)
            if not title:
                warnings.append(f"Line {line_no}: a bullet with no title is skipped.")
                card = {"_discard": True}
                card_indent = indent
                card_body = []
                continue
            if len(title) > 200:
                warnings.append(f"Line {line_no}: title cut to 200 characters.")
                title = title[:200].rstrip()
            key = card_key(plan_slug, current_lane["name"], title)
            if key in seen_keys:
                warnings.append(
                    f"Line {line_no}: '{title}' repeats line {seen_keys[key]} in lane '{current_lane['name']}'; skipped."
                )
                card = {"_discard": True}
                card_indent = indent
                card_body = []
                continue
            seen_keys[key] = line_no
            card = {
                "title": title,
                "tier": tier,
                "priority": priority,
                "agent_type": agent_type,
                "body": "",
                "acceptance": "",
                "key": key,
                "line": line_no,
            }
            current_lane["cards"].append(card)
            card_indent = indent
            card_body = []
            continue

        if card is not None:
            if not ln.strip():
                card_body.append("")
                continue
            if indent > card_indent:
                card_body.append(ln)
                continue
            # A line back at the bullet's own indent that is not a bullet ends the card.
            finish_card()
            continue

        if current_lane is not None and ln.strip() and not current_lane["cards"]:
            desc_lines.append(ln)

    finish_card()
    finish_description()
    for ln_ in lanes:
        ln_["cards"] = [c for c in ln_["cards"] if not c.get("_discard")]
    if skipped_done:
        warnings.append(f"{skipped_done} checked-off item(s) ([x]) were skipped.")
    return {
        "plan": plan_name,
        "plan_slug": plan_slug,
        "lane_level": lane_level,
        "lanes": lanes,
        "warnings": warnings,
    }
