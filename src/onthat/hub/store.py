"""The hub's SQLite store: members, join codes, devices, items, team groups, history,
and the context packs kept after their items leave the board.

Join codes and device tokens are stored only as SHA-256 hashes; the raw value is returned
once and never written. One connection guarded by one lock: the hub is small, and
sqlite3's module-level thread safety here does not allow sharing a connection unguarded.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from onthat.shared import (
    MAX_NAME,
    TICKET_RE,
    Item,
    check_shared,
    item_from_wire,
    pack_text,
    project_key,
    repo_matches,
)

JOIN_CODE_TTL = timedelta(minutes=15)
MAX_LABEL = 40
MAX_ITEMS = 200
ACTIVE_DAYS = 14  # an item whose session was inactive longer leaves the board
DEVICE_DAYS = 35  # a device unused this long is removed with its items
PACK_DAYS = 180  # a kept pack is deleted this long after its item left the board
MAX_PACKS = 500  # kept packs one read returns, newest first
# 2: items.pack, items.related_to and past_packs; 3: a pack is one paragraph
# of text, no longer a JSON object of four parts.
SCHEMA_VERSION = 3

# The columns of linear_links, kept apart so _migrate can make the table again.
LINEAR_LINKS = """(
    item_id TEXT PRIMARY KEY,
    member_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('comment', 'issue', 'ticket')),
    linear_id TEXT NOT NULL,
    sent TEXT NOT NULL,
    unshared INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT '',
    approved TEXT NOT NULL DEFAULT '',
    number TEXT NOT NULL DEFAULT ''
)"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT, -- a removed member's id is never given to another
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    read_only INTEGER NOT NULL,
    joined_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS join_codes (
    code_hash TEXT PRIMARY KEY,
    member_id INTEGER NOT NULL,
    expires_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS devices (
    token_hash TEXT PRIMARY KEY,
    member_id INTEGER NOT NULL,
    label TEXT NOT NULL,
    created_on TEXT NOT NULL,
    last_auth_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL,
    member_id INTEGER NOT NULL,
    headline TEXT NOT NULL,
    details TEXT NOT NULL,
    project TEXT NOT NULL,
    repo TEXT,
    active_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    projects_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS history (
    project TEXT NOT NULL,
    iso_week TEXT NOT NULL,
    item_id TEXT NOT NULL,
    member_id INTEGER NOT NULL,
    headline TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('appeared', 'left')),
    repo TEXT,
    PRIMARY KEY (project, iso_week, item_id, event)
);
CREATE TABLE IF NOT EXISTS past_packs (
    member_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    headline TEXT NOT NULL,
    details TEXT NOT NULL,
    project TEXT NOT NULL,
    repo TEXT,
    pack TEXT NOT NULL,
    active_on TEXT NOT NULL,
    left_on TEXT NOT NULL,
    PRIMARY KEY (member_id, item_id)
);
CREATE TABLE IF NOT EXISTS linear_links {LINEAR_LINKS};
CREATE TABLE IF NOT EXISTS linear_members (
    member_id INTEGER PRIMARY KEY,
    teams TEXT NOT NULL DEFAULT '',
    checked TEXT NOT NULL DEFAULT '',
    chosen TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS linear_tickets (
    member_id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '',
    tickets TEXT NOT NULL DEFAULT '[]',
    checked TEXT NOT NULL DEFAULT ''
);
"""
# Added to items after the first release, so a hub made before them gets them by ALTER TABLE,
# with these defaults (stage, ticket and linear).
NEW_ITEM_COLUMNS = {"pack": "", "related_to": "", "stage": "plan", "ticket": "", "linear": ""}
# Current items with their sharer's name. A link (related_to) reads as "" unless it names a
# current item of another member: it lasts only while both items are on the board.
TEAM_ITEMS_SQL = (
    "SELECT items.*, members.name AS who,"
    " CASE WHEN EXISTS (SELECT 1 FROM items AS other WHERE other.id = items.related_to"
    " AND other.member_id != items.member_id) THEN items.related_to ELSE '' END AS live_link"
    " FROM items JOIN members ON members.id = items.member_id"
)


@dataclass(frozen=True)
class Member:
    id: int
    email: str
    name: str
    read_only: bool
    joined_on: str


@dataclass(frozen=True)
class Device:
    token_hash: str
    member_id: int
    label: str
    created_on: str
    last_auth_on: str


@dataclass(frozen=True)
class TeamItem:  # an Item plus who shared it
    item: Item
    member_id: int
    who: str
    mine: bool

    def to_wire(self) -> dict:
        return {**self.item.to_wire(), "who": self.who, "mine": self.mine}


@dataclass(frozen=True)
class PastPack:  # a context pack kept after its item left the board
    item: Item  # as it last was on the board, with its pack; related_to is always ""
    member_id: int
    who: str
    mine: bool
    left_on: str  # ISO date in the hub's timezone

    def to_wire(self) -> dict:
        return {
            "item_id": self.item.id,
            "who": self.who,
            "mine": self.mine,
            "headline": self.item.headline,
            "details": self.item.details,
            "project": self.item.project,
            "repo": self.item.repo,
            "pack": self.item.pack,
            "active_on": self.item.active_on,
            "left_on": self.left_on,
        }


@dataclass(frozen=True)
class LinearLink:  # what the hub wrote to Linear for an item
    item_id: str
    member_id: int
    # "issue" (Onthat's own) | "ticket" (the ticket the work is) | "comment" (under the earlier
    # rule)
    kind: str
    linear_id: str
    sent: str  # a hash of the text last written, so only a changed item is written again
    unshared: bool  # unshared on the hub: the writer still has to take it back in Linear
    stage: str  # the stage the issue's state is set for; "closed" once closed; "" never set
    approved: str = ""  # the approval (item.linear) it was last written for; "" from before
    number: str = ""  # Onthat's own issue's number (ENG-12) as Linear last gave it; "" unknown


@dataclass(frozen=True)
class LinearTeams:  # a member's Linear teams, as the hub's Linear writer last looked them up
    teams: tuple[str, ...] = ()  # the team keys Onthat can write to, in Linear's order
    checked: str = ""  # when they were looked up (ISO time); "" never
    chosen: str = ""  # the team the member picked on the Me page; "" none


@dataclass(frozen=True)
class OpenTicket:  # a ticket the member may name as their work, as the hub last read it
    number: str  # e.g. ENG-123
    title: str
    status: str  # the state's name now
    team: str  # the team key
    linear_id: str
    moves: dict[str, str]  # per stage, the state Onthat would move it to; "" none

    def to_wire(self) -> dict:
        """What the laptop gets: no Linear id or team."""
        return {
            "number": self.number,
            "title": self.title,
            "status": self.status,
            "moves": dict(self.moves),
        }


@dataclass(frozen=True)
class LinearTickets:  # a member's open tickets, as the hub's Linear writer last looked them up
    user_id: str = ""  # the member's Linear user id; "" unknown
    tickets: tuple[OpenTicket, ...] = ()
    checked: str = ""  # when they were looked up (ISO time); "" never


@dataclass(frozen=True)
class LinearRow:  # a current item for the Linear writer, with its sharer and its link
    item: Item
    member_id: int
    who: str
    email: str
    link: LinearLink | None


@dataclass(frozen=True)
class FlowEntry:
    project: str
    iso_week: str
    item_id: str
    who: str
    headline: str
    event: str  # "appeared" | "left"


@dataclass(frozen=True)
class PutResult:
    accepted: int
    rejected: list[tuple[str, str]]  # (item id, reason)


def iso_week(day: date) -> str:
    """Like "2026-W41": zero-padded, so weeks also sort correctly as text."""
    year, week, _ = day.isocalendar()
    return f"{year:04d}-W{week:02d}"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _utc(when: datetime) -> str:
    """One stored form for instants, so they also compare correctly as text."""
    return when.astimezone(UTC).isoformat()


class DeviceGone(Exception):
    """The laptop was removed between its sign-in and its write."""


def _still_here(db: sqlite3.Connection, device: Device) -> None:
    """In the write's own transaction, so a removal comes wholly before or wholly after it."""
    known = "SELECT 1 FROM devices WHERE token_hash = ? AND member_id = ?"
    if db.execute(known, (device.token_hash, device.member_id)).fetchone() is None:
        raise DeviceGone


def _clean_name(name: str) -> str:
    """A name that passes check_shared("name"), with room left for a " 99" suffix."""
    clean = " ".join(re.sub(r"[^A-Za-z .'-]", " ", name).split())
    clean = clean.lstrip(" .'-")[: MAX_NAME - 3].rstrip()
    return clean if clean and not check_shared("name", clean) else "Member"


def _clean_label(label: str) -> str:
    clean = " ".join(re.sub(r"[^\w .'-]", " ", label).split())[:MAX_LABEL].strip()
    return clean or "laptop"


def _member(row: sqlite3.Row) -> Member:
    return Member(row["id"], row["email"], row["name"], bool(row["read_only"]), row["joined_on"])


def _row_item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        headline=row["headline"],
        details=row["details"],
        project=row["project"],
        repo=row["repo"],
        active_on=row["active_on"],
        pack=row["pack"],
        related_to=row["related_to"],
        stage=row["stage"],
        ticket=row["ticket"],
        linear=row["linear"],
    )


def _team_item(row: sqlite3.Row, mine_member_id: int | None) -> TeamItem:
    item = replace(_row_item(row), related_to=row["live_link"])
    return TeamItem(item, row["member_id"], row["who"], row["member_id"] == mine_member_id)


def _past_pack(row: sqlite3.Row, mine_member_id: int | None) -> PastPack:
    item = Item(
        id=row["item_id"],
        headline=row["headline"],
        details=row["details"],
        project=row["project"],
        repo=row["repo"],
        active_on=row["active_on"],
        pack=row["pack"],
    )
    mine = row["member_id"] == mine_member_id
    return PastPack(item, row["member_id"], row["who"], mine, row["left_on"])


def _device(row: sqlite3.Row) -> Device:
    return Device(
        row["token_hash"], row["member_id"], row["label"], row["created_on"], row["last_auth_on"]
    )


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.exists():
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        # Deleted rows are zeroed in the file (a removal or an unshare deletes at once), not left in
        # free pages for the file or a backup of it to keep.
        self._db.execute("PRAGMA secure_delete=ON")
        self._db.executescript(SCHEMA)
        _migrate(self._db)
        self._lock = threading.RLock()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Every access, read or write, under the lock; writes commit or roll back whole."""
        with self._lock, self._db:
            yield self._db

    # members

    def add_member(self, email: str, name: str, *, read_only: bool, today: date) -> Member:
        """A new member, or the existing one for this email (a double-clicked Join)."""
        email = email.strip().lower()
        with self._tx() as db:
            existing = db.execute("SELECT * FROM members WHERE email = ?", (email,)).fetchone()
            if existing:
                return _member(existing)
            base = _clean_name(name)
            unique, n = base, 1
            while db.execute("SELECT 1 FROM members WHERE name = ?", (unique,)).fetchone():
                n += 1
                unique = f"{base} {n}"
            cur = db.execute(
                "INSERT INTO members (email, name, read_only, joined_on) VALUES (?, ?, ?, ?)",
                (email, unique, int(read_only), today.isoformat()),
            )
            return Member(cur.lastrowid, email, unique, read_only, today.isoformat())

    def member_by_email(self, email: str) -> Member | None:
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM members WHERE email = ?", (email.strip().lower(),)
            ).fetchone()
        return _member(row) if row else None

    def member(self, member_id: int) -> Member | None:
        with self._tx() as db:
            row = db.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
        return _member(row) if row else None

    def members(self) -> list[Member]:
        with self._tx() as db:
            rows = db.execute("SELECT * FROM members ORDER BY name").fetchall()
        return [_member(r) for r in rows]

    def rename_member(self, member_id: int, name: str) -> list[str]:
        """[] on success, else reasons: check_shared("name") reasons, "taken" or "not_found"."""
        name = " ".join(name.split())  # "Dana  Levi" shows as "Dana Levi": the same name
        reasons = check_shared("name", name)
        if reasons:
            return reasons
        with self._tx() as db:
            if not db.execute("SELECT 1 FROM members WHERE id = ?", (member_id,)).fetchone():
                return ["not_found"]
            taken = db.execute(
                "SELECT 1 FROM members WHERE name = ? AND id != ?", (name, member_id)
            ).fetchone()
            if taken:
                return ["taken"]
            db.execute("UPDATE members SET name = ? WHERE id = ?", (name, member_id))
        return []

    def remove_member(self, member_id: int) -> None:
        """Leaving or being removed deletes everything at once."""
        with self._tx() as db:
            db.execute("DELETE FROM history WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM past_packs WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM items WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM devices WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM join_codes WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM linear_members WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM linear_tickets WHERE member_id = ?", (member_id,))
            db.execute("DELETE FROM members WHERE id = ?", (member_id,))

    # join codes and devices

    def create_join_code(
        self, member_id: int, now: datetime, ttl: timedelta = JOIN_CODE_TTL
    ) -> str:
        code = "ontj_" + secrets.token_urlsafe(24)
        with self._tx() as db:
            db.execute(  # spent and expired codes are worth nothing: drop them
                "DELETE FROM join_codes WHERE used = 1 OR expires_at <= ?", (_utc(now),)
            )
            db.execute(
                "INSERT INTO join_codes (code_hash, member_id, expires_at) VALUES (?, ?, ?)",
                (_hash(code), member_id, _utc(now + ttl)),
            )
        return code

    def redeem_join_code(self, code: str, label: str, now: datetime) -> tuple[str, Member] | None:
        """Single use: (raw device token, member), or None for an unknown, used or expired code."""
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM join_codes WHERE code_hash = ? AND used = 0", (_hash(code),)
            ).fetchone()
            if not row or datetime.fromisoformat(row["expires_at"]) <= now:
                return None
            member = db.execute(
                "SELECT * FROM members WHERE id = ?", (row["member_id"],)
            ).fetchone()
            if not member:
                return None
            db.execute("UPDATE join_codes SET used = 1 WHERE code_hash = ?", (row["code_hash"],))
            token = "ont_" + secrets.token_urlsafe(32)
            today = now.astimezone(UTC).date().isoformat()
            db.execute(
                "INSERT INTO devices (token_hash, member_id, label, created_on, last_auth_on)"
                " VALUES (?, ?, ?, ?, ?)",
                (_hash(token), row["member_id"], _clean_label(label), today, today),
            )
        return token, _member(member)

    def device_for_token(self, token: str, today: date) -> Device | None:
        if not token.startswith("ont_"):
            return None
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM devices WHERE token_hash = ?", (_hash(token),)
            ).fetchone()
            if not row:
                return None
            if row["last_auth_on"] != today.isoformat():
                db.execute(
                    "UPDATE devices SET last_auth_on = ? WHERE token_hash = ?",
                    (today.isoformat(), row["token_hash"]),
                )
        return replace(_device(row), last_auth_on=today.isoformat())

    def devices(self, member_id: int) -> list[Device]:
        with self._tx() as db:
            rows = db.execute(
                "SELECT * FROM devices WHERE member_id = ? ORDER BY created_on, label",
                (member_id,),
            ).fetchall()
        return [_device(r) for r in rows]

    def remove_device(self, token_hash: str) -> None:
        """The device, its items (packs included), and those items' history rows. Packs kept
        after their items left the board are the member's and stay."""
        with self._tx() as db:
            self._remove_device(db, token_hash)

    def _remove_device(self, db: sqlite3.Connection, token_hash: str) -> None:
        db.execute(  # only this device's own rows: ids are client-chosen and can be reused
            "DELETE FROM history WHERE EXISTS (SELECT 1 FROM items WHERE items.id = history.item_id"
            " AND items.member_id = history.member_id AND items.token_hash = ?)",
            (token_hash,),
        )
        db.execute("DELETE FROM items WHERE token_hash = ?", (token_hash,))
        db.execute("DELETE FROM devices WHERE token_hash = ?", (token_hash,))

    # items and history

    def put_items(
        self, device: Device, items: list[Item], unshared: list[str], today: date
    ) -> PutResult:
        """Replace the device's whole shared set.

        New ids are recorded "appeared"; `unshared` ids are deleted with their history rows and
        the member's kept pack; ids dropped any other way are recorded "left" and keep their
        pack; a changed headline is rewritten in its history rows. A rejected
        update keeps the last approved version of that item. An id on another device's board,
        or under another member's kept pack, is "taken". DeviceGone when the device was removed
        since it signed in: nothing is stored.
        """
        week = iso_week(today)
        gone = set(unshared)
        accepted: dict[str, Item] = {}
        rejected: list[tuple[str, str]] = []
        for n, item in enumerate(items):
            if n >= MAX_ITEMS:
                reason = "too_many"
            elif item.id in accepted:
                reason = "duplicate"
            elif item.id in gone:
                reason = "unshared"
            else:  # the caller validated already; the store never trusts that
                reason = ",".join(item_from_wire(item.to_wire())[1])
            if reason:
                rejected.append((item.id, reason))
            else:
                accepted[item.id] = item
        with self._tx() as db:
            _still_here(db, device)
            for item_id in gone:
                db.execute(
                    "DELETE FROM items WHERE id = ? AND token_hash = ?",
                    (item_id, device.token_hash),
                )
                db.execute(  # no trace, unless this member's other device holds the id
                    "DELETE FROM history WHERE item_id = ? AND member_id = ?"
                    " AND item_id NOT IN (SELECT id FROM items WHERE member_id = ?)",
                    (item_id, device.member_id, device.member_id),
                )
                db.execute(  # also after the item left the board
                    "DELETE FROM past_packs WHERE item_id = ? AND member_id = ?",
                    (item_id, device.member_id),
                )
                db.execute(  # the Linear writer takes it back there
                    "UPDATE linear_links SET unshared = 1 WHERE item_id = ? AND member_id = ?",
                    (item_id, device.member_id),
                )
            current = {
                r["id"]: r
                for r in db.execute(
                    "SELECT * FROM items WHERE token_hash = ?", (device.token_hash,)
                ).fetchall()
            }
            for item in list(accepted.values()):
                if _taken(db, item.id, device):
                    del accepted[item.id]
                    rejected.append((item.id, "taken"))
                    continue
                db.execute(  # back on the board: no longer a kept pack
                    "DELETE FROM past_packs WHERE item_id = ? AND member_id = ?",
                    (item.id, device.member_id),
                )
                db.execute(
                    "INSERT OR REPLACE INTO items (id, token_hash, member_id, headline, details,"
                    " project, repo, active_on, pack, related_to, stage, ticket,"
                    " linear) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.id,
                        device.token_hash,
                        device.member_id,
                        item.headline,
                        item.details,
                        item.project,
                        item.repo,
                        item.active_on,
                        item.pack,
                        item.related_to,
                        item.stage,
                        item.ticket,
                        item.linear,
                    ),
                )
                if item.id not in current:
                    _record(
                        db,
                        item.project,
                        week,
                        item.id,
                        device.member_id,
                        item.headline,
                        "appeared",
                        item.repo,
                    )
                db.execute(  # an approved update rewrites the item's rows, earlier weeks too
                    "UPDATE history SET headline = ?"
                    " WHERE item_id = ? AND member_id = ? AND headline != ?",
                    (item.headline, item.id, device.member_id, item.headline),
                )
            # a rejected update keeps its last approved version, but overflow leaves the board
            kept = set(accepted) | {item_id for item_id, why in rejected if why != "too_many"}
            for item_id, old in current.items():
                if item_id not in kept:
                    _keep_pack(db, old, today)
                    db.execute("DELETE FROM items WHERE id = ?", (item_id,))
                    _record(
                        db,
                        old["project"],
                        week,
                        item_id,
                        old["member_id"],
                        old["headline"],
                        "left",
                        old["repo"],
                    )
        return PutResult(len(accepted), rejected)

    def team_items(
        self, *, exclude_token_hash: str | None = None, mine_member_id: int | None = None
    ) -> list[TeamItem]:
        """Every member's items; the asking device's own are left out."""
        with self._tx() as db:
            rows = db.execute(
                TEAM_ITEMS_SQL + " WHERE items.token_hash != ?"
                " ORDER BY items.project, items.active_on DESC, items.headline",
                (exclude_token_hash or "",),
            ).fetchall()
        return [_team_item(r, mine_member_id) for r in rows]

    def items_of(self, member_id: int) -> list[TeamItem]:
        with self._tx() as db:
            rows = db.execute(
                TEAM_ITEMS_SQL + " WHERE items.member_id = ?"
                " ORDER BY items.project, items.active_on DESC, items.headline",
                (member_id,),
            ).fetchall()
        return [_team_item(r, None) for r in rows]

    def expire(self, today: date, *, history_weeks: int) -> None:
        """The daily retention pass. history_weeks <= 0 keeps no history. An item
        leaving here keeps its pack, and kept packs go PACK_DAYS after they left."""
        week = iso_week(today)
        with self._tx() as db:
            stale_devices = db.execute(
                "SELECT token_hash FROM devices WHERE last_auth_on < ?",
                ((today - timedelta(days=DEVICE_DAYS)).isoformat(),),
            ).fetchall()
            for row in stale_devices:
                self._remove_device(db, row["token_hash"])
            inactive = db.execute(
                "SELECT * FROM items WHERE active_on < ?",
                ((today - timedelta(days=ACTIVE_DAYS)).isoformat(),),
            ).fetchall()
            for row in inactive:
                _keep_pack(db, row, today)
                db.execute("DELETE FROM items WHERE id = ?", (row["id"],))
                _record(
                    db,
                    row["project"],
                    week,
                    row["id"],
                    row["member_id"],
                    row["headline"],
                    "left",
                    row["repo"],
                )
            db.execute(
                "DELETE FROM past_packs WHERE left_on < ?",
                ((today - timedelta(days=PACK_DAYS)).isoformat(),),
            )
            if history_weeks <= 0:
                db.execute("DELETE FROM history")
            else:
                oldest = iso_week(today - timedelta(weeks=history_weeks - 1))
                db.execute("DELETE FROM history WHERE iso_week < ?", (oldest,))

    def purge_repos(self, patterns: tuple[str, ...]) -> int:
        """Delete every item and kept pack from a repo matching `patterns` (hub.toml's
        never_share) with its history rows, as an unshare does: the Linear
        writer cancels its open issue. An item that left with no pack is found by its history
        rows; rows recorded before they held the repo age out. Returns how many it deleted."""
        with self._tx() as db:
            rows = db.execute(
                "SELECT id, member_id, repo FROM items"
                " UNION SELECT item_id, member_id, repo FROM past_packs"
                " UNION SELECT item_id, member_id, repo FROM history"
            ).fetchall()
            gone = {(r["id"], r["member_id"]) for r in rows if repo_matches(r["repo"], patterns)}
            for key in gone:
                db.execute("DELETE FROM items WHERE id = ? AND member_id = ?", key)
                db.execute("DELETE FROM past_packs WHERE item_id = ? AND member_id = ?", key)
                db.execute("DELETE FROM history WHERE item_id = ? AND member_id = ?", key)
                db.execute(
                    "UPDATE linear_links SET unshared = 1 WHERE item_id = ? AND member_id = ?", key
                )
        return len(gone)

    def owns_any(self, member_id: int, ids: list[str]) -> bool:
        """Whether unsharing `ids` takes anything of this member's: an item on the board or a
        kept pack. Only such a push skips the 30-s push limit."""
        wanted = json.dumps(ids)  # one parameter however many ids
        with self._tx() as db:
            row = db.execute(
                "SELECT 1 FROM items WHERE member_id = ? AND id IN (SELECT value FROM json_each(?))"
                " UNION ALL SELECT 1 FROM past_packs WHERE member_id = ?"
                " AND item_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                (member_id, wanted, member_id, wanted),
            ).fetchone()
        return row is not None

    def past_packs(
        self,
        *,
        mine_member_id: int | None = None,
        limit: int = MAX_PACKS,
        today: date | None = None,
    ) -> list[PastPack]:
        """Packs kept after their items left the board, newest `left_on` first. With `today`,
        a pack past PACK_DAYS is left out even before `expire` deletes it (the API passes it;
        pages may lag by up to a day)."""
        where, args = [], []
        if today is not None:
            where.append("left_on >= ?")
            args.append((today - timedelta(days=PACK_DAYS)).isoformat())
        sql = (
            "SELECT past_packs.*, members.name AS who FROM past_packs"
            " JOIN members ON members.id = past_packs.member_id"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY left_on DESC, active_on DESC, item_id LIMIT ?"
        with self._tx() as db:
            rows = db.execute(sql, [*args, limit]).fetchall()
        return [_past_pack(r, mine_member_id) for r in rows]

    def flow(self, *, project: str | None, weeks: int, today: date) -> list[FlowEntry]:
        """What appeared and what left the board, per project, over the last `weeks` ISO
        weeks counting this one; newest week first. `project` matches by project_key."""
        if weeks <= 0:
            return []
        oldest = iso_week(today - timedelta(weeks=weeks - 1))
        sql = (
            "SELECT history.*, members.name AS who FROM history"
            " JOIN members ON members.id = history.member_id WHERE iso_week >= ?"
        )
        sql += " ORDER BY iso_week DESC, project, event, headline"
        with self._tx() as db:
            rows = db.execute(sql, [oldest]).fetchall()
        wanted = project_key(project) if project else None
        return [
            FlowEntry(
                r["project"], r["iso_week"], r["item_id"], r["who"], r["headline"], r["event"]
            )
            for r in rows
            if wanted is None or project_key(r["project"]) == wanted
        ]

    # team groups: one version for the whole set

    def groups(self) -> tuple[int, list[dict]]:
        with self._tx() as db:
            version = _groups_version(db)
            rows = db.execute("SELECT name, projects_json FROM team_groups ORDER BY id").fetchall()
        return version, [
            {"name": r["name"], "projects": json.loads(r["projects_json"])} for r in rows
        ]

    def put_groups(
        self, version: int, groups: list[dict], *, by: Device | None = None
    ) -> int | None:
        """Replace the whole set; None when `version` is not the current one (someone else
        saved first: re-read and re-propose). The caller has checked names and projects.
        DeviceGone when `by`, the laptop saving them, was removed since it signed in."""
        with self._tx() as db:
            if by is not None:
                _still_here(db, by)
            if version != _groups_version(db):
                return None
            db.execute("DELETE FROM team_groups")
            for g in groups:
                db.execute(
                    "INSERT INTO team_groups (name, projects_json) VALUES (?, ?)",
                    (g["name"], json.dumps(list(g["projects"]))),
                )
            db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('groups_version', ?)",
                (version + 1,),
            )
        return version + 1

    # what the hub wrote to Linear

    def linear_rows(self) -> list[LinearRow]:
        """Every current item with its sharer's name and email, and its link if this member's
        item has one that is not unshared."""
        with self._tx() as db:
            rows = db.execute(
                "SELECT items.*, members.name AS who, members.email,"
                " l.kind, l.linear_id, l.sent, l.stage AS link_stage,"
                " l.approved AS link_approved, l.number AS link_number"
                " FROM items"
                " JOIN members ON members.id = items.member_id"
                " LEFT JOIN linear_links AS l ON l.item_id = items.id"
                " AND l.member_id = items.member_id AND l.unshared = 0 ORDER BY items.id"
            ).fetchall()
        return [
            LinearRow(
                _row_item(r),
                r["member_id"],
                r["who"],
                r["email"],
                LinearLink(
                    r["id"],
                    r["member_id"],
                    r["kind"],
                    r["linear_id"],
                    r["sent"],
                    False,
                    r["link_stage"],
                    r["link_approved"],
                    r["link_number"],
                )
                if r["kind"]
                else None,
            )
            for r in rows
        ]

    def linear_links(self) -> list[LinearLink]:
        with self._tx() as db:
            rows = db.execute("SELECT * FROM linear_links ORDER BY item_id").fetchall()
        return [
            LinearLink(
                r["item_id"],
                r["member_id"],
                r["kind"],
                r["linear_id"],
                r["sent"],
                bool(r["unshared"]),
                r["stage"],
                r["approved"],
                r["number"],
            )
            for r in rows
        ]

    def save_linear_link(
        self,
        item_id: str,
        member_id: int,
        linear_id: str,
        sent: str,
        stage: str,
        approved: str,
        kind: str = "issue",
        *,
        number: str = "",
    ) -> None:
        """A new link, to Onthat's own issue unless `kind` says otherwise, with the issue's
        number if Linear gave one. An item unshared while it was being written is taken back
        next."""
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO linear_links"
                " (item_id, member_id, kind, linear_id, sent, stage, approved, number, unshared)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?,"
                " NOT EXISTS (SELECT 1 FROM items WHERE id = ? AND member_id = ?))",
                (item_id, member_id, kind, linear_id, sent, stage, approved, number)
                + (item_id, member_id),
            )

    def linear_sent(
        self,
        item_id: str,
        sent: str,
        stage: str,
        approved: str | None = None,
        *,
        number: str = "",
    ) -> None:
        """What the issue last got: its text's hash, the stage its state is for and, when
        given, the approval it was written for and the number Linear gave it then."""
        with self._tx() as db:
            db.execute(
                "UPDATE linear_links SET sent = ?, stage = ?, approved = COALESCE(?, approved),"
                " number = COALESCE(?, number) WHERE item_id = ?",
                (sent, stage, approved, number or None, item_id),
            )

    def save_link_number(self, item_id: str, linear_id: str, number: str) -> None:
        """The number Linear gives the item's link to `linear_id`, looked up afterwards."""
        with self._tx() as db:
            db.execute(
                "UPDATE linear_links SET number = ? WHERE item_id = ? AND linear_id = ?",
                (number, item_id, linear_id),
            )

    def approve_link(self, item_id: str, approved: str) -> None:
        """A link from before links recorded their approval counts as written for the item's
        approval now: its issue stays where it is until it is approved for another team."""
        with self._tx() as db:
            db.execute(
                "UPDATE linear_links SET approved = ? WHERE item_id = ? AND approved = ''",
                (approved, item_id),
            )

    def linear_teams(self, member_id: int) -> LinearTeams:
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM linear_members WHERE member_id = ?", (member_id,)
            ).fetchone()
        if row is None:
            return LinearTeams()
        teams = tuple(t for t in row["teams"].split(",") if t)
        return LinearTeams(teams, row["checked"], row["chosen"])

    def save_linear_teams(self, member: Member, teams: list[str], checked: str) -> None:
        """A member's Linear teams as just looked up; their choice stays. Kept only while that
        member (id and email) still exists: one who left during the lookup is not brought
        back, nor handed to whoever joins next with the same id."""
        with self._tx() as db:
            db.execute(
                "INSERT INTO linear_members (member_id, teams, checked) SELECT ?, ?, ?"
                " WHERE EXISTS (SELECT 1 FROM members WHERE id = ? AND email = ?)"
                " ON CONFLICT (member_id) DO UPDATE SET teams = excluded.teams,"
                " checked = excluded.checked",
                (member.id, ",".join(teams), checked, member.id, member.email),
            )

    def choose_linear_team(self, member_id: int, team: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO linear_members (member_id, chosen) SELECT ?, ?"
                " WHERE EXISTS (SELECT 1 FROM members WHERE id = ?)"
                " ON CONFLICT (member_id) DO UPDATE SET chosen = excluded.chosen",
                (member_id, team, member_id),
            )

    def linear_tickets(self, member_id: int) -> LinearTickets:
        """A member's open tickets as last looked up. A stored entry that no longer makes an
        OpenTicket (_open_ticket) is skipped, never raised: the next refresh writes them anew."""
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM linear_tickets WHERE member_id = ?", (member_id,)
            ).fetchone()
        if row is None:
            return LinearTickets()
        try:
            stored = json.loads(row["tickets"])
        except (ValueError, RecursionError):
            stored = []
        found = (_open_ticket(t) for t in (stored if isinstance(stored, list) else []))
        tickets = tuple(t for t in found if t is not None)
        return LinearTickets(row["user_id"], tickets, row["checked"])

    def save_linear_tickets(
        self, member: Member, user_id: str, tickets: list[OpenTicket], checked: str
    ) -> None:
        """A member's open tickets as just looked up, replacing the last. Kept only while that
        member (id and email) still exists, as save_linear_teams does."""
        stored = json.dumps([dataclasses.asdict(t) for t in tickets])
        with self._tx() as db:
            db.execute(
                "INSERT INTO linear_tickets (member_id, user_id, tickets, checked)"
                " SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM members WHERE id = ? AND email = ?)"
                " ON CONFLICT (member_id) DO UPDATE SET user_id = excluded.user_id,"
                " tickets = excluded.tickets, checked = excluded.checked",
                (member.id, user_id, stored, checked, member.id, member.email),
            )

    def linear_workspace(self) -> str:
        """The Linear workspace's url key (the acme of linear.app/acme); "" until it is read."""
        with self._tx() as db:
            row = db.execute("SELECT value FROM meta WHERE key = 'linear_workspace'").fetchone()
        return row["value"] if row else ""

    def save_linear_workspace(self, key: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('linear_workspace', ?)", (key,)
            )

    def linear_link_states(self, member_id: int) -> dict[str, str]:
        """Where each of the member's current items goes in Linear, for their laptop: "ticket:N"
        (written to that ticket), "stopped:N" (that ticket refused it for good) or "issue"
        (an Onthat issue, whatever was approved). A link counts only once the writer has written
        it for the item's approval now (items.linear): until then the laptop goes by the
        item's own stamp, as the old link says nothing of what was approved since. Items with
        no link, and comment links, are out."""
        rows = self._links_now(member_id)
        return {r["item_id"]: _link_state(r["kind"], r["stage"], r["approved"]) for r in rows}

    def linear_issue_numbers(self, member_id: int) -> dict[str, str]:
        """The number (ENG-12) of each issue linear_link_states calls "issue", once the writer
        knows it: the member's laptop names the issue an update rewrites."""
        rows = self._links_now(member_id)
        return {
            r["item_id"]: r["number"]
            for r in rows
            if r["kind"] == "issue" and TICKET_RE.fullmatch(r["number"])
        }

    def _links_now(self, member_id: int) -> list[sqlite3.Row]:
        """The member's issue and ticket links written for their items' approval now."""
        with self._tx() as db:
            return db.execute(
                "SELECT l.item_id, l.kind, l.stage, l.approved, l.number FROM linear_links AS l"
                " JOIN items ON items.id = l.item_id AND items.member_id = l.member_id"
                " WHERE l.member_id = ? AND l.kind IN ('issue', 'ticket')"
                " AND l.approved = items.linear ORDER BY l.item_id",
                (member_id,),
            ).fetchall()

    def drop_linear_link(self, item_id: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM linear_links WHERE item_id = ?", (item_id,))

    def snapshot_hash(self) -> str:
        """Changes when any item's text, project, repo or owner changes. active_on is left
        out: a day passing is not new work for the overlaps job."""
        with self._tx() as db:
            rows = db.execute(
                "SELECT id, member_id, headline, details, project, repo FROM items ORDER BY id"
            ).fetchall()
        return hashlib.sha256(json.dumps([list(r) for r in rows]).encode()).hexdigest()


def _migrate(db: sqlite3.Connection) -> None:
    """Bring a hub made before context packs, or before packs were one paragraph, to
    SCHEMA_VERSION; a no-op once it is there. New tables come from SCHEMA (IF NOT EXISTS); new
    item columns need ALTER TABLE; a version-2 pack, stored as a JSON object of four parts, is
    rewritten once as its text (pack_text; a malformed one becomes no pack)."""
    have = {row["name"] for row in db.execute("PRAGMA table_info(items)")}
    links = {row["name"] for row in db.execute("PRAGMA table_info(linear_links)")}
    history = {row["name"] for row in db.execute("PRAGMA table_info(history)")}
    stored = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    with db:
        for column, default in NEW_ITEM_COLUMNS.items():
            if column not in have:
                db.execute(
                    f"ALTER TABLE items ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'"
                )
        if "stage" not in links:  # since Onthat moves its issues' states
            db.execute("ALTER TABLE linear_links ADD COLUMN stage TEXT NOT NULL DEFAULT ''")
        if "approved" not in links:  # since each issue goes to its sharer's team
            db.execute("ALTER TABLE linear_links ADD COLUMN approved TEXT NOT NULL DEFAULT ''")
        if "number" not in links:  # since an approval names the issue an update rewrites
            db.execute("ALTER TABLE linear_links ADD COLUMN number TEXT NOT NULL DEFAULT ''")
        sql = db.execute("SELECT sql FROM sqlite_master WHERE name = 'linear_links'").fetchone()
        if sql is not None and "'ticket'" not in sql["sql"]:  # since links may be to a ticket
            _rebuild_linear_links(db)
        if "repo" not in history:  # since never_share purges history too
            db.execute("ALTER TABLE history ADD COLUMN repo TEXT")
        if stored is not None and stored["value"] < 3:
            for table in ("items", "past_packs"):
                rows = db.execute(f"SELECT rowid, pack FROM {table} WHERE pack != ''").fetchall()
                for row in rows:
                    text = _pack_from_json(row["pack"])
                    db.execute(f"UPDATE {table} SET pack = ? WHERE rowid = ?", (text, row["rowid"]))
        db.execute(  # a missing or lower version is raised; a higher one is never relabelled
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value WHERE value < excluded.value",
            (SCHEMA_VERSION,),
        )


def _open_ticket(raw: object) -> OpenTicket | None:
    """A stored ticket (save_linear_tickets) made again, or None: exactly OpenTicket's keys,
    each a string but `moves`, strings by stage."""
    names = sorted(f.name for f in dataclasses.fields(OpenTicket))
    if not isinstance(raw, dict) or sorted(raw) != names or not isinstance(raw["moves"], dict):
        return None
    texts = [raw[n] for n in names if n != "moves"] + [*raw["moves"], *raw["moves"].values()]
    return OpenTicket(**raw) if all(isinstance(t, str) for t in texts) else None


def _link_state(kind: str, stage: str, approved: str) -> str:
    """A link's state for the laptop: see Store.linear_link_states."""
    if kind == "issue":
        return "issue"
    return "stopped:" + approved.removeprefix("ticket:") if stage == "stopped" else approved


def _rebuild_linear_links(db: sqlite3.Connection) -> None:
    """linear_links with kind 'ticket' allowed: SQLite cannot alter a CHECK, so the table is
    made again, every row and column copied, in the caller's transaction. The CREATE commits
    on its own, so a start cut short after it leaves linear_links_new behind: dropped first."""
    db.execute("DROP TABLE IF EXISTS linear_links_new")
    db.execute(f"CREATE TABLE linear_links_new {LINEAR_LINKS}")
    columns = "item_id, member_id, kind, linear_id, sent, unshared, stage, approved, number"
    db.execute(f"INSERT INTO linear_links_new ({columns}) SELECT {columns} FROM linear_links")
    db.execute("DROP TABLE linear_links")
    db.execute("ALTER TABLE linear_links_new RENAME TO linear_links")


def _pack_from_json(stored: str) -> str:
    """A version-2 stored pack as one paragraph, or '' when it is not a four-part object."""
    try:
        raw = json.loads(stored)
    except (ValueError, RecursionError):
        return ""
    return (pack_text(raw) if isinstance(raw, dict) else None) or ""


def _taken(db: sqlite3.Connection, item_id: str, device: Device) -> bool:
    """Another device holds this id on the board, or another member keeps a pack under it."""
    holder = db.execute("SELECT token_hash FROM items WHERE id = ?", (item_id,)).fetchone()
    if holder and holder["token_hash"] != device.token_hash:
        return True
    keeper = db.execute(
        "SELECT 1 FROM past_packs WHERE item_id = ? AND member_id != ?",
        (item_id, device.member_id),
    ).fetchone()
    return keeper is not None


def _keep_pack(db: sqlite3.Connection, row: sqlite3.Row, today: date) -> None:
    """An item leaving the board keeps its pack, if it still passes the
    checks: the copy is one more hop. `left_on` is today in the hub's timezone. A member keeps
    at most their newest MAX_ITEMS packs, so one laptop churning ids can't crowd out the
    team's (a read returns at most MAX_PACKS)."""
    if not row["pack"] or item_from_wire(_row_item(row).to_wire())[0] is None:
        return
    db.execute(
        "INSERT OR REPLACE INTO past_packs (member_id, item_id, headline, details, project, repo,"
        " pack, active_on, left_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            row["member_id"],
            row["id"],
            row["headline"],
            row["details"],
            row["project"],
            row["repo"],
            row["pack"],
            row["active_on"],
            today.isoformat(),
        ),
    )
    db.execute(
        "DELETE FROM past_packs WHERE member_id = ? AND item_id NOT IN (SELECT item_id FROM"
        " past_packs WHERE member_id = ? ORDER BY left_on DESC, active_on DESC, item_id LIMIT ?)",
        (row["member_id"], row["member_id"], MAX_ITEMS),
    )


def _record(
    db: sqlite3.Connection,
    project: str,
    week: str,
    item_id: str,
    member_id: int,
    headline: str,
    event: str,
    repo: str | None,
) -> None:
    db.execute(  # ids are chosen by clients: a row that is another member's is never replaced
        "INSERT INTO history (project, iso_week, item_id, member_id, headline, event, repo)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (project, iso_week, item_id, event)"
        " DO UPDATE SET headline = excluded.headline, repo = excluded.repo"
        " WHERE history.member_id = excluded.member_id",
        (project, week, item_id, member_id, headline, event, repo),
    )


def _groups_version(db: sqlite3.Connection) -> int:
    row = db.execute("SELECT value FROM meta WHERE key = 'groups_version'").fetchone()
    return row["value"] if row else 0
