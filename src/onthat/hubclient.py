"""The laptop side of the team hub: local hub files, the HTTP client, share and unshare, sync
(push your approved items, pull the team's), the background trigger and the team view.

Nothing here shares on its own: an item reaches the hub only through `record_share`, which
the share dialog or `onthat hub share` calls after the user approved it. Sync re-sends that
approved set with fresh `active_on` dates (taking back what came from a repo never sent to
Onthat) and pulls teammates' items, dropping any that fail `check_shared`: shared text is
untrusted wherever it is read.
"""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import truststore

from onthat.repo import repo_label, repo_root
from onthat.shared import (
    ID_RE,
    LINEAR_RE,
    LINK_STATE_RE,
    REPO_RE,
    STAGES,
    TEAM_KEY_RE,
    TICKET_RE,
    WORKSPACE_RE,
    Item,
    _iso_date,
    also_ask_bad_key,
    check_shared,
    destination_key,
    destination_line,
    item_from_wire,
    linear_destination,
    member_name_ok,
    new_item_id,
    pack_text,
    project_key,
    recency,
    repo_matches,
    repo_pattern_ok,
)

HUB_FILE = Path(".onthat/hub.json")
TEAM_FILE = Path(".onthat/team.json")
ITEMS_FILE = Path(".onthat/shared-items.json")
STAMP_FILE = Path(".onthat/hub-sync.stamp")
LOCK_FILE = Path(".onthat/hub-push.lock")
STATE_FILE = Path(".onthat/hub-state.json")  # last push (hash, time), rejections, last error
LINKS_TOLD_FILE = Path(".onthat/links-told.json")  # links onthat_check reported, newest last
# The hook's state (hook.main writes it): "commit:<sid>" and "pr:<sid>" give a share its stage.
HOOK_STATE_FILE = Path(".onthat/hook-state.json")
# The last proposal onthat_share could not share, for `onthat hub share --last`.
PROPOSAL_FILE = Path(".onthat/last-proposal.json")
# When an ask-in-app session last asked its user to share or unshare.
ASKED_FILE = Path(".onthat/asked.json")
ASK_WINDOW = timedelta(minutes=30)  # a confirmed call must follow its ask within this
ENTRYPOINT_LINES = 200  # how far into a transcript Onthat looks for the entrypoint
MAX_LINKS_TOLD = 200
SYNC_EVERY = timedelta(minutes=10)
STALE_AFTER = timedelta(minutes=30)
ACTIVE_DAYS = 14
REPUSH_AFTER = timedelta(hours=1)  # an unchanged set is re-sent hourly: a restored hub refills
LOCK_WAIT = 10.0
MAX_RETRY_AFTER = 30.0
MAX_RESPONSE = 8 * 1024 * 1024
MAX_PACKS = 500  # kept packs team.json holds: the hub sends at most this many, newest first
PACK_DAYS = 180  # as on the hub: a kept pack older than this is dropped here too
SCHEMA = "onthat.hub/v1"
LOCAL_HOSTS = ("localhost", "127.0.0.1")
_SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,64}")  # also keeps glob characters and ".." out
_ROLLOUT = re.compile(r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl")
_ENTRYPOINT = re.compile(r"[a-z0-9_.-]{1,40}")  # "cli", "claude-desktop", "sdk-py", ...
# Interactive UIs that cannot show Onthat's dialog, so the agent asks with its question card
ASK_IN_APP_ENTRYPOINTS = frozenset({"claude-desktop"})
CODEX_DESKTOP = "Codex Desktop"  # the originator the Codex desktop app's rollouts name
_CODE = re.compile(r"[a-z_:]{1,60}")  # hub error codes
_COMMIT = re.compile(r"[0-9a-f]{40}")  # a git commit, as the hub names its version
_REASON = re.compile(r"[a-z_:.,]{1,300}")  # a rejection: the hub's reasons, comma-joined
_UNKNOWN_REASON = "rejected"  # held all the same when the hub's reasons are not in that shape
_sleep = time.sleep  # tests replace it

Transport = Callable[[str, str, dict | None, dict[str, str]], tuple[int, dict, dict[str, str]]]


# ---- private files under ~/.onthat ------------------------------------------------------


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError, RecursionError):
        return None


def _parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


@contextmanager
def _push_lock(home: Path) -> Iterator[None]:
    """One writer of shared-items.json and hub-state.json, and one push at a time, waiting at
    most LOCK_WAIT. Not reentrant: take it once per operation."""
    path = home / LOCK_FILE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("hub push lock") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)  # closing releases the lock


@dataclass(frozen=True)
class HubLocal:
    url: str
    token: str
    label: str
    name: str


def load_hub(home: Path) -> HubLocal | None:
    data = _read_json(home / HUB_FILE)
    keys = ("url", "token", "label", "name")
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in keys):
        return None
    return HubLocal(**{k: data[k] for k in keys})


def save_hub(home: Path, hub: HubLocal) -> None:
    """Joining as a new device (or on another hub) starts clean: what the old device last
    pushed, held back or was told says nothing about this one, whose set on the hub is empty."""
    previous = load_hub(home)
    _write_json(home / HUB_FILE, asdict(hub))
    if previous is None or (previous.url, previous.token) != (hub.url, hub.token):
        with _push_lock(home):
            (home / STATE_FILE).unlink(missing_ok=True)
        forget_team(home)


def sync_state(home: Path) -> dict:
    """What the last push and sync left: pushed_hash, pushed_at, rejected, error, removed."""
    data = _read_json(home / STATE_FILE)
    return data if isinstance(data, dict) else {}


def _update_state(home: Path, **changes: object) -> None:
    """Not locked: callers hold the push lock, or go through _record_outcome."""
    _write_json(home / STATE_FILE, sync_state(home) | changes)


# ---- HTTP ------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # never follow: a redirect would carry the device token elsewhere


