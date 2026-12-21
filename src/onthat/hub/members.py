"""`onthat hub invite`, `members` and `remove`: who is on a hub, from its own server.

A hub without web pages has no other way to add or remove anyone. The commands open the
database the hub's config names, beside the running hub, so nothing needs a restart.
"""

from __future__ import annotations

import argparse
import os
import pwd
import re
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from onthat.hub.config import HubConfig, load_config
from onthat.hub.iap import in_domain
from onthat.hub.store import Store
from onthat.hub.web import default_name
from onthat.hubclient import LOCAL_HOSTS
from onthat.shared import member_name_ok

INVITE_TTL = timedelta(hours=24)  # an invite travels by chat or mail; the web page's is 15 min
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
EXIT_USAGE = 2


def _refuse(args: argparse.Namespace, why: str) -> int:
    print(f"onthat hub {args.hub_command}: {why}", file=sys.stderr)
    return EXIT_USAGE


def _open(args: argparse.Namespace) -> tuple[HubConfig, Store] | int:
    """The config and its database, or the exit code of a refusal. The database is only ever
    opened as its owner: a file made here by root would lock the running hub out."""
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:  # a ValueError names the key, never its value
        why = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        return _refuse(args, f"cannot load {args.config} ({why})")
    if not cfg.db_path.is_file():
        return _refuse(args, f"no database at {cfg.db_path} yet: start the hub once first")
    if (owner := cfg.db_path.stat().st_uid) != os.geteuid():
        try:
            name = pwd.getpwuid(owner).pw_name
        except KeyError:
            name = str(owner)
        return _refuse(args, f"run it as the user the hub runs as: sudo -u {name} onthat hub …")
    return cfg, Store(cfg.db_path)


def _invite(args: argparse.Namespace, cfg: HubConfig, store: Store) -> int:
    email = args.email.strip().lower()
    if not EMAIL.fullmatch(email):
        return _refuse(args, "that is not an email address")
    if cfg.domains and not in_domain(email, cfg.domains):
        return _refuse(args, f"this hub takes only addresses at {', '.join(cfg.domains)}")
    if args.name is not None and not member_name_ok(args.name):
        return _refuse(args, "a name is letters, spaces and . ' - and starts with a letter")
    now, known = datetime.now(UTC), store.member_by_email(email)
    if known is not None and known.read_only:
        return _refuse(args, f"{known.name} joined read only: remove them first, then invite again")
    member = known or store.add_member(
        email, args.name or default_name(email), read_only=False, today=cfg.today(now)
    )
    code = store.create_join_code(member.id, now, INVITE_TTL)
    if known is None:
        print(f"{member.name} is invited. Send them this command:\n")
    else:
        print(f"{member.name} is a member already. This command adds another laptop:\n")
    join = f"onthat hub join {cfg.api_url} {code}"
    if urlsplit(cfg.api_url).hostname in LOCAL_HOSTS:  # a hub to try on the machine it runs on
        print(f"  {join}\n\nIt works once, within 24 hours, on this machine only.")
        return 0
    print(
        f"  uv tool install --force {cfg.install_source} && onthat install-agent --yes && {join}\n"
    )
    print("It works once, within 24 hours, and needs uv (https://docs.astral.sh/uv/).")
    if known is not None:
        print("On a laptop that already joined, it would take back what that laptop shared.")
    return 0


def _members(args: argparse.Namespace, cfg: HubConfig, store: Store) -> int:
    members = store.members()
    for m in members:
        laptops, items = len(store.devices(m.id)), len(store.items_of(m.id))
        what = "read only" if m.read_only else f"laptops: {laptops}, shared items: {items}"
        print(f"{m.name} <{m.email}>  {what}")
    if not members:
        print("No members yet. Add one: onthat hub invite EMAIL --config …")
    return 0


def _remove(args: argparse.Namespace, cfg: HubConfig, store: Store) -> int:
    member = store.member_by_email(args.email)
    if member is None:
        return _refuse(args, "no member has that email")
    if not args.yes:
        if not sys.stdin.isatty():
            return _refuse(args, "add --yes to remove someone without a terminal")
        print(f"This deletes {member.name}'s access and everything they shared, for good.")
        if input("Type yes to remove them: ").strip().lower() != "yes":
            print("Nothing was removed.")
            return 1
    store.remove_member(member.id)
    print(f"Removed {member.name} and everything they shared.")
    return 0


def run_members(args: argparse.Namespace) -> int:
    opened = _open(args)
    if isinstance(opened, int):
        return opened
    return {"invite": _invite, "members": _members, "remove": _remove}[args.hub_command](
        args, *opened
    )
