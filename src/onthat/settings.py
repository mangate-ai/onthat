"""This laptop's sharing settings, and `onthat settings share|never-share|notify
...`.

~/.onthat/settings.json holds `share` ("ask", the default, or "auto") and `auto_repos`, repo
patterns such as "Acme/*". Auto shares a session's item without asking only in a matching
repo; everything else asks. `never_repos` holds repos whose work is never sent
to Onthat; with the hub's own `never_share` list they add up. `notify` (off by default) also
posts a system notification for each automatic share. ~/.onthat/off, when it exists, stops all
sharing (unsharing still works). `onthat settings update on|off` turns auto-update (onthat.update)
on, the default, or off.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from onthat.hubclient import _read_json, _write_json, hub_never_share
from onthat.shared import repo_matches, repo_pattern_ok

SETTINGS_FILE = Path(".onthat/settings.json")
OFF_FILE = Path(".onthat/off")
EXIT_USAGE = 2


@dataclass(frozen=True)
class Settings:
    share: str = "ask"  # or "auto"
    auto_repos: tuple[str, ...] = ()
    never_repos: tuple[str, ...] = ()  # repos never sent to Onthat
    notify: bool = False  # a system notification for each automatic share


def load_settings(home: Path) -> Settings:
    """The settings, or the default (ask) when the file is missing or not in its shape. The
    well-formed never-share patterns are kept even then: they only hold work back. A file from
    before them has none; a malformed one is dropped and turns auto off. Notifications are on
    only for a `notify` of true, whatever the rest says."""
    raw = _read_json(home / SETTINGS_FILE)
    raw = raw if isinstance(raw, dict) else {}
    never = raw.get("never_repos", [])
    never = never if isinstance(never, list) else [None]
    notify = raw.get("notify") is True
    safe = Settings(never_repos=tuple(p for p in never if repo_pattern_ok(p)), notify=notify)
    repos = raw.get("auto_repos")
    if (
        raw.get("share") not in ("ask", "auto")
        or not isinstance(repos, list)
        or not all(isinstance(r, str) for r in repos)
        or len(safe.never_repos) < len(never)
    ):
        return safe
    return Settings(raw["share"], tuple(repos), safe.never_repos, notify)


def save_settings(home: Path, settings: Settings) -> None:
    data = {"share": settings.share, "auto_repos": settings.auto_repos}
    data |= {"never_repos": settings.never_repos, "notify": settings.notify}
    _write_json(home / SETTINGS_FILE, data)


def shares_automatically(settings: Settings, repo: str | None) -> bool:
    """True when auto is on and the session's repo (owner/name) matches a pattern, any case."""
    return settings.share == "auto" and repo_matches(repo, settings.auto_repos)


def never_patterns(home: Path) -> tuple[str, ...]:
    """The repo patterns whose work is never sent to Onthat: this laptop's and the hub's."""
    return load_settings(home).never_repos + hub_never_share(home)


def sharing_off(home: Path) -> bool:
    return (home / OFF_FILE).exists()


def sharing_lines(home: Path) -> list[str]:
    """What `onthat hub status` says of the setting."""
    settings = load_settings(home)
    lines = ["Sharing: ask (Onthat asks before each share)."]
    if settings.share == "auto":
        repos = ", ".join(settings.auto_repos)
        lines = [f"Sharing: automatic for {repos}; other repos and personal work ask."]
    lists = ((settings.never_repos, "this laptop"), (hub_never_share(home), "the hub"))
    if never := [f"{', '.join(repos)} ({where})" for repos, where in lists if repos]:
        lines.append(f"Never shared: {'; '.join(never)}.")
    if settings.notify:
        lines.append("Notifications: on (each automatic share posts one).")
    if sharing_off(home):
        lines.append(f"Sharing is off (~/{OFF_FILE} exists): nothing is shared until it is gone.")
    return lines