def _json_body(raw: bytes) -> dict:
    if len(raw) > MAX_RESPONSE:
        raise ValueError("hub reply too large")
    try:
        data = json.loads(raw) if raw.strip() else {}
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def urllib_transport(base_url: str, timeout: float = 5.0) -> Transport:
    """HTTPS only; plain http only to this machine (a dev hub). The URL is a bare origin."""
    parts = urllib.parse.urlsplit(base_url)
    local = parts.scheme == "http" and parts.hostname in LOCAL_HOSTS
    if not local and not (parts.scheme == "https" and parts.hostname):
        raise ValueError("the hub URL must be https (http only for localhost)")
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError("the hub URL must not carry credentials, a query or a fragment")
    root = base_url.rstrip("/")
    # The operating system's trusted certificates, as curl and browsers use: a Python without
    # its own CA bundle (python.org's before "Install Certificates") or a network that
    # inspects HTTPS with a certificate the laptop trusts still reaches the hub.
    tls = urllib.request.HTTPSHandler(context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    opener = urllib.request.build_opener(_NoRedirect, tls)

    def send(
        method: str, path: str, body: dict | None, headers: dict[str, str]
    ) -> tuple[int, dict, dict[str, str]]:
        # UTF-8, not \u escapes: a pack in another script is a third of the bytes on the wire
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        headers = headers | {"Content-Type": "application/json", "Accept": "application/json"}
        request = urllib.request.Request(root + path, data=data, method=method, headers=headers)
        try:
            try:
                with opener.open(request, timeout=timeout) as resp:
                    return resp.status, _json_body(resp.read(MAX_RESPONSE + 1)), dict(resp.headers)
            except urllib.error.HTTPError as err:
                raw = err.read(MAX_RESPONSE + 1) if err.fp else b""
                err.close()
                return err.code, _json_body(raw), dict(err.headers or {})
        except http.client.HTTPException as exc:
            # A reply that breaks off or is malformed (IncompleteRead, BadStatusLine,
            # LineTooLong) is not an OSError. It is the same as a hub that can't be reached,
            # named by type only: the message can quote what the hub sent.
            raise ConnectionError(type(exc).__name__) from None

    return send


class HubError(Exception):
    def __init__(self, status: int, error: str, retry_after: float | None = None) -> None:
        super().__init__(f"hub {status}: {error}")
        self.status = status
        self.error = error
        self.retry_after = retry_after


def _seconds(value: str | None) -> float | None:
    try:
        return max(0.0, float(value)) if value is not None else None
    except ValueError:
        return None


class HubHTTP:
    def __init__(self, transport: Transport, token: str | None = None) -> None:
        self._send = transport
        self._token = token

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        status, data, reply_headers = self._send(method, path, body, headers)
        if 200 <= status < 300:
            return data
        error = data.get("error")
        error = error if isinstance(error, str) and _CODE.fullmatch(error) else f"http_{status}"
        retry = {k.lower(): v for k, v in reply_headers.items()}.get("retry-after")
        raise HubError(status, error, _seconds(retry))

    def join(self, code: str, label: str) -> dict:
        return self._call("POST", "/v1/join", {"code": code, "label": label})

    def put_items(self, items: list[dict], unshared: list[str]) -> dict:
        body = {"schema": SCHEMA, "items": items, "unshared": unshared}
        return self._call("PUT", "/v1/items", body)

    def get_items(self) -> dict:
        return self._call("GET", "/v1/items")

    def get_groups(self) -> dict:
        return self._call("GET", "/v1/groups")

    def put_groups(self, version: int, groups: list[dict]) -> dict:
        return self._call("PUT", "/v1/groups", {"version": version, "groups": groups})

    def get_flow(self, project: str = "", weeks: int = 8) -> dict:
        query = urllib.parse.urlencode({"project": project, "weeks": weeks})
        return self._call("GET", f"/v1/flow?{query}")

    def leave(self) -> None:
        self._call("DELETE", "/v1/device")


# ---- your approved items ---------------------------------------------------------------


@dataclass
class LocalShare:
    id: str
    headline: str
    details: str
    project: str
    session_id: str
    vendor: str
    repo: str | None
    # Optional, so a file from before packs loads with every share intact.
    pack: str = ""  # one paragraph, or ""
    related_to: str = ""
    stage: str = "plan"  # from the hook state when the share was recorded
    linear: str = ""  # the Linear destination the approval named (destination_key), or ""
    # Tickets the person turned down for this item, oldest first, at most DECLINED_KEPT.
    declined: tuple[str, ...] = ()


DECLINED_KEPT = 20
_SHARE_KEYS = ("id", "headline", "details", "project", "session_id", "vendor")


def _declined(raw: object) -> tuple[str, ...]:
    """Well-formed ticket numbers, in order, no repeats, the DECLINED_KEPT most recent."""
    numbers = raw if isinstance(raw, (list, tuple)) else []
    ok = dict.fromkeys(n for n in numbers if isinstance(n, str) and TICKET_RE.fullmatch(n))
    return tuple(ok)[-DECLINED_KEPT:]


def _share_from(raw: object) -> LocalShare | None:
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in _SHARE_KEYS):
        return None
    if not ID_RE.fullmatch(raw["id"]):
        return None
    repo, related_to = raw.get("repo"), raw.get("related_to")
    if not isinstance(related_to, str) or not ID_RE.fullmatch(related_to):
        related_to = ""
    stage, linear = raw.get("stage"), raw.get("linear")
    fields = {k: raw[k] for k in _SHARE_KEYS}
    return LocalShare(
        **fields,
        repo=repo if isinstance(repo, str) else None,
        pack=pack_text(raw.get("pack", "")) or "",  # a bad pack is dropped, never sent
        related_to=related_to,
        stage=stage if stage in STAGES else "plan",
        linear=linear if isinstance(linear, str) and LINEAR_RE.fullmatch(linear) else "",
        declined=_declined(raw.get("declined")),
    )


def load_shares(home: Path) -> tuple[dict[str, LocalShare], list[str]]:
    data = _read_json(home / ITEMS_FILE)
    data = data if isinstance(data, dict) else {}
    raw_shares, raw_unshared = data.get("shares"), data.get("unshared")
    shares = [_share_from(r) for r in (raw_shares if isinstance(raw_shares, list) else [])]
    unshared = [
        u
        for u in (raw_unshared if isinstance(raw_unshared, list) else [])
        if isinstance(u, str) and ID_RE.fullmatch(u)
    ]
    return {s.id: s for s in shares if s is not None}, unshared


def save_shares(home: Path, shares: dict[str, LocalShare], unshared: list[str]) -> None:
    data = {"shares": [asdict(s) for s in shares.values()], "unshared": unshared}
    _write_json(home / ITEMS_FILE, data)


PROPOSAL_KEYS = (
    "session_id",
    "update_id",
    "headline",
    "details",
    "pack",
    "project",
    "related_to",
    "personal",  # "yes" when the agent marked the work personal, else ""
)


def save_proposal(home: Path, proposal: dict[str, str]) -> None:
    """Keep the proposal onthat_share could not share, for `onthat hub share --last`.
    Only this laptop's user reads it, and only as the prefill of prompts they confirm."""
    _write_json(home / PROPOSAL_FILE, {k: proposal.get(k, "") for k in PROPOSAL_KEYS})


def load_proposal(home: Path) -> dict[str, str] | None:
    """The saved proposal, or None when there is none or it is not in its shape (every key a
    string, a session id and, when set, update_id and related_to item ids)."""
    raw = _read_json(home / PROPOSAL_FILE)
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in PROPOSAL_KEYS):
        return None
    if not _SESSION_ID.fullmatch(raw["session_id"]):
        return None
    if any(raw[k] and not ID_RE.fullmatch(raw[k]) for k in ("update_id", "related_to")):
        return None
    return {k: raw[k] for k in PROPOSAL_KEYS}


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:  # gone since the glob: never the live one
        return float("-inf")


