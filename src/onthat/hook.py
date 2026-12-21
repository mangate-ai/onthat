"""`onthat hook prompt|plan|check|pr|shared`: decide when the agent should check Onthat, and
nudge it, and tell the person what reached their agent or went to the team.

The hook adds a fixed sentence to the agent's context (never a teammate's words) at the two
moments a duplicate is cheapest to catch: new work starting (a session's first prompt, or the
first after a long pause) and a plan being accepted, and at the end moment an agent is present
for: a pull request being opened (`gh pr create`, once per session), so this session's item
and context pack are refreshed with what actually happened; before that, a session's first
`git commit` proposes sharing work in progress. The only variable parts are this session's
id and its own transcript's path. `check` runs after onthat_check and tells the
person, outside the model, whose context packs reached their agent: names and recency only,
never a pack's text. `shared` runs after onthat_share and onthat_unshare and tells the person,
outside the model, of every share and unshare their agent's question card approved and every
automatic share: the item's own headline and its number, from Onthat's result (with `onthat settings
notify on`, an automatic share also gets a system notification that says the same). In a repo never
sent to Onthat no nudge proposes a share: new work only asks for onthat_check, and the plan, commit
and pull-request nudges are not given. It fails open: on any problem it prints nothing and exits 0,
so it can never block the agent."""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from onthat.bursts import BURST_GAP

STATE_KEEP = timedelta(days=30)
SUMMARIZER_DIR = Path.home() / ".onthat" / "summarizer"
EVENT_NAMES = {
    "prompt": "UserPromptSubmit",
    "plan": "PostToolUse",
    "check": "PostToolUse",
    "pr": "PostToolUse",
    "shared": "PostToolUse",
}
HUB_JSON = Path(".onthat") / "hub.json"  # hubclient.HUB_FILE; not imported: pr runs per Bash call
CHECK_TOOL = "mcp__onthat__onthat_check"  # the `check` hook's matcher: Onthat's own tool
SHARE_TOOL, UNSHARE_TOOL = "mcp__onthat__onthat_share", "mcp__onthat__onthat_unshare"
SHARED_MATCHER = f"{SHARE_TOOL}|{UNSHARE_TOOL}"  # the `shared` hook's
NUDGE_NEW_CHECK = (  # alone in a repo never sent to Onthat
    "Onthat: new work may be starting. Before planning, call the onthat_check tool with a "
    "one-line description of the goal{sid} and search words or patterns for it (regular "
    "expressions, as in grep: keys?, auth|login): its subject, synonyms, component and "
    "technology, one pattern per entry. It lists only matches: if nothing matches, "
    "search again with other words. If it returns work that is the same or closely related, "
    "tell the user in one sentence with the pointer, then continue. Read its context_packs "
    "before planning; if you use one, tell the user in one sentence who wrote it, when, and what "
    "you are taking from it. Do not change the plan on your own, and say nothing if there is no "
    "match.{transcript}"
)
NUDGE_NEW = NUDGE_NEW_CHECK + (
    " If its team status is ok or stale and this is real work, then propose sharing with "
    "onthat_share; Onthat asks the user."
)
NUDGE_PLAN = (
    "Onthat: a plan was just accepted. Call the onthat_check tool with the plan's goal in one "
    "line{sid} and search words or patterns for it (regular expressions, as in grep: keys?, "
    "auth|login): its subject, synonyms, component and technology, one pattern per entry. If "
    "nothing matches, search again with other words. Tell the user in one sentence only if "
    "something is the same or closely related; do not change the plan on your own. Read its "
    "context_packs before planning; if you use one, tell the user in one sentence who wrote "
    "it, when, and what you are taking from it.{transcript} If its team status is ok or "
    "stale, then propose sharing with onthat_share (an update, with update_id, if this "
    "session already shared this work); Onthat asks the user."
)
NUDGE_PR = (
    "Onthat: a pull request was just opened. Call onthat_check with this work's goal{sid}. If "
    "my_shares has this session's item for this same work, propose an update with onthat_share "
    "(update_id) whose details say what was built and whose pack is one paragraph on what was "
    "decided and why, what failed, any gotcha and the parts of the code involved, in the past "
    "tense, from this session's own conclusions. If this pull request is for different work, "
    "or this session has no item, and team status is ok or stale, propose a new item (no "
    "update_id), so earlier work keeps its own. If nothing changed since the last share, skip "
    "it.{transcript} Onthat asks the user."
)
NUDGE_COMMIT = (
    "Onthat: a commit was just made. Call onthat_check with this work's goal{sid}. If my_shares "
    "already has this session's item for this same work, skip it: the pull-request nudge "
    "refreshes it. If this is new work, or this session has no item, and team status is ok or "
    "stale, propose a new item with onthat_share (no update_id): a headline, details and a pack "
    "of what was learned so far, in the past tense, from this session's own "
    "conclusions.{transcript} Onthat asks the user."
)
_PR = re.compile(r"(^|[\s;&|(])gh\s+pr\s+create(\s|$)")
_COMMIT = re.compile(r"""(^|[\s;&|(])git(\s+-[Cc]\s+("[^"]*"|'[^']*'|\S+))*\s+commit([\s;&|)]|$)""")
TRANSCRIPT = (
    " If your context was compacted, you may re-read this session's transcript at {path} for "
    "your own conclusions."
)
SEEN = "Onthat gave your agent context from {who}."  # the `check` hook's message to the person
YOUR_OWN = "your own past work"  # "you" and "you (other machine)" in that message
# The `shared` hook's messages to the person
SHARED = (
    "Onthat shared \u201c{headline}\u201d with the team. To take it back: onthat hub unshare "
    "{number}, or ask your agent."
)
UPDATED = "Onthat updated your team item: \u201c{headline}\u201d."
TOOK_BACK = "Onthat took back \u201c{headline}\u201d."
MAX_HEADLINE = 100  # as the checks allow
_SID = re.compile(r"[A-Za-z0-9-]{1,64}")
_RECENCY = re.compile(r"today|yesterday|[0-9]{1,5} days ago")


