"""Local outputs: records.jsonl, review.md, labels.csv. Mode 600 in a fresh mode-700 run
directory, so a rerun never overwrites labels the owner already filled in."""

from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

LABEL_COLUMNS = [
    "n",
    "session_id",
    "vendor",
    "project",
    "line_source",
    "display_line",
    "would_share",
    "hold_reasons",
    "specific_enough_yn",
    "keep_edit_drop",
    "share_or_hold",
    "project_right_yn",
    "notes",
]


def unignored_in_git(out_root: Path) -> bool:
    """True when out_root lies in a git work tree that does not ignore what a run writes
    there, so prompt-derived text could be committed by accident."""
    out = out_root.expanduser().resolve()
    base = next(p for p in (out, *out.parents) if p.exists())
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        inside = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            env=env,
        )
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return False
        probe = out / "run-probe" / "records.jsonl"  # a directory pattern only matches below it
        ignored = subprocess.run(
            ["git", "-C", str(base), "check-ignore", "-q", str(probe)], capture_output=True, env=env
        )
    except OSError:
        return False  # no git: nothing can commit it
    return ignored.returncode != 0


def make_run_dir(out_root: Path, now: datetime) -> Path:
    out_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    run_dir = out_root / f"run-{now.strftime('%Y%m%dT%H%M%SZ')}"
    run_dir.mkdir(mode=0o700)  # FileExistsError rather than overwrite
    run_dir.chmod(0o700)
    return run_dir


def write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="") as f:
        f.write(text)
    path.chmod(0o600)


def _md(text: str) -> str:
    """Escape Markdown so a line can't render as a link, image or HTML in a previewer."""
    text = " ".join(text.split())  # one line: no new block can start inside it
    return re.sub(r"([\\`*_\[\]()<>!#|{}~])", r"\\\1", text)


def _cell(text: str) -> str:
    """Keep spreadsheet apps from evaluating a line as a formula."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def render_jsonl(records: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records)


def _source_label(r: dict) -> str:
    if r["line_source"] == "drafted":
        vendor = "Codex" if r["vendor"] == "codex" else "Claude"
        return f"drafted via {vendor} ({r['drafted_via'].split('/', 1)[1]})"
    if r["line_source"] == "seed_title":
        return f"seed title ({r['seed']['source']})"
    return "unsummarized"


def _group_key(r: dict) -> str:
    # Efforts with the same project (or the same group an agent saved) read as one project;
    # without a project line, a session stays alone.
    return (
        r.get("project_group")
        or r.get("project")
        or f"\0{r['vendor']} {r['session_id'].split('#', 1)[0]}"
    )


def group_by_project(records: list[dict]) -> list[dict]:
    """Records ordered project by project (newest project first), newest effort first."""
    groups: dict[str, list[dict]] = {}
    for r in records:
        groups.setdefault(_group_key(r), []).append(r)
    for group in groups.values():
        group.sort(key=lambda r: r["last_active_hour"], reverse=True)
    ordered = sorted(groups.values(), key=lambda g: g[0]["last_active_hour"], reverse=True)
    return [r for group in ordered for r in group]


def render_review(records: list[dict], summary: dict[str, object]) -> str:
    out = [
        "# Onthat phase 1: session replay review",
        "",
        "Local only. Contains prompt-derived text: do not commit, paste or share this file.",
        "",
        "For each line, fill `labels.csv`: `specific_enough_yn` (y/n: specific enough to match "
        "against a teammate's work?), `keep_edit_drop` (keep as is, edit lightly, or drop?) and "
        "`share_or_hold` (would you have let this go to your team and PM at the time?), plus "
        "`notes`.",
        "",
        "## Run",
        "",
    ]
    out += [f"- {key}: {value}" for key, value in summary.items()]
    heading = None
    for n, r in enumerate(records, 1):
        if _group_key(r) != heading:
            heading = _group_key(r)
            title = (
                f"## Project: {_md(r.get('project_group') or r['project'])}"
                if r.get("project")
                else f"## No project line: {r['vendor']} {r['session_id'][:8]}"
            )
            out += ["", title]
        call = r["call"]
        call_text = call["status"] + (f": {call['reason']}" if call["reason"] else "")
        if call["seconds"] is not None:
            call_text += f", {call['seconds']} s"
        if call["cost_usd"] is not None:
            call_text += f", ${call['cost_usd']:.4f}"
        out += [
            "",
            f"### {n}. {r['vendor']} {r['session_id'][:8]}"
            + (f"#{r['session_id'].split('#', 1)[1]} " if "#" in r["session_id"] else " ")
            + f"({r['first_active_hour']} to {r['last_active_hour']})",
            "",
            f"- **Line:** {_md(r['display_line']) or '(none)'}",
            f"- **Source:** {_source_label(r)}",
            f"- **Would share:** {r['would_share']}"
            + (f" ({', '.join(r['hold_reasons'])})" if r["hold_reasons"] else ""),
        ]
        if r["draft"]:
            d = r["draft"]
            out += [
                f"- **Goal:** {_md(d['goal'])}",
                f"- **Approach:** {_md(d['approach'])}",
                f"- **Kind / sensitivity:** {d['kind']} / {d['sensitivity']}",
            ]
        if r["seed"] and r["line_source"] != "seed_title":
            out.append(f"- **Seed ({r['seed']['source']}):** {_md(r['seed']['text'])}")
        out += [
            f"- **Repo / branch:** {_md(r['repo'] or '(none)')} / {_md(r['branch'] or '(none)')}",
            f"- **Human prompts:** {r['human_prompts']}",
            f"- **Written paths:** {_md(', '.join(r['written_paths'])) or '(none)'}",
            f"- **Call:** {call_text}",
        ]
    return "\n".join(out) + "\n"


def render_labels_csv(records: list[dict]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(LABEL_COLUMNS)
    for n, r in enumerate(records, 1):
        writer.writerow(
            [
                n,
                r["session_id"],
                r["vendor"],
                _cell(r.get("project") or ""),
                r["line_source"],
                _cell(r["display_line"]),
                r["would_share"],
                " ".join(r["hold_reasons"]),
                "",
                "",
                "",
                "",
                "",
            ]
        )
    return buffer.getvalue()


def write_outputs(
    records: list[dict], summary: dict[str, object], out_root: Path, now: datetime
) -> Path:
    records = group_by_project(records)
    run_dir = make_run_dir(out_root, now)
    write_private(run_dir / "records.jsonl", render_jsonl(records))
    write_private(run_dir / "review.md", render_review(records, summary))
    write_private(run_dir / "labels.csv", render_labels_csv(records))
    return run_dir