def _transcript(home: Path, session_id: str) -> tuple[str, Path] | None:
    if not _SESSION_ID.fullmatch(session_id):
        return None
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude").expanduser()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
    # A session resumed from another folder leaves its old transcript behind under the old
    # folder's project, frozen at that folder's cwd (often a worktree since deleted, so no
    # repo and no auto-share). The live one is the most recently written.
    path = max(claude.glob(f"projects/*/{session_id}.jsonl"), key=_mtime, default=None)
    if path is not None:
        return "claude", path
    for path in sorted(codex.glob(f"sessions/**/rollout-*-{session_id}.jsonl")):
        named = _ROLLOUT.fullmatch(path.name)  # the whole id, not the tail of a longer one
        if named is not None and named.group(1) == session_id:
            return "codex", path
    return None


def _last_cwd(vendor: str, path: Path) -> str | None:
    """The session's latest working directory (read-only; nothing else is kept)."""
    cwd = None
    with path.open("rb") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict):
                continue
            if vendor == "codex":
                payload = rec.get("payload")
                is_meta = rec.get("type") == "session_meta" and isinstance(payload, dict)
                value = payload.get("cwd") if is_meta else None
            elif rec.get("type") == "relocated":
                value = rec.get("relocatedCwd")
            else:
                value = rec.get("cwd")
            if isinstance(value, str) and value:
                cwd = value
    return cwd


def _last_branch(vendor: str, path: Path) -> str | None:
    """The session's latest git branch (read-only; it is never sent to the hub)."""
    branch = None
    with path.open("rb") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict):
                continue
            if vendor == "codex":
                payload = rec.get("payload")
                is_meta = rec.get("type") == "session_meta" and isinstance(payload, dict)
                git = payload.get("git") if is_meta else None
                value = git.get("branch") if isinstance(git, dict) else None
            else:
                value = rec.get("gitBranch")
            if isinstance(value, str) and value:
                branch = value
    return branch


def session_branch(home: Path, session_id: str) -> str | None:
    """The git branch the session last worked on, read from its transcript here; None when
    the session or a branch isn't found."""
    found = _transcript(home, session_id)
    if found is None:
        return None
    try:
        return _last_branch(*found)
    except OSError:
        return None


def session_info(
    home: Path, session_id: str, *, now: datetime
) -> tuple[str | None, str | None, str | None]:
    """(vendor, repo label, active_on) for a Claude or Codex session; Nones if not found."""
    found = _transcript(home, session_id)
    if found is None:
        return None, None, None
    vendor, path = found
    try:
        mtime = min(path.stat().st_mtime, now.timestamp())
        cwd = _last_cwd(vendor, path)
    except OSError:
        return None, None, None
    label = repo_label(repo_root(cwd))
    repo = label if label and REPO_RE.fullmatch(label) else None
    return vendor, repo, datetime.fromtimestamp(mtime).date().isoformat()


def session_stage(home: Path, session_id: str) -> str:
    """ "pr" or "commit" once the hook saw this session open a pull request or make its first
    commit (the hook state's "pr:<sid>" and "commit:<sid>"), else "plan"."""
    state = _read_json(home / HOOK_STATE_FILE)
    state = state if isinstance(state, dict) else {}
    return next((s for s in ("pr", "commit") if f"{s}:{session_id}" in state), "plan")


def _first_value(path: Path, pick: Callable[[dict], object]) -> str | None:
    """The first string `pick` finds in the transcript's first ENTRYPOINT_LINES records."""
    with path.open("rb") as f:
        for _, line in zip(range(ENTRYPOINT_LINES), f, strict=False):
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            value = pick(rec) if isinstance(rec, dict) else None
            if isinstance(value, str):
                return value
    return None


def _first_entrypoint(path: Path) -> str | None:
    """The entrypoint a Claude transcript's first records name (Claude Code writes it on each
    prompt record), or None when none of the first ENTRYPOINT_LINES names one."""

    def entrypoint(rec: dict) -> object:
        value = rec.get("entrypoint")
        return value if isinstance(value, str) and _ENTRYPOINT.fullmatch(value) else None

    return _first_value(path, entrypoint)


def _codex_originator(path: Path) -> str | None:
    """The originator a Codex rollout's session_meta names (its first record): "Codex
    Desktop" for the desktop app."""

    def originator(rec: dict) -> object:
        payload = rec.get("payload")
        meta = rec.get("type") == "session_meta" and isinstance(payload, dict)
        return payload.get("originator") if meta else None

    return _first_value(path, originator)


def _parent_command() -> str:
    """The command line of this process's parent, as ps prints it, or "" when ps can't
    tell. Tests replace it."""
    ps = ["ps", "-o", "command=", "-p", str(os.getppid())]
    try:
        done = subprocess.run(
            ps,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def _codex_app_server(command: str) -> bool:
    """Whether `command` is the Codex desktop app's `app-server`: a `codex` inside an app
    bundle (a path through `.app/Contents/`, wherever the app keeps it — never a brew or npm
    install) whose subcommand, the first word after its `-c <value>` options, is
    `app-server`. ps joins argv with spaces, so a prompt naming app-server elsewhere, a path
    holding a space or a value holding one reads as another command."""
    words = command.split()
    if not words or Path(words[0]).name != "codex" or ".app/Contents/" not in words[0]:
        return False
    rest = words[1:]
    while rest[:1] == ["-c"]:
        rest = rest[2:]
    return rest[:1] == ["app-server"]


def _remote_control(path: Path) -> bool:
    """Whether Remote Control is on in this Claude session: its transcript's last
    bridge_status record (written when /remote-control starts) names a session url. The
    phone or web app driving it never shows an MCP dialog, which then waits forever in the
    terminal. Only lines naming bridge_status are parsed."""
    on = False
    with path.open("rb") as f:
        for line in f:
            if b'"bridge_status"' not in line:
                continue
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(rec, dict) and rec.get("subtype") == "bridge_status":
                on = isinstance(rec.get("url"), str) and bool(rec["url"])
    return on


def in_orca_terminal() -> bool:
    """Whether this server serves interactive Claude Code in an Orca terminal. Orca names
    itself in TERM_PROGRAM, and its terminal handle survives a tmux inside it that renames
    TERM_PROGRAM. Only the `cli` entrypoint: a `claude -p` or SDK run there has nobody to
    answer a question card, so it keeps the dialog, auto-rejected. Codex is never detected:
    it passes its MCP servers only a short allowlist of variables, without these."""
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT") != "cli":
        return False
    return os.environ.get("TERM_PROGRAM") == "Orca" or bool(os.environ.get("ORCA_TERMINAL_HANDLE"))


def asks_in_app(home: Path, session_id: str) -> bool:
    """Whether the agent, not Onthat's dialog, asks the user (an app that can't show the dialog).
    The process decides and the session's own transcript can only veto, except that a
    transcript showing Remote Control on always asks in-app; everything else (a
    terminal, headless or SDK run, unknown session or anything unknown) uses the dialog,
    where an auto-rejected dialog shares nothing.

    - Claude: this process's own CLAUDE_CODE_ENTRYPOINT is in
      ASK_IN_APP_ENTRYPOINTS (the desktop app's Code tab declines the dialog without showing
      it) and the transcript does not name `cli`. `sdk-cli` (`claude -p`), `sdk-ts`, `sdk-py`
      and anything unknown are not on the list. Also any Claude session with Remote Control
      on (_remote_control): the phone or web app driving it can't show the dialog, which
      would wait in the terminal unseen.
    - Codex: this process's parent is the app bundle's `codex … app-server` (the
      Codex desktop app, which cancels the dialog unseen; a prompt naming app-server is not)
      and the rollout's originator is "Codex Desktop" (another app's app-server, or Codex in
      a terminal, keeps the dialog).
    - Orca (in_orca_terminal): interactive Claude Code in an Orca terminal. Orca's phone and
      remote views answer the agent's question card but never show an MCP dialog, which then
      waits in the terminal unseen and blocks the session. Onthat can't tell whether a remote
      view is attached, so every such session asks in the card."""
    found = _transcript(home, session_id)
    if found is None:
        return False
    vendor, path = found
    if vendor == "claude" and in_orca_terminal():  # before any read: one that fails can't veto
        return True
    try:
        if vendor == "claude":
            in_app = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "") in ASK_IN_APP_ENTRYPOINTS
            return (in_app and _first_entrypoint(path) != "cli") or _remote_control(path)
        return _codex_app_server(_parent_command()) and _codex_originator(path) == CODEX_DESKTOP
    except OSError:
        return False


