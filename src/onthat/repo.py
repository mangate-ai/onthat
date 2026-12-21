"""Which repo an effort is in: where its files are, named by the repo's git remote.

Not the folder the session happened to start in (a session can move between repos, and a
worktree folder can have any name).
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path

from onthat.session import Session

WRITE_WEIGHT, READ_WEIGHT = 3, 1  # where an effort writes says more than where it reads
_REMOTE = re.compile(r"[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$")  # owner/name, never credentials


def repo_root(cwd: str | None) -> Path | None:
    """The nearest directory at or above cwd that holds .git (a stat, nothing else)."""
    if not cwd:
        return None
    start = Path(cwd)
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def effort_root(session: Session) -> Path | None:
    """The repo most of the effort's absolute file touches are in; else the session's cwd."""
    votes: Counter[Path] = Counter()
    for paths, weight in ((session.written_paths, WRITE_WEIGHT), (session.read_paths, READ_WEIGHT)):
        for p in paths:
            if os.path.isabs(p) and (root := repo_root(os.path.dirname(p))):
                votes[root] += weight
    if votes:
        return votes.most_common(1)[0][0]
    return repo_root(session.cwd)


@lru_cache(maxsize=256)
def remote_name(root: Path) -> str | None:
    """ "owner/name" from the origin remote (git config only, no network), or None."""
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=5,
            env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "")},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = _REMOTE.search(out.stdout.strip())
    return match.group(1) if match else None


def repo_label(root: Path | None) -> str | None:
    """The remote's owner/name when there is one, else the folder name."""
    if root is None:
        return None
    return remote_name(root) or root.name
