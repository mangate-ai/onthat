"""A system notification for an automatic share, when the person turned them on (`onthat
settings notify on`).

macOS posts it with osascript, Linux with notify-send when it is installed, other systems not
at all. The text goes in only as an argument, never into the script. The notifier is started
without waiting for it, and a failure to start it is ignored: a notification never fails or
delays the share it reports.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable

OSASCRIPT = [
    "/usr/bin/osascript",
    "-e",
    "on run argv",
    "-e",
    'display notification (item 1 of argv) with title "Onthat"',
    "-e",
    "end run",
    "--",
]
_spawn = subprocess.Popen  # tests replace it


def post(
    message: str,
    *,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
) -> None:
    """Post `message` as a notification titled Onthat, if this system has a way to."""
    if platform == "darwin":
        argv = [*OSASCRIPT, message]
    elif platform.startswith("linux") and (notify_send := which("notify-send")):
        argv = [notify_send, "Onthat", message]
    else:
        return
    quiet = subprocess.DEVNULL
    try:
        _spawn(argv, stdin=quiet, stdout=quiet, stderr=quiet, start_new_session=True)
    except (OSError, ValueError):  # no such binary, or a text the OS can't pass as an argument
        pass
