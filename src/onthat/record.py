"""One record per session (its schema, checks and fallbacks)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from onthat.checks import MAX_FIELD_WORDS, MAX_LINE_CHARS, check_text, safe_identifier, too_long
from onthat.digest import MAX_PATHS, top_paths
from onthat.repo import effort_root, repo_label
from onthat.session import Session
from onthat.summarize import PROMPT_VERSION, CallResult

SCHEMA = "onthat.replay.session/v1"
DEFAULT_BRANCHES = {"main", "master", "HEAD", "develop", "trunk"}
NO_LANE_KINDS = {"question", "personal"}


def hour(dt: datetime) -> str:
    """Times leave the parser rounded down to the hour, in UTC."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:00Z")


def display_line(goal: str) -> str:
    """The goal alone, at most 100 characters (the approach stays in the record)."""
    return goal[:MAX_LINE_CHARS]


def branch_line(branch: str | None) -> str:
    """The "unsummarized" fallback: a readable branch name."""
    if not branch or branch in DEFAULT_BRANCHES:
        return ""
    return branch.replace("/", " ").replace("-", " ").replace("_", " ").strip()[:MAX_LINE_CHARS]


def build_record(
    session: Session,
    call: CallResult | None,
    skip_reason: str | None,
    account_basis: str | None = None,
) -> dict:
    """`call` is the vendor call's result; None when no call was made (see `skip_reason`).
    `account_basis` says how the session's account was matched: verified, asserted or None."""
    draft = call.draft if call is not None and call.status == "ok" else None
    reasons: list[str] = []
    approach_dropped: list[str] = []
    if draft is not None:
        # The line is the goal alone, so an approach that fails a check is dropped, not held.
        approach_dropped = check_text("approach", draft.approach)
        if too_long(draft.approach, max_words=MAX_FIELD_WORDS):
            approach_dropped.append("length:approach")
        if approach_dropped:
            draft = replace(draft, approach="")
        line, source = display_line(draft.goal), "drafted"
        reasons += check_text("goal", draft.goal)
        if too_long(draft.goal, max_words=MAX_FIELD_WORDS):
            reasons.append("length:goal")
        if draft.sensitivity != "none":
            reasons.append(f"sensitivity:{draft.sensitivity}")
    elif session.seed is not None:
        line, source = session.seed.text[:MAX_LINE_CHARS], "seed_title"
        if too_long(session.seed.text, max_chars=MAX_LINE_CHARS):
            reasons.append("length:seed")
    else:
        line, source = branch_line(session.branch), "unsummarized"
    reasons += check_text("display", line) if line else ["no_line"]
    reasons = sorted(set(reasons))

    root = effort_root(session)
    # Repo-relative written paths that pass the checks; scratch paths (~/…, /…) never.
    paths = [
        p
        for p in (top_paths(session.written_paths, session.cwd, root, n=100) if root else [])
        if not p.startswith(("~", "/")) and safe_identifier(p)
    ][:MAX_PATHS]
    branch = session.branch if session.branch and safe_identifier(session.branch) else None
    pr = session.pr_url if session.pr_url and safe_identifier(session.pr_url) else None

    kind = draft.kind if draft else "unknown"
    if kind in NO_LANE_KINDS or (source != "drafted" and not paths):
        would_share = "no_lane"  # unclassified work makes a lane only on a repo write
    elif reasons:
        would_share = "held"
    else:
        would_share = "after_hold" if source == "drafted" else "on_press_only"

    if call is not None:
        call_info = {
            "status": call.status,
            "reason": call.reason,
            "cost_usd": call.cost_usd,
            "seconds": call.seconds,
            "detail": call.detail,
            "attempts": call.attempts,
        }
    else:
        call_info = {"status": "skipped", "reason": skip_reason, "cost_usd": None, "seconds": None}
    return {
        "schema": SCHEMA,
        "session_id": session.session_id,
        "vendor": session.vendor,
        "surface": session.surface,
        "account_basis": account_basis,
        "first_active_hour": hour(session.first_ts),
        "last_active_hour": hour(session.last_ts),
        "human_prompts": len(session.prompts),
        "repo": repo if (repo := repo_label(root)) and safe_identifier(repo) else None,
        "branch": branch,
        "pr": pr,
        "seed": {"text": session.seed.text, "source": session.seed.source}
        if session.seed
        else None,
        "draft": draft.__dict__.copy() if draft else None,
        "approach_dropped": sorted(set(approach_dropped)),
        "display_line": line,
        "line_source": source,
        "drafted_via": f"vendor:{session.vendor}/{call.model or '?'}" if draft else None,
        "prompt_version": PROMPT_VERSION if draft else None,
        "kind": kind,
        "sensitivity": draft.sensitivity if draft else None,
        "written_paths": paths,
        "call": call_info,
        "held": bool(reasons),
        "hold_reasons": reasons,
        "would_share": would_share,
        "parse_warnings": session.parse_warnings,
    }