def _asked(home: Path, now: datetime) -> dict[str, dict]:
    """asked.json's entries still inside ASK_WINDOW: key -> {"at", "about", "link"} and
    "linear" when the ask named a well-formed destination ("" for none)."""
    raw = _read_json(home / ASKED_FILE)
    kept = {}
    for key, entry in raw.items() if isinstance(raw, dict) else []:
        at = _parse_time(entry.get("at")) if isinstance(entry, dict) else None
        if at is not None and isinstance(entry.get("about"), str):
            if timedelta(0) <= now - at <= ASK_WINDOW:
                link = entry.get("link")
                link = link if isinstance(link, str) else ""
                kept[key] = {"at": entry["at"], "about": entry["about"], "link": link}
                linear = entry.get("linear")
                if isinstance(linear, str) and (not linear or LINEAR_RE.fullmatch(linear)):
                    kept[key]["linear"] = linear
                tickets = entry.get("tickets")
                if isinstance(tickets, list):
                    kept[key]["tickets"] = [
                        t for t in tickets if isinstance(t, str) and TICKET_RE.fullmatch(t)
                    ]
    return kept


def note_asked(
    home: Path,
    key: str,
    about: str,
    now: datetime,
    link: str = "",
    linear: str | None = None,
    tickets: list[str] | None = None,
) -> None:
    """Record that this session's agent was told to ask its user (`key` names the session
    and the action; `about` the update_id or item id; `link` the related item's id the
    question showed, or ""; `linear` the Linear destination it named; `tickets` the ticket
    numbers it offered), for was_asked, asked_link, asked_linear and asked_tickets."""
    entry = {"at": now.isoformat(), "about": about, "link": link}
    if linear is not None:
        entry["linear"] = linear
    if tickets is not None:
        entry["tickets"] = tickets
    _write_json(home / ASKED_FILE, _asked(home, now) | {key: entry})


def was_asked(home: Path, key: str, about: str, now: datetime) -> bool:
    """True when note_asked recorded `key` about the same thing within ASK_WINDOW."""
    entry = _asked(home, now).get(key)
    return entry is not None and entry["about"] == about


def asked_link(home: Path, key: str, now: datetime) -> str:
    """The related item's id note_asked recorded for `key` ("" for none, or no ask)."""
    entry = _asked(home, now).get(key)
    return entry["link"] if entry is not None else ""


def asked_linear(home: Path, key: str, now: datetime) -> str | None:
    """The Linear destination note_asked recorded for `key`, or None (no ask, or one from
    before asks recorded it)."""
    entry = _asked(home, now).get(key)
    return entry.get("linear") if entry is not None else None


def asked_tickets(home: Path, key: str, now: datetime) -> list[str]:
    """The ticket numbers note_asked recorded for `key` ([] for none, or no ask)."""
    entry = _asked(home, now).get(key)
    return list(entry.get("tickets", [])) if entry is not None else []


def forget_asked(home: Path, key: str, now: datetime) -> None:
    """One ask, one share: a confirmed call that went through uses its ask up."""
    asked = _asked(home, now)
    if asked.pop(key, None) is not None:
        _write_json(home / ASKED_FILE, asked)


def kept_ticket(share: LocalShare | None) -> str:
    """The ticket an update of `share` keeps when its approval offered no ticket choice (the
    terminal's, or record_share's linear=None): the item's own "ticket:ENG-123", else ""."""
    return share.linear if share is not None and share.linear.startswith("ticket:") else ""


def numbered_shares(home: Path) -> list[LocalShare]:
    """Your shared items in `onthat hub status` order (1..N): by project (project_key), then
    headline."""
    shares, _ = load_shares(home)
    return sorted(shares.values(), key=lambda s: (project_key(s.project), s.headline))


def _twin(
    shares: dict[str, LocalShare], session_id: str, fields: dict[str, str]
) -> LocalShare | None:
    """This session's item with exactly these headline, details and project, if any. One
    approved share in the desktop app recorded two such items, one on its ticket and one in
    Onthat's own issue, from outside the share tool's own steps. A session that shares the same
    text again means the same item."""
    text = (fields["headline"], fields["details"], fields["project"])
    return next(
        (
            s
            for s in shares.values()
            if s.session_id == session_id and (s.headline, s.details, s.project) == text
        ),
        None,
    )


