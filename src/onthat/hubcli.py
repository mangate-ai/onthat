"""`onthat hub ...`: join a team hub, share and unshare what you approve, sync, see status.

`serve` (the hub itself) lives in `onthat.hub` and is imported only when used, so the laptop
commands load none of the hub. Dispatch is the `HANDLERS` table at the end of the file.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import os
import re
import secrets
import socket
import ssl
import sys
import urllib.error
from collections.abc import Callable
from datetime import UTC, date, datetime
from functools import wraps
from pathlib import Path

from onthat.hubclient import (
    ACTIVE_DAYS,
    HUB_FILE,
    ITEMS_FILE,
    LINKS_TOLD_FILE,
    STAMP_FILE,
    STATE_FILE,
    TEAM_FILE,
    HubError,
    HubHTTP,
    HubLocal,
    LocalShare,
    kept_ticket,
    learn_issue,
    linear_approval,
    linear_workspace,
    link_line,
    link_question,
    link_state,
    linked_item,
    load_hub,
    load_proposal,
    load_shares,
    my_tickets,
    numbered_shares,
    opens_issue,
    own_issue,
    push,
    record_share,
    record_unshare,
    save_hub,
    save_shares,
    session_info,
    session_stage,
    sync,
    sync_state,
    team_view,
    tickets_on,
    urllib_transport,
)
from onthat.settings import OFF_FILE, never_patterns, sharing_lines, sharing_off
from onthat.shared import FIELD_TITLES, member_name_ok, project_key, repo_matches
from onthat.tickets import approval_lines, issue_lines, ticket_offer
from onthat.update import maybe_update, update_lines

JOIN_CODE = re.compile(r"ontj_[A-Za-z0-9_-]{16,64}")
EXIT_USAGE = 2
PRIVACY_PAGE = "https://github.com/mangate-ai/onthat/blob/main/docs/privacy.md"
FALLBACK_NAME = "member"  # shown for a name from the hub that fails the name check
CLEAR = "-"  # typed at an `onthat hub share` prompt: the field is cleared
# What a joined laptop keeps besides hub.json. Your approved items come first: they are what
# must never reach a hub the user did not approve them for.
SYNC_FILES = (ITEMS_FILE, TEAM_FILE, STATE_FILE, STAMP_FILE, LINKS_TOLD_FILE)
# `onthat hub share` flags and the keys of the saved proposal `--last` loads.
FROM_LAST = {
    "session": "session_id",
    "headline": "headline",
    "details": "details",
    "learned": "pack",
    "project": "project",
    "update": "update_id",
    "related_to": "related_to",
}


def add_hub_parser(commands: argparse._SubParsersAction) -> None:
    hub = commands.add_parser("hub", help="share what you work on with your team (an Onthat hub)")
    sub = hub.add_subparsers(dest="hub_command", required=True)
    join = sub.add_parser("join", help="connect this laptop, with the join command you were given")
    join.add_argument("url", help="the hub's API address, e.g. https://hub-api.example.com")
    join.add_argument("code", help="the single-use join code (ontj_...)")
    join.add_argument("--label", help="this device's name on the Me page (default: machine ...)")
    sub.add_parser("status", help="your shared items, numbered, and the team view's state")
    share = sub.add_parser("share", help="share an item about a session; you edit and confirm it")
    share.add_argument("--session", help="the session id the item is about")
    share.add_argument(
        "--last", action="store_true", help="start from the proposal your agent could not share"
    )
    share.add_argument("--headline", help="proposed headline")
    share.add_argument("--details", help="proposed details (up to 3 sentences)")
    share.add_argument("--learned", help="proposed context pack: what you learned, one paragraph")
    share.add_argument("--project", help="proposed project")
    share.add_argument("--update", help="id of your shared item this replaces")
    share.add_argument("--related-to", help="id of a teammate's related item")
    unshare = sub.add_parser("unshare", help="take shared items back at once")
    which = unshare.add_mutually_exclusive_group(required=True)
    which.add_argument(
        "number", nargs="?", type=int, help="the item's number in `onthat hub status`"
    )
    which.add_argument("--all", action="store_true", help="every item shared from this laptop")
    s = sub.add_parser("sync", help="send your approved items and fetch the team's")
    s.add_argument("--background", action="store_true", help="silent; used by hooks and tools")
    sub.add_parser("leave", help="unshare everything from this laptop and revoke its token")
    serve = sub.add_parser("serve", help="run the hub (API and web listeners)")
    serve.add_argument("--config", type=Path, required=True, help="hub config (TOML)")
    serve.add_argument("--dev", action="store_true", help="local testing: 127.0.0.1, dev identity")
    ask = sub.add_parser(
        "ask", help="ask a local hub database a question, with ANTHROPIC_API_KEY (for testing)"
    )
    ask.add_argument("question")
    ask.add_argument("--db", type=Path, required=True, help="a hub database file")
    ask.add_argument("--claude-bin", type=Path, help="absolute path to the claude binary")
    invite = sub.add_parser("invite", help="on the hub's server: a join command for a teammate")
    invite.add_argument("email")
    invite.add_argument("--name", help="the name their work shows (default: from the email)")
    members = sub.add_parser("members", help="on the hub's server: who is on this hub")
    remove = sub.add_parser("remove", help="on the hub's server: remove someone and their items")
    remove.add_argument("email")
    remove.add_argument("--yes", action="store_true", help="do not ask first")
    for command in (invite, members, remove):
        command.add_argument("--config", type=Path, required=True, help="hub config (TOML)")


def run_hub(args: argparse.Namespace) -> int:
    return HANDLERS[args.hub_command](args)


_VERIFY_REASON = re.compile(r"[a-z0-9 ,()'-]{1,80}")


def _unreached(exc: BaseException) -> tuple[str, str]:
    """Why the hub was not reached, in Onthat's own fixed words, and a hint: never the error's
    own message, which could quote content. OpenSSL's certificate verdict is the exception:
    a short phrase from OpenSSL's own list, checked against _VERIFY_REASON."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        verdict = str(reason.verify_message or "")
        verdict = f" ({verdict})" if _VERIFY_REASON.fullmatch(verdict) else ""
        return (
            f": the hub's certificate is not trusted on this laptop{verdict}",
            "Onthat trusts the certificates this laptop's system trusts, as curl does: if your "
            "network inspects HTTPS, add its certificate to the system keychain.",
        )
    if isinstance(reason, ssl.SSLError):
        return ": a TLS error talking to the hub", ""
    if isinstance(reason, socket.gaierror):
        return ": could not look up the hub's address (DNS)", ""
    if isinstance(reason, TimeoutError):
        return ": the connection timed out", ""
    if isinstance(reason, ConnectionRefusedError):
        return ": the connection was refused", ""
    if isinstance(reason, OSError) and reason.errno in errno.errorcode:
        return f": network error {errno.errorcode[reason.errno]}", ""
    return "", ""