def _session_id(payload: dict) -> str:
    for key in ("session_id", "thread_id", "conversation_id"):
        value = payload.get(key)
        if isinstance(value, str) and _SID.fullmatch(value):
            return value
    return ""


def _command(payload: dict) -> str:
    """The Bash call's command line: a string, or a list of strings joined with spaces."""
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        return " ".join(command)
    return command if isinstance(command, str) else ""


def _in_summarizer(payload: dict) -> bool:
    """Onthat's own summary call runs there: never nudge it or start anything from it."""
    cwd = payload.get("cwd")
    return isinstance(cwd, str) and Path(cwd).resolve().is_relative_to(SUMMARIZER_DIR.resolve())


def transcript_note(home: Path | None, sid: str) -> str:
    """The TRANSCRIPT sentence with this session's own transcript path, or "" when there is no
    home or id, the transcript is not found, or its path holds a control character (the path
    is the one text in a nudge Onthat did not write)."""
    if home is None or not sid:
        return ""
    try:
        from onthat.hubclient import _transcript  # honours CLAUDE_CONFIG_DIR and CODEX_HOME
        from onthat.shared import _has_control

        found = _transcript(home, sid)
        path = str(found[1]) if found else ""
        return "" if not path or _has_control(path) else TRANSCRIPT.format(path=path)
    except Exception:  # never hide the nudge
        return ""


def _never_shared(payload: dict, home: Path | None) -> bool:
    """Whether the hook's cwd is in a repo never sent to Onthat. The patterns
    are read first, so a laptop without any runs no git. On any problem, False: the nudge
    goes out, and onthat_share refuses such a share anyway."""
    cwd = payload.get("cwd")
    if home is None or not isinstance(cwd, str):
        return False
    try:
        from onthat.repo import repo_label, repo_root
        from onthat.settings import never_patterns
        from onthat.shared import repo_matches

        patterns = never_patterns(home)
        return bool(patterns) and repo_matches(repo_label(repo_root(cwd)), patterns)
    except Exception:
        return False