def record_share(
    home: Path,
    *,
    headline: str,
    details: str,
    project: str,
    session_id: str,
    update_id: str | None,
    now: datetime,
    pack: str = "",
    related_to: str = "",
    linear: str | None = None,
    declined: Iterable[str] = (),
) -> tuple[LocalShare | None, list[str]]:
    """Store an approved item (or replace `update_id`'s text). Nothing is sent here. The
    checks are the ones the hub applies to the item, repo label included, so a refusal comes
    now, with its reasons, rather than as an item that silently never goes out. `pack` is
    stored exactly as approved (stripped; empty is no pack). `linear` is the Linear
    destination the approval showed (linear_approval, or the ticket it offered); None is an
    approval that offered no ticket choice: an update keeps the item's ticket (kept_ticket),
    anything else takes the last pull's destination. `declined` are tickets the person turned
    down: kept with the item (and with the ones its earlier text had turned down). A new item
    with exactly the text of one this session shared updates that one instead (_twin)."""
    fields = {"headline": headline.strip(), "details": details.strip(), "project": project.strip()}
    vendor, repo, _ = session_info(home, session_id, now=now)
    probe = {"id": "0" * 16, **fields, "repo": repo, "active_on": "2000-01-01"}
    checked, reasons = item_from_wire(probe | {"pack": pack.strip(), "related_to": related_to})
    if vendor is None:
        reasons.append("unknown_session")
    if reasons or checked is None:
        return None, reasons
    with _push_lock(home):
        shares, unshared = load_shares(home)
        if update_id and update_id not in shares:
            return None, ["unknown_id"]
        if update_id and shares[update_id].session_id != session_id:
            return None, ["update_other_session"]  # an item is about one session's work
        if not update_id and (twin := _twin(shares, session_id, fields)) is not None:
            update_id = twin.id  # the same approval recorded twice: it updates its item
            if not (linear or "").startswith("ticket:") and twin.linear.startswith("ticket:"):
                linear = twin.linear  # a ticket picked in either keeps the item on it
        stage = session_stage(home, session_id)
        replaces = shares[update_id] if update_id else None
        if linear is None:  # no ticket choice was offered: an item on a ticket stays on it
            linear = kept_ticket(replaces) or destination_key(linear_target(home))
        earlier = replaces.declined if replaces is not None else ()
        share = LocalShare(
            id=update_id or new_item_id(),
            **fields,
            session_id=session_id,
            vendor=vendor,
            repo=repo,
            pack=checked.pack,
            related_to=related_to,
            stage=stage,
            linear=linear,
            declined=_declined([*earlier, *declined]),
        )
        shares[share.id] = share
        save_shares(home, shares, unshared)
        _release_hold(home, share.id)  # approving it again is the user asking for another try
        saved = load_proposal(home)
        if saved is not None and saved["session_id"] == session_id:  # it is shared now
            (home / PROPOSAL_FILE).unlink(missing_ok=True)
    return share, []


def record_unshare(home: Path, ids: list[str] | None) -> list[str]:
    """Take items back (None = all). They wait in `unshared` until a push reaches the hub."""
    with _push_lock(home):
        shares, unshared = load_shares(home)
        removed = [i for i in (list(shares) if ids is None else ids) if i in shares]
        for item_id in removed:
            del shares[item_id]
        save_shares(home, shares, unshared + [i for i in removed if i not in unshared])
    return removed


def current_items(home: Path, now: datetime) -> list[Item]:
    """Your shared items whose session was active in the last ACTIVE_DAYS, checked again."""
    shares, _ = load_shares(home)
    today = now.astimezone().date()
    active: dict[str, str | None] = {}
    items = []
    for share in shares.values():
        if share.session_id not in active:
            active[share.session_id] = session_info(home, share.session_id, now=now)[2]
        active_on = active[share.session_id]
        if active_on is None or (today - date.fromisoformat(active_on)).days > ACTIVE_DAYS:
            continue
        keys = ("id", "headline", "details", "project", "repo", "pack", "related_to")
        keys += ("stage", "linear")
        item, _ = item_from_wire({k: getattr(share, k) for k in keys} | {"active_on": active_on})
        if item is not None:
            items.append(item)
    return items


# ---- sync ------------------------------------------------------------------------------
#
# The hub answers a push with the items it rejected. A push that re-sends an item the hub
# rejected is no longer one that "only removes" (api.py), so the hub's rate limit would hold
# back the next unshare. After a rejection the client therefore keeps that id out of every push
# until its text changes or the user approves it again; hub-state.json carries `held`
# (id -> a hash of the text that was refused) and `rejected` (id, reason) for the status.


def _text_key(item: Item) -> str:
    """What a rejection is about: the text, not the date (a day passing is not a change)."""
    text = [item.headline, item.details, item.project, item.repo, item.pack, item.related_to]
    text += [item.stage, item.ticket, item.linear]
    return hashlib.sha256(json.dumps(text).encode()).hexdigest()


def _digest(items: list[Item], unshared: list[str]) -> str:
    wire = [i.to_wire() for i in sorted(items, key=lambda i: i.id)]
    return hashlib.sha256(
        json.dumps({"items": wire, "unshared": sorted(unshared)}, sort_keys=True).encode()
    ).hexdigest()


def _held(state: dict, shares: dict[str, LocalShare]) -> dict[str, str]:
    raw = state.get("held")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in shares and isinstance(v, str)}


def _on_hub(state: dict) -> dict[str, str]:
    """Each item's Linear stamp as the hub holds it, from the last push it answered: what the
    link states of a later pull are about (link_state)."""
    raw = state.get("on_hub")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)}


def _shown_rejections(state: dict) -> dict[str, dict]:
    raw = state.get("rejected")
    found = {}
    for r in raw if isinstance(raw, list) else []:
        if (
            isinstance(r, dict)
            and isinstance(r.get("id"), str)
            and isinstance(r.get("reason"), str)
        ):
            found.setdefault(r["id"], {"id": r["id"], "reason": r["reason"]})
    return found


def _release_hold(home: Path, item_id: str) -> None:
    """Under the push lock: let the next push send this id again."""
    state = sync_state(home)
    raw = state.get("held")
    if isinstance(raw, dict) and item_id in raw:
        shown = [r for i, r in _shown_rejections(state).items() if i != item_id]
        held = {k: v for k, v in raw.items() if k != item_id}
        _update_state(home, held=held, rejected=shown)


def _rejections(raw: object, sent: dict[str, Item]) -> list[dict]:
    """The hub's rejections of items this push sent: one per id, reasons kept when they have
    the shape of reasons. Anything else in the reply is not ours to show or hold."""
    found: dict[str, dict] = {}
    for r in raw if isinstance(raw, list) else []:
        item_id = r.get("id") if isinstance(r, dict) else None
        if not isinstance(item_id, str) or item_id not in sent or item_id in found:
            continue
        reason = r.get("reason")
        ok = isinstance(reason, str) and _REASON.fullmatch(reason)
        found[item_id] = {"id": item_id, "reason": reason if ok else _UNKNOWN_REASON}
    return list(found.values())


def _push_once(home: Path, http: HubHTTP, now: datetime) -> dict:
    from onthat.settings import never_patterns, sharing_off  # it imports this module

    with _push_lock(home):
        shares, unshared = load_shares(home)
        never = never_patterns(home)
        if taken := [i for i, s in shares.items() if repo_matches(s.repo, never)]:
            # a repo never sent to Onthat: what was shared from it is taken back
            shares = {i: s for i, s in shares.items() if i not in taken}
            unshared += [i for i in taken if i not in unshared]
            save_shares(home, shares, unshared)  # current_items reads the file
        state = sync_state(home)
        held = _held(state, shares)
        send = [i for i in current_items(home, now) if held.get(i.id) != _text_key(i)]
        if sharing_off(home):  # only take-backs go out, beside what the hub already holds
            if not unshared:
                return {"pushed": False}
            send = [i for i in send if i.id in _on_hub(state)]
        digest = _digest(send, unshared)
        last = _parse_time(state.get("pushed_at"))
        recent = last is not None and timedelta(0) <= now - last < REPUSH_AFTER
        if state.get("pushed_hash") == digest and recent:
            return {"pushed": False}
        reply = http.put_items([i.to_wire() for i in send], unshared)
        sent = {i.id: i for i in send}
        rejected = _rejections(reply.get("rejected"), sent)
        refused = {r["id"] for r in rejected}
        accepted = reply.get("accepted")
        # still held: kept out until the text changes (which puts the id back in `sent`)
        held_now = {i: d for i, d in held.items() if i not in sent}
        held_now |= {i: _text_key(sent[i]) for i in refused}
        shown = _shown_rejections(state)
        carried = [
            shown.get(i, {"id": i, "reason": _UNKNOWN_REASON}) for i in held_now if i not in refused
        ]
        # what the hub holds now: what it took, and the last version of an update it refused
        had = _on_hub(state)
        on_hub = {i: had[i] for i in held_now if i in had}
        on_hub |= {i: item.linear for i, item in sent.items() if i not in refused}
        save_shares(home, shares, [])  # the hub has them: unshared ids are gone there
        _update_state(
            home,
            pushed_hash=_digest([i for i in send if i.id not in refused], []),  # next push's
            pushed_at=now.isoformat(),
            held=held_now,
            rejected=carried + rejected,
            on_hub=on_hub,
        )
    return {
        "pushed": True,
        "accepted": accepted if isinstance(accepted, int) and not isinstance(accepted, bool) else 0,
        "rejected": carried + rejected,
    }