def _laptop(
    command: Callable[[argparse.Namespace, Path, datetime], int],
) -> Callable[[argparse.Namespace], int]:
    """A laptop command: gets ~ and the time; a failure is exit 1 with the code or type only."""

    @wraps(command)
    def run(args: argparse.Namespace) -> int:
        try:
            return command(args, Path.home(), datetime.now(UTC))
        except HubError as err:
            print(f"onthat hub {args.hub_command}: the hub refused ({err.error})", file=sys.stderr)
        except Exception as exc:  # the type, and why in fixed words: a message could quote content
            why, hint = _unreached(exc)
            print(
                f"onthat hub {args.hub_command}: failed ({type(exc).__name__}{why})",
                file=sys.stderr,
            )
            if hint:
                print(hint, file=sys.stderr)
        return 1

    return run


def _serve(args: argparse.Namespace) -> int:
    from onthat.hub.assistant import make_assistant
    from onthat.hub.serve import run_serve

    return run_serve(args, assistant_factory=make_assistant)


def _ask(args: argparse.Namespace) -> int:
    from onthat.hub.assistant import answer_lines, ask_local

    db = args.db.expanduser()
    if not db.is_file():
        print("onthat hub ask: no hub database at that path", file=sys.stderr)
        return EXIT_USAGE
    try:
        answer, today = ask_local(
            args.question,
            db=db,
            claude_bin=args.claude_bin,
            api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
            home=Path.home(),
        )
    except Exception as exc:  # the type only: a message could quote content
        print(f"onthat hub ask: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    if answer.error:
        print(f"onthat hub ask: no answer ({answer.error})", file=sys.stderr)
        return 1
    print("\n".join(answer_lines(answer, today)))
    return 0


def _on_the_server(args: argparse.Namespace) -> int:
    from onthat.hub.members import run_members

    return run_members(args)


def _forget(home: Path, *files: Path) -> None:
    for rel in files:
        (home / rel).unlink(missing_ok=True)


def _numbered(home: Path) -> list[LocalShare]:
    """Your shared items in `status` order (1..N): by project, then headline."""
    return numbered_shares(home)


def _recency(active_on: str | None, today: date) -> str:
    if active_on is None:
        return "session not found, not sent"
    days = (today - date.fromisoformat(active_on)).days
    if days > ACTIVE_DAYS:
        return f"{days} days ago, off the board"
    return {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")


# Why the hub did not take the set, by the error code sync reports. too_many_items (413) and
# too_many_pushes (429) are the hub's own codes for a set it refuses and a push too soon.
_HUB_SAID = {
    "unauthorized": " Not sent: the hub no longer accepts this laptop ({}). Join again from the "
    "hub's Join page.",
    "not_joined": " Not sent: this laptop has not joined a hub.",
    "too_large": " Not sent: the hub refused your shared items as too large ({}). Unshare some "
    "(onthat hub status), then run onthat hub sync.",
    "rate_limited": " Not sent yet: the hub asked this laptop to wait ({}). Run onthat hub sync "
    "in a minute.",
}
_HUB_SAID["too_many_items"] = _HUB_SAID["too_large"]
_HUB_SAID["too_many_pushes"] = _HUB_SAID["rate_limited"]


def _not_sent(result: dict) -> str:
    """Why a share or unshare is not on the hub yet. Only an unreached hub is simply sent by
    the next sync; the hub's refusals each need something else."""
    error = result["error"]
    if error is None:
        return ""
    if error in _HUB_SAID:
        return _HUB_SAID[error].format(error)
    if error[:1].isupper():  # an exception type (sync reports no message), e.g. URLError
        return f" The hub was not reached ({error}); the next sync sends it."
    return f" Not sent: the hub answered with an error ({error}). Run onthat hub sync to try again."


def _shown_name(name: str) -> str:
    """The member name the hub sent, or FALLBACK_NAME when it fails the name check."""
    return name if member_name_ok(name) else FALLBACK_NAME


def _leave_old_device(home: Path, new_url: str, now: datetime) -> list[str]:
    """Joining again: take the device this laptop already is off its hub, with its own token,
    as `leave` does: every share is unshared and pushed first, so the packs kept after those
    items left the board go too. Otherwise its items stay there, and
    every re-share comes back "taken". Best effort: a 401 means the device is gone already.

    Returns the ids whose unshare did not reach the hub when the new device joins the same
    hub: it is the same member, so its first push deletes their kept packs."""
    old = load_hub(home)
    if old is None:
        return []
    record_unshare(home, None)
    with contextlib.suppress(Exception):
        http = HubHTTP(urllib_transport(old.url), old.token)
        with contextlib.suppress(Exception):  # what is not sent waits in `unshared`
            push(home, http, now)
        http.leave()
    _, pending = load_shares(home)
    return pending if old.url == new_url else []


@_laptop
def _join(args: argparse.Namespace, home: Path, now: datetime) -> int:
    if not JOIN_CODE.fullmatch(args.code):
        print("onthat hub join: that is not a join code (ontj_...)", file=sys.stderr)
        return EXIT_USAGE
    try:
        transport = urllib_transport(args.url)
    except ValueError:
        print("onthat hub join: the hub URL must start with https://", file=sys.stderr)
        return EXIT_USAGE
    label = args.label or f"machine {secrets.token_hex(2)}"
    try:
        reply = HubHTTP(transport).join(args.code, label)
    except HubError as err:
        if err.status != 410:
            raise
        print("onthat hub join: this code was used or expired; make a new one", file=sys.stderr)
        return 1
    token, name = reply.get("token"), reply.get("name")
    if not (isinstance(token, str) and token.startswith("ont_") and isinstance(name, str)):
        print("onthat hub join: the hub's reply was not understood", file=sys.stderr)
        return 1
    name = _shown_name(name)  # the hub's text, printed here and by status
    url = args.url.rstrip("/")
    pending = _leave_old_device(home, url, now)  # after the new device exists, before hub.json
    _forget(home, *SYNC_FILES)  # a fresh start: nothing is shared until you approve an item
    if pending:  # the new device's first push takes these back
        save_shares(home, {}, pending)
    try:
        save_hub(home, HubLocal(url=url, token=token, label=label, name=name))
    except TimeoutError:  # a push held the lock; this code is spent, so a new one is needed
        print(
            "onthat hub join: another onthat hub command was busy; make a new join code and "
            "join again",
            file=sys.stderr,
        )
        return 1
    result = sync(home, now)  # fetches the team view; there is nothing of yours to send yet
    print(f"Joined as {name} ({label}). Nothing is shared until you approve an item.")
    print(f"What can be shared, and who can read it: {PRIVACY_PAGE}")
    if result["error"] is not None:
        print(f"The team view was not fetched ({result['error']}); the next sync will.")
    return 0


@_laptop
def _status(args: argparse.Namespace, home: Path, now: datetime) -> int:
    hub = load_hub(home)
    if hub is None:
        print("Not joined. Get a join command from whoever runs your hub, or from its Join page.")
        return 0
    view, team = team_view(home, now)
    print(f"Joined {hub.url} as {_shown_name(hub.name)} ({hub.label}).")
    print("\n".join(sharing_lines(home) + update_lines(home)))
    if view["status"] == "removed":
        print("This laptop was removed from the hub. Join again from the hub's Join page.")
    elif view["status"] == "ok":
        print(f"Team view: {len(team)} item(s) from teammates, as of {view['as_of']}.")
    else:
        print(f"Team view: stale (last fetched {view['as_of'] or 'never'}).")
    shares = _numbered(home)
    print("Your shared items:" if shares else "You share nothing yet.")
    today = now.astimezone().date()
    project = None
    for n, share in enumerate(shares, 1):
        if project_key(share.project) != project:  # one heading per project, in any case
            project = project_key(share.project)
            print(share.project)
        active_on = session_info(home, share.session_id, now=now)[2]
        repo = share.repo or "no repo"
        print(f"  {n}. {share.headline} · {repo} · {_recency(active_on, today)}")
    state = sync_state(home)
    raw = state.get("rejected")
    rejected = {
        r["id"]: r["reason"]
        for r in (raw if isinstance(raw, list) else [])
        if isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("reason"), str)
    }
    for n, share in enumerate(shares, 1):
        if share.id in rejected:
            why = "" if rejected[share.id] == "rejected" else f" ({rejected[share.id]})"
            print(f"Item {n} was rejected by the hub{why}.")
    _, unshared = load_shares(home)
    if unshared:
        print(f"{len(unshared)} unshared item(s) not yet removed on the hub.")
    if state.get("error"):
        print(f"Last sync failed ({state['error']}); changes wait for the next sync.")
    return 0


def _ticket_lines(
    home: Path, share: LocalShare, session_id: str, team_line: str, default: str
) -> str:
    """What an update of `share`, an item on a ticket, does in Linear: what
    the hub says of its link (the ticket it updates, or that it stopped), or nothing from a
    hub that sends no links (tickets off: it writes nothing for the item then)."""
    if not tickets_on(home):
        return ""
    offer = ticket_offer(
        proposed=(),
        branch="",
        mine=my_tickets(home),
        declined=share.declined,
        state=link_state(home, share.id, share.linear),
        current=share.linear,
        default=default,
        auto=True,
    )
    stage = session_stage(home, session_id)
    workspace = linear_workspace(home)
    lines = approval_lines(
        offer, stage=stage, workspace=workspace, team_line=team_line, last=share.stage
    )
    return "\n".join(lines)


@_laptop
def _share(args: argparse.Namespace, home: Path, now: datetime) -> int:
    if not sys.stdin.isatty():
        print("onthat hub share: needs a terminal (you edit and confirm the item)", file=sys.stderr)
        return EXIT_USAGE
    hub = load_hub(home)
    if hub is None:
        print("onthat hub share: not joined (onthat hub join ...)", file=sys.stderr)
        return 1
    if sharing_off(home):
        print(f"onthat hub share: sharing is off (~/{OFF_FILE} exists)", file=sys.stderr)
        return 1
    last = load_proposal(home) if args.last else {}
    if last is None:
        print("onthat hub share: no saved proposal (onthat_share saves one)", file=sys.stderr)
        return 1
    for flag, key in FROM_LAST.items():  # a flag overrides the saved proposal
        if getattr(args, flag) is None:
            setattr(args, flag, last.get(key, ""))
    if not args.session:
        print("onthat hub share: pass --session or --last", file=sys.stderr)
        return EXIT_USAGE
    vendor, repo, _ = session_info(home, args.session, now=now)
    if vendor is None:
        print("onthat hub share: no Claude Code or Codex session with that id", file=sys.stderr)
        return 1
    if repo_matches(repo, never_patterns(home)):
        print(
            f"onthat hub share: {repo} is never shared with Onthat (see onthat hub status)",
            file=sys.stderr,
        )
        return 1
    replaces = load_shares(home)[0].get(args.update) if args.update else None
    if args.update and replaces is None:
        print("onthat hub share: no shared item with that id (onthat hub status)", file=sys.stderr)
        return 1
    if replaces is not None and replaces.session_id != args.session:
        print(
            "onthat hub share: that item is about another session; share a new item instead",
            file=sys.stderr,
        )
        return 1
    proposal = {key: getattr(args, key) for key in FIELD_TITLES}
    if replaces is not None and not proposal["learned"]:
        proposal["learned"] = replaces.pack  # an update keeps its pack unless cleared
    personal = last.get("personal") == "yes"  # the agent marked it personal
    if personal:
        print("This looks personal.")
    print("Share this with your team?")
    for key, title in FIELD_TITLES.items():
        print(f"{title}: {proposal[key] or '(empty)'}")
    print(f"Repo: {repo or 'none'}")
    # where Linear also gets it
    learn_issue(home, replaces, now, lambda: HubHTTP(urllib_transport(hub.url), hub.token))
    also, linear = linear_approval(home, new=opens_issue(replaces))
    if kept_ticket(replaces):  # this approval offers no ticket: the item stays on its own
        also, linear = _ticket_lines(home, replaces, args.session, also, linear), None
    elif replaces is not None and (number := own_issue(home, replaces.id, replaces.linear)):
        also = "\n".join(issue_lines(number, linear_workspace(home)))  # rewritten where it is
    if also:
        print(also)
    if replaces is not None:
        print(f"It replaces: {replaces.headline} (repo: {replaces.repo or 'none'})")
    related_to = ""
    link = linked_item(home, args.related_to, now)
    if link is None and replaces is not None:  # replaces is this session's item (checked above)
        link = linked_item(home, replaces.related_to, now)
    if link is not None:  # teammate text from team.json, checked again on this read
        print(link_line(link))
        tell = input(f"{link_question(link)}? [Y/n] ").strip().lower()
        related_to = link["id"] if tell in ("", "y", "yes") else ""
    # Enter sends what was shown; personal work shares only on a clear y or e
    answer = input("Send? [y/N/e] " if personal else "Send? [Y/n/e] ").strip().lower()
    if answer in ("n", "no") or (personal and answer not in ("y", "yes", "e", "edit")):
        print("Not shared.")
        return 0
    fields = dict(proposal)
    if answer in ("e", "edit"):  # each field once, then it sends
        print(f"Type a new value, press Enter to keep it, or type {CLEAR} to clear it.")
        for key, title in FIELD_TITLES.items():
            typed = input(f"{title} > ").strip()
            fields[key] = "" if typed == CLEAR else (typed or proposal[key])
    pack = fields.pop("learned")
    share, reasons = record_share(
        home,
        **fields,
        session_id=args.session,
        update_id=args.update or None,
        now=now,
        pack=pack,
        related_to=related_to,
        # what the line above named, whatever a sync brought since; None for an item on a
        # ticket, which record_share keeps there
        linear=linear,
    )
    if share is None:
        print(f"Not shared: {', '.join(reasons)}.")
        return 1
    print(f"Shared ({share.id}).{_not_sent(sync(home, now))}")
    return 0


@_laptop
def _unshare(args: argparse.Namespace, home: Path, now: datetime) -> int:
    ids = None
    if not args.all:
        shares = _numbered(home)
        if not 1 <= args.number <= len(shares):
            print(
                f"onthat hub unshare: no item {args.number} (see onthat hub status)",
                file=sys.stderr,
            )
            return EXIT_USAGE
        ids = [shares[args.number - 1].id]
    removed = record_unshare(home, ids)
    print(f"Unshared {len(removed)} item(s).{_not_sent(sync(home, now))}")
    return 0


@_laptop
def _sync(args: argparse.Namespace, home: Path, now: datetime) -> int:
    if args.background:  # used by hooks and tools: silent; the next trigger retries
        with contextlib.suppress(Exception):
            sync(home, now)
        # last: an update replaces the environment this process runs from
        maybe_update(home, now, Path(sys.executable).with_name("onthat"))
        return 0
    result = sync(home, now)
    if result["error"] is not None:
        print(f"onthat hub sync: failed ({result['error']})", file=sys.stderr)
        return 1
    print("Synced." + (" Your items were sent." if result["pushed"] else ""))
    return 0


@_laptop
def _leave(args: argparse.Namespace, home: Path, now: datetime) -> int:
    hub = load_hub(home)
    if hub is None:
        print("Not joined.")
        return 0
    http = HubHTTP(urllib_transport(hub.url), hub.token)
    record_unshare(home, None)  # unshared, not just dropped: their kept packs go too
    try:
        push(home, http, now)
        http.leave()  # the hub drops the device
    except HubError as err:
        if err.status != 401:  # 401: already removed there
            raise
    _forget(home, *SYNC_FILES, HUB_FILE)  # hub.json last: a failure part-way can be retried
    print("Left: this laptop's items are unshared and its token is revoked.")
    return 0


# `onthat hub <command>` -> handler(args) -> exit code.
HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "join": _join,
    "status": _status,
    "share": _share,
    "unshare": _unshare,
    "sync": _sync,
    "leave": _leave,
    "serve": _serve,
    "ask": _ask,
    "invite": _on_the_server,
    "members": _on_the_server,
    "remove": _on_the_server,
}
