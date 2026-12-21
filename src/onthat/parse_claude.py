"""Claude Code transcript -> Session.

Reads only: user records that are human prompts (and their entrypoint), title records,
bridge-session and artifact-autoreact-ledger (account), pr-link, and the *path* fields of
tool-use inputs. Assistant text, thinking and tool
results are never read; sidechains, meta records and injected context are skipped.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from onthat.session import Prompt, Seed, Session, parse_ts, surface_name

# Claude's own display order: agentName || customTitle || aiTitle.
TITLE_ORDER = (
    ("agent-name", "agentName"),
    ("custom-title", "customTitle"),
    ("ai-title", "aiTitle"),
)
TITLE_FIELDS = dict(TITLE_ORDER)

# Text blocks the CLI injects into user records; never human prompts.
INJECTED_TAGS = (
    "system-reminder",
    "task-notification",
    "command-name",
    "command-message",
    "command-args",
    "local-command-stdout",
    "local-command-stderr",
    "local-command-caveat",
    "bash-input",
    "bash-stdout",
    "bash-stderr",
    "user-prompt-submit-hook",
)
# A context block the app prepends to the human's own text in the same prompt.
PREFIX_TAGS = ("artifact-view-context",)
# The notice the CLI writes as a user record when the human interrupts a turn.
CLI_NOTICE = re.compile(r"\[Request interrupted by user(?: for tool use)?\]")

WRITE_TOOLS = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
READ_TOOLS = {"Read": "file_path", "Grep": "path", "Glob": "path"}


def _clean_part(text: str) -> str | None:
    s = text.lstrip()
    for tag in PREFIX_TAGS:
        if s.startswith(f"<{tag}"):
            close = s.find(f"</{tag}>")
            if close < 0:
                return None
            s = s[close + len(tag) + 3 :].lstrip()
    if any(s.startswith(f"<{tag}>") or s.startswith(f"<{tag} ") for tag in INJECTED_TAGS):
        return None
    if CLI_NOTICE.fullmatch(s.strip()):
        return None
    return s if s.strip() else None


def _human_text(rec: dict) -> str | None:
    if rec.get("isSidechain") or rec.get("isMeta") or rec.get("isCompactSummary"):
        return None
    if rec.get("isVisibleInTranscriptOnly") or "toolUseResult" in rec:
        return None
    if rec.get("promptSource") == "system":
        return None
    origin = rec.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    message = rec.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        if any(isinstance(i, dict) and i.get("type") == "tool_result" for i in content):
            return None
        parts = [
            i["text"]
            for i in content
            if isinstance(i, dict) and i.get("type") == "text" and isinstance(i.get("text"), str)
        ]
    else:
        return None
    cleaned = [c for c in (_clean_part(p) for p in parts) if c]
    return "\n".join(cleaned) if cleaned else None


def _tool_paths(rec: dict, session: Session) -> None:
    message = rec.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "tool_use":
            continue
        name, args = item.get("name"), item.get("input")
        if not isinstance(args, dict):
            continue
        ts = parse_ts(rec.get("timestamp"))
        if name in WRITE_TOOLS and isinstance(args.get(WRITE_TOOLS[name]), str):
            session.written_paths.append(args[WRITE_TOOLS[name]])
            if ts:
                session.writes.append((ts, args[WRITE_TOOLS[name]]))
        elif name in READ_TOOLS and isinstance(args.get(READ_TOOLS[name]), str):
            session.read_paths.append(args[READ_TOOLS[name]])
            if ts:
                session.reads.append((ts, args[READ_TOOLS[name]]))


def _one(values: set[str]) -> str | None:
    """The one recorded value; "conflict" (which matches no login) when records disagree."""
    if len(values) > 1:
        return "conflict"
    return next(iter(values), None)


def parse_claude(path: Path) -> Session | None:
    """Parse one top-level transcript. None when it holds no human prompt."""
    session = Session(vendor="claude", session_id=path.stem, path=path)
    titles: dict[str, str] = {}
    accounts: set[str] = set()
    orgs: set[str] = set()
    with path.open("rb") as f:  # read-only
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                session.parse_warnings += 1
                continue
            if not isinstance(rec, dict):
                session.parse_warnings += 1
                continue
            kind = rec.get("type")
            if isinstance(rec.get("sessionId"), str) and session.session_id == path.stem:
                session.session_id = rec["sessionId"]
            if isinstance(rec.get("cwd"), str) and rec["cwd"]:
                session.cwd = rec["cwd"]
            if kind == "relocated" and isinstance(rec.get("relocatedCwd"), str):
                session.cwd = rec["relocatedCwd"]
            if kind in ("user", "assistant") and isinstance(rec.get("gitBranch"), str):
                if rec["gitBranch"]:
                    session.branch = rec["gitBranch"]
            if kind == "user" and rec.get("entrypoint"):
                session.surface = surface_name(rec["entrypoint"])
            if kind == "user":
                text, ts = _human_text(rec), parse_ts(rec.get("timestamp"))
                if text is not None and ts is not None:
                    session.prompts.append(Prompt(ts=ts, text=text))
                elif text is not None:
                    session.parse_warnings += 1
            elif kind == "assistant" and not rec.get("isSidechain"):
                _tool_paths(rec, session)
            elif kind in TITLE_FIELDS:
                value = rec.get(TITLE_FIELDS[kind])
                if isinstance(value, str) and value.strip():
                    titles[kind] = value.strip()  # last value wins within a type
            elif kind == "bridge-session":
                if isinstance(rec.get("ownerAccountUuid"), str):
                    accounts.add(rec["ownerAccountUuid"])
                if isinstance(rec.get("ownerOrganizationUuid"), str):
                    orgs.add(rec["ownerOrganizationUuid"])
            elif kind == "artifact-autoreact-ledger" and isinstance(rec.get("accountUuid"), str):
                accounts.add(rec["accountUuid"])
            elif kind == "pr-link" and isinstance(rec.get("prUrl"), str):
                session.pr_url = rec["prUrl"]
    session.account_uuid, session.org_uuid = _one(accounts), _one(orgs)
    for kind, _ in TITLE_ORDER:
        if kind in titles:
            session.seed = Seed(text=titles[kind], source=kind)
            break
    return session if session.prompts else None