def push(home: Path, http: HubHTTP, now: datetime, *, wait: bool = True) -> dict:
    """Send the approved set and pending unshares, when changed (or hourly). On a 429, wait
    once (at most MAX_RETRY_AFTER, with nothing locked) and plan again; with wait=False, leave
    it all pending."""
    try:
        return _push_once(home, http, now)
    except HubError as err:
        if err.status != 429:
            raise
        if not wait:
            return {"pushed": False, "error": "rate_limited"}
        delay = (
            MAX_RETRY_AFTER if err.retry_after is None else min(err.retry_after, MAX_RETRY_AFTER)
        )
        _sleep(delay)
    return _push_once(home, http, now)  # a second 429 raises


def _team_item(raw: object) -> dict | None:
    item, _ = item_from_wire(raw)
    if item is None or not isinstance(raw, dict):
        return None
    who, mine = raw.get("who"), raw.get("mine")
    if not member_name_ok(who) or not isinstance(mine, bool):
        return None
    return item.to_wire() | {"who": who, "mine": mine}


def _team_group(raw: object) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
        return None
    if check_shared("group", raw["name"]):
        return None
    projects = raw.get("projects") if isinstance(raw.get("projects"), list) else []
    keep = [p for p in projects if isinstance(p, str) and not check_shared("project", p)]
    return {"name": raw["name"], "projects": keep}


def checked_team_groups(raw: object) -> list[dict]:
    """The hub's team groups minus anything failing the checks: a group whose name fails is
    dropped, a project that fails is dropped from its group. Pull and the agent tools both
    read groups through here."""
    return [g for g in map(_team_group, raw if isinstance(raw, list) else []) if g]


_PACK_KEYS = ("headline", "details", "project", "repo", "active_on", "pack")


def _kept_pack(raw: object, today: date) -> dict | None:
    """One kept pack as the hub sends it (and team.json holds it), rebuilt from its known keys
    and checked the way a pulled item is, its pack included, or None. A kept pack without a
    pack is not one, nor is one that left the board more than PACK_DAYS before `today` (a
    laptop whose sync keeps failing must not keep serving it)."""
    if not isinstance(raw, dict):
        return None
    item, _ = item_from_wire({"id": raw.get("item_id")} | {k: raw.get(k) for k in _PACK_KEYS})
    who, mine, left_on = raw.get("who"), raw.get("mine"), raw.get("left_on")
    if item is None or not item.pack or not member_name_ok(who) or not isinstance(mine, bool):
        return None
    if not _iso_date(left_on) or (today - date.fromisoformat(left_on)).days > PACK_DAYS:
        return None
    wire = item.to_wire()
    kept = {k: wire[k] for k in _PACK_KEYS}
    return {"item_id": item.id, "who": who, "mine": mine, **kept, "left_on": left_on}


def _kept_packs(raw: object, now: datetime) -> list[dict]:
    today = now.astimezone().date()
    packs = [_kept_pack(p, today) for p in (raw if isinstance(raw, list) else [])]
    return [p for p in packs if p is not None][:MAX_PACKS]


def pull(home: Path, http: HubHTTP, now: datetime) -> None:
    """Teammates' items, the kept packs (everyone's, yours too) and the team groups into
    team.json, minus anything failing checks. An old hub sends no packs: none are kept. Each
    of the member's Linear link states is kept with the stamp the hub then held for its item
    (`link_stamps`), which link_state checks it against."""
    on_hub = _on_hub(sync_state(home))  # read first: a push after it only makes a state look old
    data = http.get_items()
    raw_items, raw_groups = data.get("items"), data.get("groups")
    if not isinstance(raw_items, list):
        raise ValueError("bad hub reply")
    version = data.get("groups_version")
    record = _record_policy(data.get("record"))
    links = record.get("links", {}) if record else {}
    _write_json(
        home / TEAM_FILE,
        {
            "as_of": now.isoformat(),
            "items": [t for t in map(_team_item, raw_items) if t is not None],
            "packs": _kept_packs(data.get("packs"), now),
            "groups_version": version if isinstance(version, int) and version >= 0 else 0,
            "groups": checked_team_groups(raw_groups),
            "record": record,
            "link_stamps": {i: on_hub[i] for i in links if i in on_hub},
            "also_ask": _also_ask(data.get("also_ask")),
            "never_share": _never_share(data.get("never_share")),
            "onthat_commit": _commit(data.get("onthat_commit")),
        },
    )


def _commit(raw: object) -> str | None:
    """The commit the hub runs (auto-update reads it), if it is one; an old hub sends none."""
    return raw if isinstance(raw, str) and _COMMIT.fullmatch(raw) else None


def _never_share(raw: object) -> list[str]:
    """The hub's never-share patterns that are well-formed; an old hub sends
    none."""
    return [p for p in raw if repo_pattern_ok(p)] if isinstance(raw, list) else []


def hub_never_share(home: Path) -> tuple[str, ...]:
    """The repos the hub says are never sent to Onthat, from the last pull (team.json), checked
    again on every read."""
    data = _read_json(home / TEAM_FILE)
    return tuple(_never_share(data.get("never_share") if isinstance(data, dict) else None))


def pulled_groups(home: Path) -> list[dict]:
    """The team groups of the last pull (team.json), checked again on every read."""
    data = _read_json(home / TEAM_FILE)
    return checked_team_groups(data.get("groups") if isinstance(data, dict) else None)


