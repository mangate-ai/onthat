"""Synthetic transcript builders. Shapes mirror real Claude Code 2.1.274 and Codex 0.153.4
records (key names and record types only). All text here is invented; never paste real
transcript content into this repo."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
MIN = timedelta(minutes=1)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def write_jsonl(path: Path, records: list[dict], mtime: datetime = NOW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


# ---- Claude Code -------------------------------------------------------------------

SID = "11111111-2222-3333-4444-555555555555"
CWD = "/work/demo-app"
_CLAUDE = {"sessionId": SID, "cwd": CWD, "gitBranch": "feat/hour-rounding", "isSidechain": False}


def c_user(text: str, at: datetime, **extra) -> dict:
    return _CLAUDE | {"type": "user", "entrypoint": "claude-desktop", "userType": "external",
                      "promptId": "p-1", "timestamp": iso(at), "uuid": "u-1", "parentUuid": None,
                      "message": {"role": "user", "content": text}} | extra  # fmt: skip


def c_blocks(at: datetime, *blocks: dict, **extra) -> dict:
    return c_user("", at, message={"role": "user", "content": list(blocks)}, **extra)


def _text(s: str) -> dict:
    return {"type": "text", "text": s}


def c_assistant(at: datetime, tools: list[tuple[str, dict]], text: str = "ASSISTANT-TEXT") -> dict:
    content = [{"type": "text", "text": text}]
    content += [{"type": "tool_use", "id": f"t{i}", "name": n, "input": a}
                for i, (n, a) in enumerate(tools)]  # fmt: skip
    message = {"role": "assistant", "model": "claude-x", "content": content,
               "usage": {"input_tokens": 1, "output_tokens": 1}}  # fmt: skip
    return _CLAUDE | {"type": "assistant", "timestamp": iso(at), "message": message}


def c_title(kind: str, text: str) -> dict:
    field = {"agent-name": "agentName", "custom-title": "customTitle", "ai-title": "aiTitle"}[kind]
    return {"type": kind, field: text, "sessionId": SID}


def claude_session(start: datetime = NOW - timedelta(days=2)) -> list[dict]:
    """A realistic mix: human prompts, injected records, titles, tools, account, PR link."""
    t, later = start, start + 3 * MIN
    path = f"{CWD}/src/app/times.py"
    edit = {"file_path": path, "old_string": "OLD", "new_string": "NEW", "replace_all": False}
    # fmt: off
    return [
        {"type": "queue-operation", "operation": "enqueue", "content": "QUEUED", "sessionId": SID,
         "timestamp": iso(t)},
        c_user("Round replay times down to the hour", t),
        c_title("custom-title", "Hour rounding for replay"),
        {"type": "bridge-session", "bridgeSessionId": "b1", "lastSequenceNum": 1, "sessionId": SID,
         "ownerAccountUuid": "acct-1111", "ownerOrganizationUuid": "org-2222"},
        c_assistant(t + MIN, [
            ("Read", {"file_path": path}), ("Edit", edit),
            ("Write", {"file_path": f"{CWD}/tests/test_times.py", "content": "FILE-CONTENT"}),
            ("Bash", {"command": "echo BASH-COMMAND", "description": "d"}),
        ]),
        c_blocks(t + 2 * MIN, {"type": "tool_result", "tool_use_id": "t1",
                               "content": "TOOL-OUTPUT"}, toolUseResult={"stdout": "x"}),
        c_user("<task-notification>INJECTED-NOTIFICATION</task-notification>", later,
               origin={"kind": "task-notification"}),
        c_user("<command-name>/rename</command-name>", later),
        c_user("META-TEXT", later, isMeta=True),
        c_user("SIDECHAIN-TEXT", later, isSidechain=True),
        c_user("COMPACT-SUMMARY", later, isCompactSummary=True, isVisibleInTranscriptOnly=True),
        c_user("SYSTEM-SOURCED", later, promptSource="system"),
        c_user("[Request interrupted by user]", later),
        c_blocks(later, _text("[Request interrupted by user for tool use]")),
        c_blocks(t + 4 * MIN, _text("Also cover the review file"),
                 _text("<system-reminder>REMINDER</system-reminder>"),
                 {"type": "image", "source": {"type": "base64", "data": "AAAA"}}),
        c_title("agent-name", "hour-rounding"),
        {"type": "pr-link", "prNumber": 7, "prRepository": "o/r", "sessionId": SID,
         "prUrl": "https://github.com/o/r/pull/7", "timestamp": iso(t)},
        c_user("Now make the tests pass", t + 5 * MIN),
        c_user("<artifact-view-context>VIEW-STATE</artifact-view-context>\nShip the review page",
               t + 6 * MIN),
        {"type": "last-prompt", "lastPrompt": "LAST-PROMPT", "sessionId": SID},
    ]
    # fmt: on


def make_claude_dir(root: Path, sessions: dict[str, list[dict]], mtime: datetime = NOW) -> Path:
    """root/projects/<slug>/<name>.jsonl for each session; returns root (a fake ~/.claude)."""
    for name, records in sessions.items():
        write_jsonl(root / "projects" / "-work-demo-app" / f"{name}.jsonl", records, mtime)
    return root


# ---- Codex -------------------------------------------------------------------------

TID = "019a0000-aaaa-bbbb-cccc-000000000001"


def x_rec(kind: str, at: datetime, payload: dict) -> dict:
    return {"timestamp": iso(at), "type": kind, "payload": payload}


def x_meta(at: datetime, thread_source: str | None = "user", tid: str = TID, **extra) -> dict:
    return x_rec("session_meta", at, {
        "id": tid, "session_id": tid, "timestamp": iso(at), "cwd": "/work/demo-app",
        "originator": "Codex Desktop", "cli_version": "0.153.4", "model_provider": "openai",
        "source": "vscode", "thread_source": thread_source, "history_mode": "paginated",
        "git": {"branch": "codex/fix-upload", "commit_hash": "abc", "repository_url": "u"},
        "base_instructions": {"text": "BASE-INSTRUCTIONS"},
    } | extra)  # fmt: skip


def x_user_item(at: datetime, *texts: str) -> dict:
    content = [{"type": "input_text", "text": t} for t in texts]
    return x_rec("response_item", at, {"type": "message", "role": "user", "content": content})


def codex_thread(start: datetime = NOW - timedelta(days=3)) -> list[dict]:
    t = start
    js_patch = (
        'await tools.apply_patch("*** Begin Patch\\n*** Update File: server/upload.py\\n'
        '@@\\n-OLD\\n+NEW\\n*** Add File: tests/test_upload.py\\n+X\\n*** End Patch")'
    )
    heredoc = (
        "apply_patch <<'EOF'\n*** Begin Patch\n*** Update File: server/upload.py\n"
        "*** Delete File: server/old.py\n*** End Patch\nEOF"
    )
    call = {"type": "custom_tool_call", "name": "exec", "call_id": "c1", "status": "completed"}
    reply = {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": "ASSISTANT-TEXT"}]}  # fmt: skip
    # fmt: off
    return [
        x_meta(t),
        x_user_item(t, "# AGENTS.md instructions for /work/demo-app\n\nAGENTS-BODY",
                    "<environment_context>\n  <cwd>/work</cwd>\n</environment_context>"),
        x_user_item(t + MIN, "Fix the upload retry dropping the last chunk"),
        x_rec("response_item", t + 2 * MIN, reply),
        x_rec("response_item", t + 3 * MIN, call | {"input": js_patch}),
        x_rec("response_item", t + 4 * MIN, call | {"input": heredoc}),
        x_rec("response_item", t + 4 * MIN,
              {"type": "custom_tool_call_output", "call_id": "c1", "output": "TOOL-OUTPUT"}),
        x_user_item(t + 5 * MIN, "<in-app-browser-context>BROWSER-STATE</in-app-browser-context>\n"
                    "Now check the page again"),
        x_user_item(t + 6 * MIN, "<task-notification>INJECTED</task-notification>"),
        x_rec("event_msg", t + 6 * MIN, {"type": "token_count", "info": None}),
    ]
    # fmt: on


def make_codex_home(
    root: Path, threads: dict[str, list[dict]], names: list[dict] | None = None, mtime=NOW
) -> Path:
    """root/sessions/2026/09/28/rollout-<ts>-<name>.jsonl plus session_index.jsonl."""
    day = root / "sessions" / "2026" / "09" / "28"
    for name, records in threads.items():
        write_jsonl(day / f"rollout-2026-09-28T10-00-00-{name}.jsonl", records, mtime)
    if names is not None:
        write_jsonl(root / "session_index.jsonl", names, mtime)
    return root