def decide(
    event: str, payload: dict, state: dict[str, str], now: datetime, home: Path | None = None
) -> str | None:
    """The nudge to add, or None. `state` (session id -> last prompt time, and "pr:<id>" and
    "commit:<id>" -> when that session's pull-request or commit nudge went out) is updated.
    A piece of work gets one commit nudge and one pull-request nudge: the commit nudge comes
    back after a pull request, an accepted plan or a new-work prompt (the next commit may be
    new work, with or without plans), the pull-request nudge after a commit. With `home`, a
    nudge gives this session's own transcript path when it is found, a pull-request or commit
    nudge needs this laptop to have joined a hub, and no nudge proposes a share in a repo never
    sent to Onthat."""
    if _in_summarizer(payload):
        return None
    sid = _session_id(payload)
    sid_note = f' (session_id: "{sid}")' if sid else ""
    if event == "plan":
        if payload.get("tool_name") not in (None, "ExitPlanMode"):
            return None
        state.pop(f"commit:{sid}", None)  # a new plan: its first commit may be new work
        if _never_shared(payload, home):
            return None
        return NUDGE_PLAN.format(sid=sid_note, transcript=transcript_note(home, sid))
    if event == "pr":  # once per piece of work; a failed command uses it up too
        command, pr, commit = _command(payload), f"pr:{sid}", f"commit:{sid}"
        nudge = NUDGE_PR if pr not in state and _PR.search(command) else None
        if not nudge and commit not in state and _COMMIT.search(command):
            nudge = NUDGE_COMMIT
        if not sid or not nudge or home is None or not (home / HUB_JSON).is_file():
            return None
        if nudge is NUDGE_PR:  # this PR is nudged; the next commit may start new work
            state[pr] = now.isoformat()
            state.pop(commit, None)
        else:  # this commit is nudged; its work may still get a pull request
            state[commit] = now.isoformat()
            state.pop(pr, None)
        if _never_shared(payload, home):  # used up all the same
            return None
        return nudge.format(sid=sid_note, transcript=transcript_note(home, sid))
    if event != "prompt":
        return None
    last = state.get(sid) if sid else None
    if sid:
        state[sid] = now.isoformat()
    try:
        recent = last is not None and now - datetime.fromisoformat(last) <= BURST_GAP
    except ValueError:
        recent = False
    if recent:
        return None
    if sid:
        state.pop(f"commit:{sid}", None)  # new work: its first commit gets a nudge
    nudge = NUDGE_NEW_CHECK if _never_shared(payload, home) else NUDGE_NEW
    return nudge.format(sid=sid_note, transcript=transcript_note(home, sid))


def _onthat_result(response: object) -> dict:
    """onthat_check's result as the agent got it: the object itself, MCP content blocks (the
    first text block), or that text, each holding the result as JSON."""
    if isinstance(response, dict) and isinstance(response.get("content"), list):
        response = response["content"]
    if isinstance(response, list):
        texts = [b.get("text") for b in response if isinstance(b, dict) and b.get("type") == "text"]
        response = texts[0] if texts else None
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except (ValueError, RecursionError):
            return {}
    return response if isinstance(response, dict) else {}


def seen_message(payload: dict) -> str | None:
    """For `check`: whose packs onthat_check just gave the agent, by name and recency, or
    None. Pointers carry no pack and are left out; a name or recency that fails its check is
    left out; a pack's text is never read."""
    if payload.get("tool_name") != CHECK_TOOL:
        return None
    from onthat.shared import member_name_ok

    packs = _onthat_result(payload.get("tool_response")).get("context_packs")
    named: list[str] = []
    for entry in packs if isinstance(packs, list) else []:
        if not isinstance(entry, dict) or entry.get("pointer"):
            continue  # a pointer gave the agent no pack
        who, when = entry.get("who"), entry.get("recency")
        if not isinstance(when, str) or not _RECENCY.fullmatch(when):
            continue
        if who in ("you", "you (other machine)"):
            who = YOUR_OWN
        elif not member_name_ok(who):
            continue
        if (part := f"{who} ({when})") not in named:
            named.append(part)
    if not named:
        return None
    who = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} and {named[-1]}"
    return SEEN.format(who=who)