def _record_policy(raw: object) -> dict | None:
    """The hub's Linear policy when it is `hub+linear` with a well-formed team,
    else None (hub only: an old hub sends none)."""
    if not isinstance(raw, dict) or raw.get("mode") != "hub+linear":
        return None
    team = raw.get("team")
    if not isinstance(team, str) or not TEAM_KEY_RE.fullmatch(team):
        return None
    policy: dict = {"mode": "hub+linear", "team": team}
    if isinstance(raw.get("tickets"), list):
        policy["tickets"] = _tickets(raw["tickets"])
    if "workspace" in raw:
        workspace = raw["workspace"]
        ok = isinstance(workspace, str) and WORKSPACE_RE.fullmatch(workspace)
        policy["workspace"] = workspace if ok else ""
    if isinstance(raw.get("links"), dict):
        policy["links"] = {
            k: v
            for k, v in raw["links"].items()
            if isinstance(k, str) and ID_RE.fullmatch(k)
            if isinstance(v, str) and LINK_STATE_RE.fullmatch(v)
        }
    if isinstance(raw.get("issues"), dict):
        policy["issues"] = {
            k: v
            for k, v in raw["issues"].items()
            if isinstance(k, str) and ID_RE.fullmatch(k)
            if isinstance(v, str) and TICKET_RE.fullmatch(v)
        }
    return policy


TICKETS_KEPT = 80
_MOVE_STAGES = ("plan", "commit", "pr")


def _name_ok(value: object, *, empty: bool = False) -> bool:
    """A status or move name: 1-40 characters that pass the checks a ticket's title passes (no
    link, control character or instruction phrasing); "" only if `empty`."""
    if not isinstance(value, str) or len(value) > 40 or (not value and not empty):
        return False
    return not value or not check_shared("headline", value)


@dataclass(frozen=True)
class MyTicket:
    number: str
    title: str  # "" when withheld (it failed the share checks)
    status: str  # "" when withheld, as a title is
    moves: dict[str, str]  # stage -> the status Onthat moves it to, "" for no move


def _tickets(raw: object) -> list[dict]:
    """The member's open tickets from the hub's reply, each well-formed or dropped. A title
    that fails the headline checks, or a status or move name that fails _name_ok, is withheld
    (""): a move then shows no arrow, and the ticket stays."""
    kept = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict) or len(kept) >= TICKETS_KEPT:
            continue
        number, title, moves = entry.get("number"), entry.get("title"), entry.get("moves")
        if not isinstance(number, str) or not TICKET_RE.fullmatch(number):
            continue
        if not isinstance(moves, dict):
            continue
        status = entry.get("status") if _name_ok(entry.get("status")) else ""
        stages = {s: moves.get(s, "") for s in _MOVE_STAGES}
        stages = {s: move if _name_ok(move, empty=True) else "" for s, move in stages.items()}
        if not isinstance(title, str) or check_shared("headline", title):
            title = ""
        kept.append({"number": number, "title": title, "status": status, "moves": stages})
    return kept


def _last_record_policy(home: Path) -> dict | None:
    """The Linear policy from the last pull (team.json), or None (hub only)."""
    data = _read_json(home / TEAM_FILE)
    return _record_policy(data.get("record") if isinstance(data, dict) else None)


def _also_ask(raw: object) -> dict | None:
    """The hub's [also_ask] tool as {name, server, tools} when every part is well-formed, else
    None (an old hub sends none)."""
    if not isinstance(raw, dict) or also_ask_bad_key(raw) is not None:
        return None
    return {"name": raw["name"], "server": raw["server"], "tools": raw["tools"]}


def also_ask(home: Path) -> dict | None:
    """The tool of the team's own that onthat_check also asks, from the last pull (team.json),
    checked again on every read; None when the hub names none."""
    data = _read_json(home / TEAM_FILE)
    return _also_ask(data.get("also_ask") if isinstance(data, dict) else None)


def linear_target(home: Path) -> tuple[str, str] | None:
    """Where the hub also writes an item in Linear, from the last pull's policy: Onthat's issue
    in the team, at every stage; None when it goes to the hub only."""
    policy = _last_record_policy(home)
    return linear_destination(policy["team"] if policy else "")


def my_tickets(home: Path) -> list[MyTicket]:
    """The member's open tickets from the last pull, checked again on every read ([] from an
    older hub or one with tickets off)."""
    policy = _last_record_policy(home) or {}
    return [MyTicket(**t) for t in _tickets(policy.get("tickets"))]


def linear_workspace(home: Path) -> str:
    """The Linear workspace slug from the last pull ("" for none), for building ticket links."""
    workspace = (_last_record_policy(home) or {}).get("workspace")
    return workspace if isinstance(workspace, str) and WORKSPACE_RE.fullmatch(workspace) else ""


def tickets_on(home: Path) -> bool:
    """True when the last pull came from a hub with tickets on, which sends where each of the
    member's items goes in Linear; an older hub, or one with tickets off, sends no links and
    writes nothing for an item on a ticket."""
    return "links" in (_last_record_policy(home) or {})


def link_state(home: Path, item_id: str, stamp: str) -> str:
    """How the hub links item `item_id` to Linear ("ticket:ENG-1", "issue", "stopped:ENG-1"),
    from the last pull, when that is about `stamp`, the item's stamp now; "" for none. The hub
    reports a link only once written for the item's approval then, so a state the hub gave for
    another stamp (approved again since that pull) says nothing about this one: while the
    hub's write is pending, the item's own stamp says where it goes."""
    data = _read_json(home / TEAM_FILE)
    data = data if isinstance(data, dict) else {}
    links = (_record_policy(data.get("record")) or {}).get("links")
    stamps = data.get("link_stamps")
    state = links.get(item_id) if isinstance(links, dict) else None
    held = stamps.get(item_id) if isinstance(stamps, dict) else None
    if held != stamp or not isinstance(state, str) or not LINK_STATE_RE.fullmatch(state):
        return ""
    return state


def own_issue(home: Path, item_id: str, stamp: str) -> str:
    """The number of Onthat's own issue for item `item_id` (ENG-12), from the last pull, when the
    hub says that issue is where the item goes for `stamp`, its stamp now (link_state); ""
    otherwise, and from a hub that sends no numbers."""
    if link_state(home, item_id, stamp) != "issue":
        return ""
    issues = (_last_record_policy(home) or {}).get("issues")
    number = issues.get(item_id) if isinstance(issues, dict) else None
    return number if isinstance(number, str) and TICKET_RE.fullmatch(number) else ""


def issue_of(home: Path, share: LocalShare) -> str:
    """The number of the Linear issue `share` is on, as far as the last pull says: its ticket,
    or Onthat's own issue; "" while not known, or for the hub only."""
    kind, _, number = share.linear.partition(":")
    return number if kind == "ticket" else own_issue(home, share.id, share.linear)


def opens_issue(replaces: LocalShare | None) -> bool:
    """Whether the hub opens an issue for an approved item: a new one, or an update of one that
    never went to Linear (shared before the hub wrote there). Else it rewrites the item's own."""
    return replaces is None or not replaces.linear


def linear_approval(home: Path, *, new: bool = False) -> tuple[str, str]:
    """The approval's line naming where the hub also writes an item in Linear ("Linear: opens a
    new issue in ENG for this work." for a `new` item (opens_issue), else that it updates Onthat's
    own; "" for the hub only) and the destination record_share stores with the item
    ("issue:ENG", or ""), from one read: a sync that brings another team while the approval is
    open can't change where the approved item goes. The hub writes it only there."""
    target = linear_target(home)
    return destination_line(target, new=new), destination_key(target)


