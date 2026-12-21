"""Context packs for `onthat_check`: which conclusions from past work reach the
agent when new work starts, before it plans.

Ranking runs here, on the laptop, so the goal never leaves it. The agent's search patterns (else
the goal's words) pick the lessons: a better match first, and this session's project breaks ties
and fills what is left, up to 4 of its lessons. It is a lexical prefilter (matched patterns,
rarer ones counting more), not a judgment: the agent judges by meaning. Every
candidate arrives already checked on read (team_view, team_packs and current_items each go
through item_from_wire, so the pack rules ran on this laptop too).
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from onthat.hubclient import LocalShare, current_items, load_shares, team_packs
from onthat.lines import OTHER_MACHINE, project_view
from onthat.shared import recency
from onthat.words import query_words, scores

FULL = 3  # packs returned in full: at most 3 x 1,000 characters of pack text per call
POINTERS = 5  # the next ones, as one-line pointers (no pack text)
PROJECT_SLOTS = 4  # at most this many from this session's own project
_TEXT_KEYS = ("headline", "details", "project")


def pack_candidates(
    home: Path, now: datetime, team_items: list[dict], exclude: set[str]
) -> list[dict]:
    """Everything with a pack onthat_check may return: teammates' and your other machines'
    items (team_items, as team_view returns them), this laptop's own current shares (team.json
    never holds them) and the kept packs in team.json (yours included), minus the ids in
    `exclude` (this session's own items, already in my_shares). One per id, an item on the
    board before a kept copy of it."""
    found: dict[str, dict] = {}

    def add(item_id: str, who: str, wire: dict, on_board: bool) -> None:
        pack = wire.get("pack") or ""
        if not pack or item_id in exclude or item_id in found:
            return
        text = {k: wire[k] for k in (*_TEXT_KEYS, "repo", "active_on")}
        found[item_id] = {
            "who": who,
            "item_id": item_id,
            **text,
            "pack": pack,
            "on_board": on_board,
        }

    for t in team_items:
        add(t["id"], OTHER_MACHINE if t["mine"] else t["who"], t, True)
    shares, _ = load_shares(home)
    if any(s.pack for s in shares.values() if s.id not in exclude):  # else skip the transcripts
        for item in current_items(home, now):
            add(item.id, "you", item.to_wire(), True)
    for kept in team_packs(home, now):
        add(kept["item_id"], "you" if kept["mine"] else kept["who"], kept, False)
    return list(found.values())


def session_project(
    session_id: str, shares: dict[str, LocalShare], records: list[dict]
) -> str | None:
    """The project this session belongs to: the project of its own share (the
    latest recorded, if several), else the most recently active project in the local lines
    that holds one of its efforts, else None."""
    if not session_id:
        return None
    for share in reversed(list(shares.values())):
        if share.session_id == session_id and share.project:
            return share.project
    for p in project_view(records):  # newest project first
        if p["project"] and any(e["id"].split("#", 1)[0] == session_id for e in p["efforts"]):
            return p["project"]
    return None


def _pointer(c: dict, today: date) -> dict:
    """Who, when and which item, without the pack: onthat_check(pack_id=item_id) reads it."""
    return {
        "who": c["who"],
        "item_id": c["item_id"],
        "headline": c["headline"],
        "project": c["project"],
        "last_active": c["active_on"],
        "recency": recency(c["active_on"], today),
        "on_board": c["on_board"],
    }


def _full(c: dict, today: date) -> dict:
    return _pointer(c, today) | {"repo": c["repo"], "pack": c["pack"]}


def rank_packs(
    goal: str,
    candidates: list[dict],
    *,
    repo: str | None,
    today: date,
    pack_id: str = "",
    project: str | None = None,
    search: str | list[str] = "",
    slow: list[str] | None = None,
) -> tuple[list[dict], int]:
    """The context_packs of a onthat_check result, best first (the top FULL in full, the next
    POINTERS as pointers), and how many candidates matched. The agent's `search` patterns stand
    in for the goal's words (onthat.words; `slow` collects those that ran too long). A candidate
    matches on a score above 0, or by being in `project` (this session's, matched without
    case). The order: score, then this session's project, then this session's repo, then the
    newer active_on; at most PROJECT_SLOTS come from this session's project. With `pack_id`,
    just that candidate, in full (or nothing)."""
    if pack_id:
        found = [_full(c, today) for c in candidates if c["item_id"] == pack_id]
        return found, len(found)
    words = query_words(goal, search)
    texts = [" ".join([*(c[k] for k in _TEXT_KEYS), c["pack"]]) for c in candidates]
    home = project.casefold() if project else None
    matched = 0
    scored = []
    for c, score in zip(candidates, scores(texts, words, slow), strict=True):
        ours = home is not None and c["project"].casefold() == home
        matched += score > 0
        if score > 0 or ours:
            scored.append((score, ours, c))
    scored.sort(key=lambda sc: sc[2]["active_on"], reverse=True)  # newest first among equals
    scored.sort(key=lambda sc: (-sc[0], not sc[1], repo is None or sc[2]["repo"] != repo))
    ranked, from_ours = [], 0
    for _, ours, c in scored:
        if len(ranked) == FULL + POINTERS:
            break
        if ours and from_ours == PROJECT_SLOTS:
            continue
        from_ours += ours
        ranked.append(c)
    full = [_full(c, today) for c in ranked[:FULL]]
    pointers = [_pointer(c, today) | {"pointer": True} for c in ranked[FULL:]]
    return full + pointers, matched
