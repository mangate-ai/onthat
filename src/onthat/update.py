"""Auto-update: move this laptop's Onthat to the commit its hub last deployed healthy.

The hub names a commit (`onthat_commit` in its items reply, from its refs/onthat/deployed). The
laptop installs it only from the git url its own install recorded (direct_url.json), and only
when git says the commit is on that repo's main and newer than the installed one: a hub can
neither choose the source nor send a laptop to an unreviewed or older commit. An editable or
local install never updates.

A background sync runs it, one at a time (flock). A commit that failed is tried again after
1 h, 6 h, then every 24 h; a new commit from the hub is tried at the next sync. After the
install the new `onthat` must answer `onthat hub status` and import its hook and MCP server,
or the previous commit goes back (checked the same way).
Every step is a separate process with a timeout, and ssh never prompts: the install replaces
the environment this module runs from, so nothing is imported after it starts.
`onthat settings update off` (~/.onthat/no-auto-update) stops it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path

NO_UPDATE_FILE = Path(".onthat/no-auto-update")
UPDATE_FILE = Path(".onthat/update.json")  # the last target, its attempts and result
UPDATE_LOCK = Path(".onthat/update.lock")
CHECK_REPO = Path(".onthat/update-check.git")  # a commits-only copy of the repo's main
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# a url uv and git are handed as one argument: what a git url needs, nothing a shell reads
URL_RE = re.compile(r"(?:ssh|https)://[A-Za-z0-9@:/._~%-]{1,200}")
BACKOFF = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))
DONE = ("ok", "older", "not_on_main", "yours_not_on_main")  # never retried, same target
SSH = "ssh -o BatchMode=yes -o ConnectTimeout=15"
UV_PLACES = (".local/bin/uv", ".cargo/bin/uv", "/opt/homebrew/bin/uv", "/usr/local/bin/uv")

Run = Callable[..., subprocess.CompletedProcess]


def installed() -> tuple[str, str] | None:
    """(git url, commit) this Onthat was installed from, or None for an editable, local or
    index install, which never auto-updates."""
    try:
        raw = json.loads(metadata.distribution("onthat").read_text("direct_url.json") or "")
    except (metadata.PackageNotFoundError, ValueError):
        return None
    vcs = raw.get("vcs_info") if isinstance(raw, dict) else None
    url, commit = raw.get("url") if isinstance(raw, dict) else None, (vcs or {}).get("commit_id")
    if not isinstance(vcs, dict) or vcs.get("vcs") != "git" or not isinstance(url, str):
        return None
    if not URL_RE.fullmatch(url) or not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        return None
    return url, commit


def hub_commit(home: Path) -> str | None:
    """The commit the hub said it runs, from the last pull (team.json), checked on read."""
    try:
        value = json.loads((home / ".onthat/team.json").read_text()).get("onthat_commit")
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and COMMIT_RE.fullmatch(value) else None


def auto_update_on(home: Path) -> bool:
    return not (home / NO_UPDATE_FILE).exists()


def set_auto_update(home: Path, on: bool) -> None:
    path = home / NO_UPDATE_FILE
    if on:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600)


def load_state(home: Path) -> dict:
    try:
        data = json.loads((home / UPDATE_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(home: Path, state: dict) -> None:
    path = home / UPDATE_FILE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, path)


def due(state: dict, target: str, now: datetime) -> bool:
    """Whether to try `target` now: a new target always; the same one again only after a
    failure, once its backoff has passed."""
    if state.get("target") != target:
        return True
    if state.get("result") in DONE:
        return False
    attempts = state.get("attempts")
    try:
        last = datetime.fromisoformat(state["last_attempt"])
    except (KeyError, TypeError, ValueError):
        return True
    wait = BACKOFF[min(attempts if isinstance(attempts, int) and attempts > 0 else 1, 3) - 1]
    return now - last >= wait


def find_uv(home: Path) -> str | None:
    """uv from its usual install places first (a hook's PATH may lack them, or find a shim
    that depends on the folder), then PATH."""
    for place in UV_PLACES:
        path = Path(place) if place.startswith("/") else home / place
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return shutil.which("uv")


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GIT_SSH_COMMAND", SSH)  # a missing agent or host key fails, never waits
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"  # an unknown commit fails here, never fetched by its id
    return env


def _ok(run: Run, argv: list[str], timeout: float, env: dict[str, str]) -> int:
    """The exit code, or -1 for a step that did not finish or could not start."""
    try:
        quiet = subprocess.DEVNULL
        done = run(argv, stdin=quiet, stdout=quiet, stderr=quiet, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError):
        return -1
    return done.returncode


def _on_main(home: Path, url: str, target: str, current: str, run: Run, env: dict) -> str:
    """ "newer" only when a commits-only copy of the repo's main shows `target` is on main and
    this laptop's commit is an ancestor of it. Only git's own "no" (exit 1) is final:
    "not_on_main" for the target, "older" for a target behind or beside this laptop's commit
    (a pushed branch build included), "yours_not_on_main" for a laptop on a commit the repo
    does not have (a local build). Anything
    else ("fetch_failed", "check_failed", "no_git") is tried again later."""
    git = shutil.which("git")
    if git is None:
        return "no_git"
    repo = str(home / CHECK_REPO)
    if not (home / CHECK_REPO).is_dir():
        clone = [git, "clone", "-q", "--bare", "--filter=tree:0", url, repo]
        if _ok(run, clone, 120, env) != 0:
            return "fetch_failed"
    else:
        _ok(run, [git, "-C", repo, "remote", "set-url", "origin", url], 30, env)
    fetch = [git, "-C", repo, "fetch", "-q", "--filter=tree:0", "origin"]
    if _ok(run, [*fetch, "+refs/heads/main:refs/heads/main"], 120, env) != 0:
        return "fetch_failed"
    ancestor = [git, "-C", repo, "merge-base", "--is-ancestor"]
    on_main = _ok(run, [*ancestor, target, "main"], 30, env)
    if on_main != 0:
        return "not_on_main" if on_main == 1 else "check_failed"
    ahead = _ok(run, [*ancestor, current, target], 30, env)
    if ahead == 0:
        return "newer"
    if ahead == 1:
        return "older"  # behind or beside this laptop's commit: never moved back
    known = _ok(run, [git, "-C", repo, "cat-file", "-e", current], 30, env)  # 1: not there
    return "yours_not_on_main" if known == 1 else "check_failed"


def maybe_update(
    home: Path, now: datetime, onthat_bin: Path, *, run: Run = subprocess.run
) -> str | None:
    """Update to the hub's commit when everything above allows it, or finish one whose
    install-agent failed. Returns the result it recorded, or None when it did not try. Never
    raises."""
    try:
        if not auto_update_on(home):
            return None
        source, target = installed(), hub_commit(home)
        if source is None or target is None:
            return None
        state = load_state(home)
        finish = target == source[1] and state.get("result") == "agent_failed"
        if (target == source[1] and not finish) or not due(state, target, now):
            return None
        lock = home / UPDATE_LOCK
        lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None  # another sync is updating
            state = load_state(home)
            if not due(state, target, now):
                return None
            attempts = state.get("attempts") if state.get("target") == target else 0
            attempts = (attempts if isinstance(attempts, int) and attempts > 0 else 0) + 1
            record = {"target": target, "from": source[1], "attempts": attempts}
            record["last_attempt"] = now.isoformat()
            # kept before the install: a laptop shut down mid-update shows it and backs off
            _save_state(home, record | {"result": "installing"})
            if finish:
                result = _agent(onthat_bin, run, _env())
            else:
                result = _update(home, source, target, onthat_bin, run)
            _save_state(home, record | {"result": result})
            return result
        finally:
            os.close(fd)  # closing releases the lock
    except Exception:  # an update never breaks the sync that ran it
        return None


def _still(commit: str) -> bool:
    """Whether this laptop still runs `commit`: someone may have installed by hand meanwhile."""
    found = installed()
    return found is not None and found[1] == commit


def _answers(onthat_bin: Path, run: Run, env: dict) -> bool:
    """The installed Onthat starts: its CLI answers, and its hook and MCP server import."""
    imports = "import onthat.hook, onthat.mcp_server, onthat.hubcli"
    python = str(onthat_bin.with_name("python"))
    return (
        _ok(run, [str(onthat_bin), "hub", "status"], 60, env) == 0
        and _ok(run, [python, "-c", imports], 60, env) == 0
    )


def _agent(onthat_bin: Path, run: Run, env: dict) -> str:
    ok = _ok(run, [str(onthat_bin), "install-agent", "--yes"], 300, env) == 0
    return "ok" if ok else "agent_failed"


def _update(home: Path, source: tuple[str, str], target: str, onthat_bin: Path, run: Run) -> str:
    url, current = source
    env = _env()
    where = _on_main(home, url, target, current, run, env)
    if where != "newer":
        return where
    uv = find_uv(home)
    if uv is None:
        return "no_uv"
    if not _still(current):
        return "changed_by_hand"
    installed_ok = _ok(run, [uv, "tool", "install", "--force", f"git+{url}@{target}"], 600, env)
    if not _answers(onthat_bin, run, env):
        if not _still(target) and not _still(current):
            return "changed_by_hand"  # someone installed by hand meanwhile: theirs stays
        _ok(run, [uv, "tool", "install", "--force", f"git+{url}@{current}"], 600, env)
        return "rolled_back" if _answers(onthat_bin, run, env) else "broken"
    if installed_ok != 0:
        return "install_failed"  # the old one still answers
    return _agent(onthat_bin, run, env)


RESULTS = {
    "ok": "updated",
    "older": "the hub runs an older version: not moved back",
    "not_on_main": "the hub's version is not on main: not installed",
    "yours_not_on_main": "this laptop runs a version the repo does not have: left as it is",
    "check_failed": "git could not compare the versions",
    "changed_by_hand": "Onthat was installed by hand meanwhile: left as it is",
    "installing": "interrupted (the laptop slept or shut down): tried again later",
    "fetch_failed": "could not reach the repo (git over ssh needs a key without a prompt)",
    "no_git": "git not found",
    "no_uv": "uv not found",
    "install_failed": "uv could not install it",
    "rolled_back": "the new version failed its check: put the previous one back",
    "broken": "the new version failed its check and the previous one could not be put back: "
    "reinstall from the hub's Setup page",
    "agent_failed": "installed, but onthat install-agent failed: run it by hand",
}


def update_lines(home: Path) -> list[str]:
    """What `onthat hub status` says about updates."""
    source = installed()
    if source is None:
        return ["Updates: not automatic for this install (editable or not from git)."]
    if not auto_update_on(home):
        return ["Updates: off. Turn them on: onthat settings update on"]
    hub = hub_commit(home)
    line = f"Updates: automatic. This laptop runs {source[1][:7]}"
    line += f", the hub {hub[:7]}." if hub else "; the hub has not said its version yet."
    lines = [line]
    state = load_state(home)
    result, target = state.get("result"), state.get("target")
    if isinstance(result, str) and isinstance(target, str) and result in RESULTS:
        when = str(state.get("last_attempt", ""))[:10]
        lines.append(f"Last update to {target[:7]} ({when}): {RESULTS[result]}.")
    return lines