def learn_issue(
    home: Path, replaces: LocalShare | None, now: datetime, http: Callable[[], HubHTTP | None]
) -> None:
    """Pull, once, when this laptop does not know the number of the issue an update of
    `replaces` rewrites: the hub opens it after the push, and the last pull may be older. Only
    from a hub that sends numbers; a failure (a hub `http` can't reach included) leaves what the
    last pull said."""
    if opens_issue(replaces) or not replaces.linear.startswith("issue:"):
        return
    if own_issue(home, replaces.id, replaces.linear):
        return
    if "issues" not in (_last_record_policy(home) or {}):
        return
    with suppress(HubError, OSError, ValueError, KeyError, TypeError):
        if (hub := http()) is not None:
            pull(home, hub, now)


def forget_team(home: Path) -> None:
    (home / TEAM_FILE).unlink(missing_ok=True)


def _record_outcome(home: Path, error: str | None, *, removed: bool = False) -> None:
    changes: dict[str, object] = {"error": error}
    if removed:
        changes["removed"] = True
    try:
        with _push_lock(home):
            _update_state(home, **changes)
    except OSError:  # TimeoutError too: losing a status line is not worth failing the sync
        pass


def sync(home: Path, now: datetime, *, transport: Transport | None = None) -> dict:
    """Push, then pull. Never raises; errors are reported by code or exception type only."""
    hub = load_hub(home)
    if hub is None:
        return {"pushed": False, "pulled": False, "error": "not_joined"}
    if sync_state(home).get(
        "removed"
    ):  # the hub no longer knows this device: only a new join helps
        return {"pushed": False, "pulled": False, "error": "unauthorized"}
    pushed = pulled = removed = False
    error = None
    try:
        http = HubHTTP(transport or urllib_transport(hub.url), hub.token)
        try:
            pushed = push(home, http, now)["pushed"]
        except HubError as err:
            if err.status == 401:
                raise
            error = err.error  # e.g. too_large: still pull the team view
        pull(home, http, now)
        pulled = True
    except HubError as err:
        error = "unauthorized" if err.status == 401 else err.error
        if err.status == 401:  # this device was removed (or its token expired)
            removed = True
            forget_team(home)
    except Exception as exc:  # the type only: a message could quote content
        error = type(exc).__name__
    _record_outcome(home, error, removed=removed)
    return {"pushed": pushed, "pulled": pulled, "error": error}


def kick_background_sync(home: Path, now: datetime, onthat_bin: Path) -> bool:
    """Start `onthat hub sync --background` at most every SYNC_EVERY. Never waits or raises."""
    try:
        if not (home / HUB_FILE).is_file():
            return False
        stamp = home / STAMP_FILE
        if stamp.exists():
            age = now.timestamp() - stamp.stat().st_mtime
            if 0 <= age < SYNC_EVERY.total_seconds():
                return False
        stamp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp.touch(mode=0o600)
        os.utime(stamp, (now.timestamp(), now.timestamp()))
        subprocess.Popen(
            [str(onthat_bin), "hub", "sync", "--background"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd=home,
        )
        return True
    except Exception:  # never break the hook or the tool that triggered it
        return False


def team_view(home: Path, now: datetime) -> tuple[dict, list[dict]]:
    """({"status", "as_of"}, teammates' items as wire dicts with who and mine)."""
    if load_hub(home) is None:
        return {"status": "not_joined", "as_of": None}, []
    if sync_state(home).get("removed"):
        return {"status": "removed", "as_of": None}, []
    data = _read_json(home / TEAM_FILE)
    as_of = _parse_time(data.get("as_of")) if isinstance(data, dict) else None
    if as_of is None:
        return {"status": "stale", "as_of": None}, []
    raw_items = data.get("items") if isinstance(data.get("items"), list) else []
    items = [t for t in map(_team_item, raw_items) if t is not None]
    status = "ok" if now - as_of <= STALE_AFTER else "stale"
    return {"status": status, "as_of": as_of.isoformat()}, items


def team_packs(home: Path, now: datetime) -> list[dict]:
    """The kept packs of the last pull, checked again on every read the way team_view's items
    are; none when this laptop is not on a team. Each is {item_id, who, mine, headline,
    details, project, repo, pack, active_on, left_on}, newest left_on first."""
    if load_hub(home) is None or sync_state(home).get("removed"):
        return []
    data = _read_json(home / TEAM_FILE)
    return _kept_packs(data.get("packs") if isinstance(data, dict) else None, now)


# ---- links between items ------------------------------------------------------

LINK_HEADLINE = 40  # how much of the teammate's headline the "tell them" question shows


def linked_item(home: Path, related_to: str, now: datetime) -> dict | None:
    """The teammate's item a share may name as related: a current item in team.json, checked
    again on this read, that is not one of yours (from another machine). Anything else is
    None, so an unknown or own id is dropped without a word."""
    if not related_to:
        return None
    _, items = team_view(home, now)
    return next((t for t in items if t["id"] == related_to and not t["mine"]), None)


def link_line(link: dict) -> str:
    """The dialog's and `onthat hub share`'s line naming the linked item."""
    return f"Related to: {link['who']} — {link['headline']} ({link['repo'] or 'no repo'})"


def link_question(link: dict) -> str:
    """The question whose yes sends the link: it names the teammate and their headline, cut
    at a whole word when it is longer than LINK_HEADLINE."""
    headline = link["headline"]
    if len(headline) > LINK_HEADLINE:
        cut = headline[: LINK_HEADLINE + 1].rsplit(" ", 1)[0] or headline[:LINK_HEADLINE]
        headline = cut.rstrip(" ,;:.-") + "…"
    return f"Tell {link['who']} '{headline}' is related"


def untold_links(home: Path, items: list[dict], now: datetime) -> list[dict]:
    """related_to_yours for onthat_check: each teammate's item (not yours from
    another machine) that its author linked to one of your shares, if onthat_check has not
    reported that link before. Each one is recorded in links-told.json (the newest
    MAX_LINKS_TOLD kept), so it is reported once. `items` are team_view's, checked on this
    read. The hub sends a link only while both items are current. A broken file is a fresh
    start."""
    shares, _ = load_shares(home)
    raw = _read_json(home / LINKS_TOLD_FILE)
    told = [t for t in raw if isinstance(t, str)] if isinstance(raw, list) else []
    today = now.astimezone().date()
    found = []
    for item in items:
        your_item = item.get("related_to", "")
        key = f"{item['id']}:{your_item}"
        if item["mine"] or your_item not in shares or key in told:
            continue
        told.append(key)
        found.append(
            {
                "who": item["who"],
                "headline": item["headline"],
                "your_item": your_item,
                "last_active": item["active_on"],
                "recency": recency(item["active_on"], today),
            }
        )
    if found:
        try:
            _write_json(home / LINKS_TOLD_FILE, told[-MAX_LINKS_TOLD:])
        except OSError:  # reported again next time rather than never
            pass
    return found
