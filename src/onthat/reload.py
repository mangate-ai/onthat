"""`onthat reload`: stop the Onthat MCP servers that run older code than is installed.

Each agent session runs its own long-lived `onthat mcp`, started when the session opened, so
an upgrade reaches it only once that process is gone. Claude Code then starts a fresh one at
the session's next Onthat call; Codex does not (its chat reports "Transport closed" until a
new chat or an app restart), nor may any other agent. So a stale server is stopped only when
its parent's executable is `claude`; the others are left running and reported. A server is
stale when it started before the newest `.py` file of the installed onthat package changed.
Servers are found with `ps` (macOS and Linux) by their exact command: `<dir>/onthat mcp`, or a
python running `<dir>/onthat mcp`; the parent is looked up by ppid in the same listing. Only
this user's servers count: another user's runs code this install's mtime says nothing about.
ps runs in the C locale, since a localized start time (e.g. "Mi. 14 Okt.") cannot be parsed.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import onthat

PS = ["ps", "-axo", "pid=,ppid=,uid=,lstart=,command="]
LSTART = "%a %b %d %H:%M:%S %Y"  # e.g. "Mon Oct 12 10:54:32 2026", local time


def installed_mtime() -> float:
    """When the installed onthat code last changed: its newest .py file's mtime."""
    return max(p.stat().st_mtime for p in Path(onthat.__file__).parent.rglob("*.py"))


def _is_server(command: str) -> bool:
    words = command.split()
    if len(words) == 3 and Path(words[0]).name.startswith("python"):
        words = words[1:]  # a venv's console script, as `.venv/bin/python3 .venv/bin/onthat`
    return len(words) == 2 and Path(words[0]).name == "onthat" and words[1] == "mcp"


def _executable(command: str) -> str:
    """The basename of a command's executable. Its path may hold spaces ("Application
    Support/..."): a following word continues it while it holds a `/` and starts with
    neither `/` nor `-`, so `node /x/claude` stays node and `codex -c a=/b` stays codex."""
    words = command.split()
    path = words[0] if words else ""
    for word in words[1:]:
        if "/" not in word or word.startswith(("/", "-")):
            break
        path = f"{path} {word}"
    return Path(path).name


@dataclass
class Stale:
    """This user's servers, by what `onthat reload` does with them."""

    stop: list[int] = field(default_factory=list)  # under Claude Code, which restarts them
    codex: list[int] = field(default_factory=list)  # under Codex, which does not
    other: list[int] = field(default_factory=list)  # under any other or a missing parent
    unread: list[int] = field(default_factory=list)  # start time unreadable


def stale_servers(ps_output: str, changed: float, own: tuple[int, int], uid: int) -> Stale:
    """This user's servers that started at or before `changed`, by their parent's executable,
    and those whose start is unread."""
    rows, parents = [], {}
    for line in ps_output.splitlines():
        parts = line.split(None, 8)  # pid, ppid, uid, 5 lstart fields, command
        if len(parts) < 9:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        parents[pid] = parts[8]
        rows.append((pid, ppid, parts))
    found = Stale()
    for pid, ppid, parts in rows:
        if parts[2] != str(uid) or not _is_server(parts[8]) or pid in own:
            continue
        try:
            started = datetime.strptime(" ".join(parts[3:8]), LSTART).timestamp()
        except ValueError:
            found.unread.append(pid)
            continue
        if started > changed:  # whole seconds: a tie counts as stale
            continue
        agent = _executable(parents[ppid]) if ppid in parents else ""
        {"claude": found.stop, "codex": found.codex}.get(agent, found.other).append(pid)
    return found


def run_reload(
    *,
    ps_output: str | None = None,
    code_changed: float | None = None,
    kill: Callable[[int, int], None] = os.kill,
    own: tuple[int, int] | None = None,
    uid: int | None = None,
) -> int:
    if ps_output is None:
        if os.name == "nt" or not shutil.which("ps"):
            print("onthat reload is not supported here (no ps): restart your agent sessions.")
            return 0
        env = {**os.environ, "LC_ALL": "C"}  # lstart in English, as LSTART expects
        ps_output = subprocess.run(PS, capture_output=True, text=True, check=True, env=env).stdout
    changed = installed_mtime() if code_changed is None else code_changed
    found = stale_servers(
        ps_output,
        changed,
        own or (os.getpid(), os.getppid()),
        os.getuid() if uid is None else uid,
    )
    unread = found.unread
    stopped, denied = [], []
    for pid in found.stop:
        try:
            kill(pid, signal.SIGTERM)
        except ProcessLookupError:  # it exited on its own: nothing left to reload
            continue
        except PermissionError:
            denied.append(pid)
            continue
        stopped.append(pid)
    if stopped:
        print(
            f"Reloaded {len(stopped)} Onthat server(s): each session picks up the new code at "
            "its next Onthat call."
        )
    if denied:
        print(f"Could not stop Onthat server(s), permission denied: {', '.join(map(str, denied))}")
    if unread:
        print(
            "Left running: could not read the start time of Onthat server(s) "
            f"{', '.join(map(str, unread))}; restart their sessions to load the new code."
        )
    if found.codex:
        print(
            f"{len(found.codex)} Codex chat(s) still run older Onthat code: start a new chat or "
            "restart the Codex app to use it."
        )
    if found.other:
        print(
            f"{len(found.other)} other Onthat server(s) run older code and were left running: "
            "restart the agent that started them."
        )
    if not (stopped or denied or unread or found.codex or found.other):
        print("Nothing to reload: every Onthat server runs the current code.")
    return 1 if denied or unread else 0