def add_settings_parser(commands: argparse._SubParsersAction) -> None:
    parser = commands.add_parser("settings", help="this laptop's sharing settings")
    sub = parser.add_subparsers(dest="setting", required=True)
    share = sub.add_parser("share", help="ask before each share (default) or share automatically")
    share.add_argument("mode", choices=["ask", "auto"])
    share.add_argument("--repos", nargs="+", help="for auto: repo patterns such as 'Acme/*'")
    never = sub.add_parser("never-share", help="repos whose work is never sent to Onthat")
    never.add_argument("patterns", nargs="+", metavar="PATTERN", help="e.g. 'Acme/secret-repo'")
    never.add_argument("--remove", action="store_true", help="remove these patterns instead")
    notify = sub.add_parser("notify", help="a system notification for each automatic share")
    notify.add_argument("state", choices=["on", "off"])
    update = sub.add_parser("update", help="update Onthat to the hub's version by itself (default)")
    update.add_argument("state", choices=["on", "off"])


def run_settings(args: argparse.Namespace, home: Path | None = None) -> int:
    home = home or Path.home()
    if args.setting == "never-share":
        return _set_never_share(home, args.patterns, remove=args.remove)
    if args.setting == "update":  # either way, no terminal or yes: it only changes this laptop
        from onthat.update import set_auto_update

        set_auto_update(home, args.state == "on")
        if args.state == "on":
            print("Updates: automatic. Onthat moves to the hub's version at a sync.")
        else:
            print("Updates: off. Update by hand from the hub's Setup page.")
        return 0
    settings = load_settings(home)  # never-share and notify kept whichever way sharing goes
    if args.setting == "notify":  # no terminal or yes: it only changes what this laptop shows
        save_settings(home, replace(settings, notify=args.state == "on"))
        if args.state == "on":
            print("Notifications: on. Each automatic share posts a system notification.")
        else:
            print("Notifications: off. Your agent's session still shows each automatic share.")
        return 0
    if args.mode == "ask":  # turning auto off works anywhere
        save_settings(home, replace(settings, share="ask", auto_repos=()))
        print("Sharing: ask. Onthat asks before each share.")
        return 0
    if not args.repos:
        print("onthat settings share auto: pass --repos, e.g. --repos 'Acme/*'", file=sys.stderr)
        return EXIT_USAGE
    if not sys.stdin.isatty():
        print("onthat settings share auto: needs a terminal (you confirm it)", file=sys.stderr)
        return EXIT_USAGE
    print(
        f"Onthat will share your agent's proposals for sessions in {', '.join(args.repos)} "
        "without asking, after its checks. Personal work and other repos still ask. Your "
        "agent's session shows each automatic share with the command to take it back."
    )
    if input("Type yes to turn it on: ").strip().lower() != "yes":
        print("Not changed.")
        return 1
    save_settings(home, replace(settings, share="auto", auto_repos=tuple(args.repos)))
    print(f"Sharing: automatic for {', '.join(args.repos)}. Turn it off: onthat settings share ask")
    return 0


def _set_never_share(home: Path, patterns: list[str], *, remove: bool) -> int:
    """Add or remove never-share patterns. No terminal or yes: adding only holds work back."""
    if bad := [p for p in patterns if not repo_pattern_ok(p)]:
        print(
            f"onthat settings never-share: {bad[0]!r} is not an owner/name pattern, "
            "e.g. 'Acme/secret-repo' or 'Acme/private-*'",
            file=sys.stderr,
        )
        return EXIT_USAGE
    settings = load_settings(home)
    given = {p.lower() for p in patterns}
    kept = [p for p in settings.never_repos if not remove or p.lower() not in given]
    for pattern in [] if remove else patterns:  # one of each, any case
        if pattern.lower() not in {k.lower() for k in kept}:
            kept.append(pattern)
    save_settings(home, replace(settings, never_repos=tuple(kept)))
    print(f"Never shared from this laptop: {', '.join(kept) or 'none'}.")
    if not remove:
        print("Onthat shares no work from there, and takes back what it shared at the next sync.")
    return 0
