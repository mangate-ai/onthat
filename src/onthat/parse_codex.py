"""Codex rollout -> Session.

Human turns come from event_msg.user_message when the thread has any; otherwise from
response_item{type:message, role:user} after dropping injected-context items. Guardian and
subagent threads are skipped. Written paths come from apply_patch headers inside tool-call
text; nothing else in a tool call is kept. Seeds come from session_index.jsonl thread_name,
never threads.title.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from onthat.session import Prompt, Seed, Session, parse_ts, surface_name

SKIP_THREAD_SOURCES = {"guardian_review", "subagent"}

# Items the app injects as user messages; dropped whole.
WRAPPER_TAGS = (
    "environment_context",
    "user_instructions",
    "recommended_plugins",
    "task-notification",
    "turn_aborted",
    "subagent_notification",
    "send_user_message_question_reply",
    "image",
)
# A context block the app prepends to the human's own text in the same item.
PREFIX_TAGS = ("in-app-browser-context",)
# Markdown-headed items the app injects as user messages; dropped whole.
INJECTED_HEADERS = ("# AGENTS.md instructions", "# Files mentioned by the user")

# apply_patch headers, after a real newline or the literal "\n" of a JS string. The path
# stops at a quote, newline or backslash, so a header built by string concatenation
# ("*** Update File: " + name) yields nothing rather than a fragment of code.
PATCH_HEADER = re.compile(
    r'(?:^|\n|\\n)[ \t]*\*\*\* (?:Add File|Update File|Delete File|Move to): ([^"\n\\]+)'
)


def _clean_item(text: str) -> str | None:
    s = text.lstrip()
    if s.startswith(INJECTED_HEADERS):
        return None
    for tag in PREFIX_TAGS:
        if s.startswith(f"<{tag}"):
            close = s.find(f"</{tag}>")
            if close < 0:
                return None
            s = s[close + len(tag) + 3 :].lstrip()
    for tag in WRAPPER_TAGS:
        # An image attachment is three items: "<image ...>", the image, a bare "</image>".
        if s.startswith(f"<{tag}>") or s.startswith(f"<{tag} ") or s.rstrip() == f"</{tag}>":
            return None
    return s if s.strip() else None


def _response_user_text(payload: dict) -> str | None:
    parts = []
    for item in payload.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "input_text":
            text = item.get("text")
            cleaned = _clean_item(text) if isinstance(text, str) else None
            if cleaned:
                parts.append(cleaned)
    return "\n".join(parts) if parts else None


def load_thread_names(codex_home: Path) -> dict[str, str]:
    """session_index.jsonl {id, thread_name, updated_at}; the last line per id wins."""
    names: dict[str, str] = {}
    index = codex_home / "session_index.jsonl"
    if not index.is_file():
        return names
    with index.open("rb") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("id"), str):
                name = rec.get("thread_name")
                if isinstance(name, str) and name.strip():
                    names[rec["id"]] = name.strip()
    return names


def parse_codex(path: Path, thread_names: dict[str, str]) -> Session | None:
    """Parse one rollout. None for guardian/subagent threads and threads with no human turn."""
    session = Session(vendor="codex", session_id=path.stem, path=path)
    events: list[Prompt] = []
    items: list[Prompt] = []
    seen_meta = False
    with path.open("rb") as f:  # read-only
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                session.parse_warnings += 1
                continue
            payload = rec.get("payload") if isinstance(rec, dict) else None
            if not isinstance(payload, dict):
                session.parse_warnings += 1
                continue
            kind, ptype = rec.get("type"), payload.get("type")
            if kind == "session_meta" and not seen_meta:
                seen_meta = True
                source = payload.get("source")
                if payload.get("thread_source") in SKIP_THREAD_SOURCES or (
                    isinstance(source, dict) and "subagent" in source
                ):
                    return None
                if isinstance(payload.get("id"), str):
                    session.session_id = payload["id"]
                if isinstance(payload.get("cwd"), str):
                    session.cwd = payload["cwd"]
                session.surface = surface_name(payload.get("originator"))
                git = payload.get("git")
                if isinstance(git, dict) and isinstance(git.get("branch"), str):
                    session.branch = git["branch"] or None
                continue
            ts = parse_ts(rec.get("timestamp"))
            if kind == "event_msg" and ptype == "user_message":
                text = payload.get("message")
                cleaned = _clean_item(text) if isinstance(text, str) else None
                if cleaned and ts:
                    events.append(Prompt(ts=ts, text=cleaned))
            elif kind == "response_item" and ptype == "message" and payload.get("role") == "user":
                text = _response_user_text(payload)
                if text and ts:
                    items.append(Prompt(ts=ts, text=text))
            elif kind == "response_item" and ptype in ("custom_tool_call", "function_call"):
                body = (
                    payload.get("input")
                    if ptype == "custom_tool_call"
                    else payload.get("arguments")
                )
                if isinstance(body, str):
                    patched = [p.strip() for p in PATCH_HEADER.findall(body)]
                    session.written_paths += patched
                    if ts:
                        session.writes += [(ts, p) for p in patched]
    session.prompts = events or items
    seed = thread_names.get(session.session_id)
    session.seed = Seed(text=seed, source="thread_name") if seed else None
    return session if session.prompts else None