def shared_message(payload: dict) -> str | None:
    """For `shared`: the notice of a share or unshare approved in the agent's question card,
    or of an automatic share, or None (a dialog's approval, a refusal, an ask, anything
    else)."""
    tool = payload.get("tool_name")
    if tool not in (SHARE_TOOL, UNSHARE_TOOL):
        return None
    return approved_notice(_onthat_result(payload.get("tool_response")), tool == UNSHARE_TOOL)


def approved_notice(result: dict, unshare: bool) -> str | None:
    """What the person is told of a share or take-back approved in-app, or of an automatic
    share, outside the model: this hook's message, and the system notification when they
    turned it on, or None. It reads only Onthat's own fields of the result: the user's headline,
    stripped of control characters, and the item's number in `onthat hub status`; never a
    proposal or a teammate's text."""
    from onthat.shared import _has_control

    headline = result.get("headline")
    auto = result.get("auto") is True and not unshare
    if (result.get("approved_in") != "question" and not auto) or not isinstance(headline, str):
        return None
    headline = "".join(c for c in headline if not _has_control(c)).strip()[:MAX_HEADLINE]
    if not headline:
        return None
    if unshare:
        return TOOK_BACK.format(headline=headline) if result.get("unshared") is True else None
    number = result.get("number")
    if result.get("shared") is not True or type(number) is not int or number < 1:
        return None
    if result.get("updated") is True:  # the same item refreshed: no news, no take-back line
        return UPDATED.format(headline=headline)
    return SHARED.format(headline=headline, number=number)


def _load_state(path: Path, now: datetime) -> dict[str, str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    keep = {}
    for sid, ts in data.items() if isinstance(data, dict) else []:
        try:
            if now - datetime.fromisoformat(ts) <= STATE_KEEP:
                keep[sid] = ts
        except (TypeError, ValueError):
            continue
    return keep


def _save_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def run_hook(
    event: str, stdin_text: str, state_path: Path, now: datetime, *, home: Path | None = None
) -> str:
    """What the hook prints: the agent's hook JSON, or "" for nothing to add. With `home`, a
    prompt also starts a background hub sync (detached, at most every 10 minutes)."""
    payload = json.loads(stdin_text) if stdin_text.strip() else {}
    if not isinstance(payload, dict):
        return ""
    if event in ("check", "shared"):
        message = seen_message(payload) if event == "check" else shared_message(payload)
        return json.dumps({"systemMessage": message}) if message else ""
    state = _load_state(state_path, now)
    before = dict(state)
    nudge = decide(event, payload, state, now, home)
    if home is not None and event == "prompt" and not _in_summarizer(payload):
        try:  # the sync is best effort: it must never hide the nudge
            from onthat.hubclient import kick_background_sync

            kick_background_sync(home, now, Path(sys.executable).with_name("onthat"))
        except Exception:
            pass
    if event == "prompt" or state != before:  # pr runs after every Bash call: save only news
        _save_state(state_path, state)
    if not nudge:
        return ""
    return json.dumps(
        {"hookSpecificOutput": {"hookEventName": EVENT_NAMES[event], "additionalContext": nudge}}
    )


def main(event: str) -> int:
    try:
        home = Path.home()
        state_path = home / ".onthat" / "hook-state.json"
        out = run_hook(event, sys.stdin.read(), state_path, datetime.now(UTC), home=home)
        if out:
            print(out)
    except Exception:  # fail open: never block or break the agent
        pass
    return 0
