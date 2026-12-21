"""The lines an agent reads to match work by meaning: projects and their efforts, from the
latest replay run, plus the items teammates shared once this laptop has joined an Onthat hub.

Also the project groups an agent decided ("these project lines are the same project").
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from onthat.shared import named_group, project_key
from onthat.words import scores

MAX_FILES = 5
IN_FLIGHT = 10
OTHER_MACHINE = "you (other machine)"


def latest_records(out_root: Path) -> list[dict]:
    runs = sorted(out_root.glob("run-*/records.jsonl")) if out_root.is_dir() else []
    if not runs:
        return []
    return [json.loads(line) for line in runs[-1].read_text().splitlines() if line.strip()]


def project_view(records: list[dict], *, exclude_session: str | None = None) -> list[dict]:
    """Projects with their efforts, newest first. Lines nobody would share (no line, or
    personal/question work) are left out; so is the asking session's own work."""
    projects: dict[str, dict] = {}
    for r in records:
        transcript = r["session_id"].split("#", 1)[0]
        if not r.get("display_line") or r.get("would_share") == "no_lane":
            continue
        if exclude_session and transcript == exclude_session:
            continue
        key = r.get("project") or f"session {transcript[:8]}"
        p = projects.setdefault(key, {"project": r.get("project"), "efforts": []})
        p["efforts"].append(
            {
                "line": r["display_line"],
                "last_active": r["last_active_hour"],
                "repo": r.get("repo"),
                "files": (r.get("written_paths") or [])[:MAX_FILES],
                "who": "you",  # merge_team adds teammates' items with their names
                "id": r["session_id"],
            }
        )
    for p in projects.values():
        p["efforts"].sort(key=lambda e: e["last_active"], reverse=True)
    return sorted(projects.values(), key=lambda p: p["efforts"][0]["last_active"], reverse=True)


def merge_team(view: list[dict], team_items: list[dict]) -> list[dict]:
    """A project view with teammates' shared items added under their project names, which
    compare by project_key (the first spelling met is kept). Items from the developer's other
    machines say "you (other machine)". A shared item's last_active is a date
    ("2026-10-05"); it sorts just below same-day local lines."""
    merged = [dict(p, efforts=list(p["efforts"])) for p in view]
    by_name: dict[str, dict] = {}
    for p in merged:
        if p["project"]:
            by_name.setdefault(project_key(p["project"]), p)
    for item in team_items:
        p = by_name.get(project_key(item["project"]))
        if p is None:
            p = by_name[project_key(item["project"])] = {"project": item["project"], "efforts": []}
            merged.append(p)
        p["efforts"].append(
            {
                "line": item["headline"],
                "details": item["details"],
                "last_active": item["active_on"],
                "repo": item["repo"],
                "who": OTHER_MACHINE if item.get("mine") else item.get("who") or "someone",
                "id": item["id"],
            }
        )
    for p in merged:
        p["efforts"].sort(key=lambda e: e["last_active"], reverse=True)
    return sorted(merged, key=lambda p: p["efforts"][0]["last_active"], reverse=True)


def best_in_flight(
    view: list[dict], words: list[str], limit: int = IN_FLIGHT, slow: list[str] | None = None
) -> tuple[list[dict], int, int]:
    """The efforts of a project view that match the search patterns, best first (then newest),
    at most `limit`, grouped under their own entry of the view in the order of each entry's
    best kept effort. Also how many efforts match, and how many the view holds."""
    pool = [(i, e) for i, p in enumerate(view) for e in p["efforts"]]  # one idf pool
    texts = [
        " ".join(
            [view[i]["project"] or "", e["line"], e.get("details") or "", *(e.get("files") or [])]
        )
        for i, e in pool
    ]
    ranked = [  # (score, last_active, entry index, effort)
        (score, e["last_active"], i, e)
        for (i, e), score in zip(pool, scores(texts, words, slow), strict=True)
        if score > 0
    ]
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    groups: dict[int, dict] = {}
    for _, _, i, e in ranked[:limit]:
        groups.setdefault(i, {"project": view[i]["project"], "efforts": []})["efforts"].append(e)
    return list(groups.values()), len(ranked), len(pool)


def load_groups(path: Path) -> dict[str, str]:
    """project_key of a project line -> group name, from what an agent saved, and each
    group's own name -> the group after every listed project, so group_of knows a group that
    lists nothing of its own (a listed project still wins). Bad entries are ignored."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    groups = [
        g
        for g in (data.get("groups", []) if isinstance(data, dict) else [])
        if isinstance(g, dict) and isinstance(g.get("name"), str) and g["name"].strip()
    ]
    mapping: dict[str, str] = {}
    for g in groups:
        for p in g.get("projects", []) if isinstance(g.get("projects"), list) else []:
            if isinstance(p, str) and p.strip():  # the first group listing it wins, as on the hub
                mapping.setdefault(project_key(p), g["name"].strip())
    for g in groups:
        mapping.setdefault(project_key(g["name"]), g["name"].strip())
    return mapping


def group_of(groups: dict[str, str], project: str | None) -> str | None:
    """The saved group (load_groups) a project line is in, whatever its case, else the group it
    is named for (named_group, among those groups); None if none."""
    if not project:
        return None
    return groups.get(project_key(project)) or named_group(project, dict.fromkeys(groups.values()))


def clean_groups(groups: list) -> list[dict]:
    """[{name, projects: [...]}] with malformed entries dropped and names trimmed."""
    return [
        {
            "name": g["name"].strip()[:100],
            "projects": [p for p in g["projects"] if isinstance(p, str)],
        }
        for g in groups
        if isinstance(g, dict)
        and isinstance(g.get("name"), str)
        and g["name"].strip()
        and isinstance(g.get("projects"), list)
    ]


def save_groups(path: Path, groups: list[dict]) -> int:
    """Save [{name, projects: [...]}]; returns how many groups were kept."""
    clean = clean_groups(groups)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"groups": clean}, f)
    os.replace(tmp, path)
    return len(clean)
