import dataclasses
import json
import sqlite3
import stat
from datetime import UTC, date, datetime, timedelta

import pytest

from onthat.hub.store import (
    LINEAR_LINKS,
    PACK_DAYS,
    DeviceGone,
    LinearTickets,
    OpenTicket,
    Store,
)
from onthat.shared import Item

NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
TODAY = date(2026, 10, 5)  # ISO week 2026-W41
WEEK_AGO = TODAY - timedelta(weeks=1)
MARKER = b"Zanzibar-ocelot-quokka"
PACK = "Kept retries in the worker, in the ledger."


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "hub" / "hub.db")


def _join(store, email, label="laptop", day=TODAY):
    name = email.split("@")[0].title()
    m = store.member_by_email(email) or store.add_member(email, name, read_only=False, today=TODAY)
    token = store.redeem_join_code(store.create_join_code(m.id, NOW), label, NOW)[0]
    return store.device_for_token(token, day)


def _id(n):
    return f"{n:016x}"


def _item(n, headline="", active_on=TODAY, pack=None):
    text = (headline or f"Cache thumbnails step {n}", "Adds a cache.", "Grid", "acme/mobile")
    return Item(_id(n), *text, active_on.isoformat(), pack or "")


def _kept(store, today=TODAY):
    return {(k.who, k.item.id, k.left_on) for k in store.past_packs(today=today)}


def _history(store, today=TODAY):
    flow = store.flow(project=None, weeks=52, today=today)
    return {(e.iso_week, e.who, e.item_id, e.headline, e.event) for e in flow}


def test_a_push_replaces_only_the_calling_devices_set(store):
    dana, kim = _join(store, "dana@example.com"), _join(store, "kim@example.com")
    store.put_items(dana, [_item(1, "Cache thumbnails")], [], TODAY)
    assert store.put_items(kim, [_item(1, "Mine now")], [], TODAY).rejected == [(_id(1), "taken")]
    store.put_items(kim, [], [_id(1)], TODAY)
    bad = store.put_items(dana, [_item(1, "Edit /etc/hosts now")], [], TODAY)
    assert bad.rejected == [(_id(1), "path:headline")]
    assert [(t.who, t.item.headline) for t in store.team_items()] == [("Dana", "Cache thumbnails")]
    assert {h[4] for h in _history(store)} == {"appeared"}
    store.put_items(dana, [_item(n) for n in range(200)], [], TODAY)
    fresh = [_item(n) for n in range(200, 400)]
    big = store.put_items(dana, fresh + [_item(n) for n in range(200)], [], TODAY)
    assert big.accepted == 200 and {why for _, why in big.rejected} == {"too_many"}
    assert {t.item.id for t in store.items_of(dana.member_id)} == {i.id for i in fresh}


def test_history_records_appeared_and_left_and_approved_headlines(store):
    dana = _join(store, "dana@example.com")
    store.put_items(dana, [_item(1, "Cache thumbnails"), _item(2, "Resize")], [], WEEK_AGO)
    store.put_items(dana, [_item(2, "Resize")], [], TODAY)
    assert _history(store) == {
        ("2026-W40", "Dana", _id(1), "Cache thumbnails", "appeared"),
        ("2026-W40", "Dana", _id(2), "Resize", "appeared"),
        ("2026-W41", "Dana", _id(1), "Cache thumbnails", "left"),
    }
    store.put_items(dana, [_item(1, "Cache and resize"), _item(2, "Resize")], [], TODAY)
    assert {h[3] for h in _history(store) if h[2] == _id(1)} == {"Cache and resize"}


def test_an_unshare_removes_only_that_members_trace_even_with_a_reused_id(store):
    dana, kim = _join(store, "dana@example.com"), _join(store, "kim@example.com")
    store.put_items(dana, [_item(1, "Dana's"), _item(2, "Resize")], [], WEEK_AGO)
    store.put_items(dana, [_item(2, "Resize")], [], WEEK_AGO)  # item 1 left: its id is free
    dana_rows = _history(store)
    store.put_items(kim, [_item(1, "Kim's")], [], WEEK_AGO)
    store.put_items(kim, [_item(1, "Kim's again")], [], WEEK_AGO)
    store.put_items(kim, [_item(1, "Kim's again")], [_id(1)], WEEK_AGO)  # the unshare wins
    store.put_items(_join(store, "dana@example.com", "home"), [], [_id(2)], WEEK_AGO)
    assert _history(store) == dana_rows
    store.put_items(kim, [_item(1, "Kim's")], [], TODAY)
    store.put_items(dana, [], [_id(1), _id(2)], TODAY)
    assert _history(store) == {("2026-W41", "Kim", _id(1), "Kim's", "appeared")}
    assert [t.who for t in store.team_items()] == ["Kim"]


def test_removing_a_member_erases_them_from_the_private_db_file(tmp_path):
    path = tmp_path / "hub" / "hub.db"
    store = Store(path)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    work, home = _join(store, "dana@example.com", "work"), _join(store, "dana@example.com", "home")
    kim = _join(store, "kim@example.com")
    store.put_items(kim, [_item(1, "Kim's")], [], WEEK_AGO)
    store.put_items(kim, [], [], WEEK_AGO)  # left: the id is free again
    store.put_items(work, [_item(1), _item(2, pack=f"{PACK} {MARKER.decode()}")], [], TODAY)
    store.put_items(work, [_item(1)], [], TODAY)  # item 2 left the board: its pack is kept
    store.put_items(home, [_item(3, MARKER.decode())], [], TODAY)
    store.remove_device(work.token_hash)  # its items go; the member's kept pack stays
    assert [d.label for d in store.devices(work.member_id)] == ["home"]
    assert [t.item.id for t in store.team_items()] == [_id(3)]
    assert _kept(store) == {("Dana", _id(2), TODAY.isoformat())}
    history = {(h[1], h[2]) for h in _history(store)}
    assert history == {("Kim", _id(1)), ("Dana", _id(2)), ("Dana", _id(3))}
    store.create_join_code(home.member_id, NOW)
    store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert MARKER in path.read_bytes()
    store.remove_member(home.member_id)
    store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert MARKER not in path.read_bytes()
    db = sqlite3.connect(path)
    for table in ("members", "items", "history", "devices", "join_codes", "past_packs"):
        column = "id" if table == "members" else "member_id"
        sql = f"SELECT COUNT(*) FROM {table} WHERE {column} = ?"
        assert db.execute(sql, (home.member_id,)).fetchone() == (0,), table
    assert {h[1] for h in _history(store)} == {"Kim"}


def test_expire_drops_inactive_items_unused_devices_and_old_history(store):
    later = TODAY + timedelta(days=36)  # 2026-W46
    old = _join(store, "dana@example.com")
    fresh = _join(store, "kim@example.com", day=later - timedelta(days=35))
    store.put_items(old, [_item(1, active_on=later)], [], TODAY)
    items = [_item(n, active_on=later - timedelta(days)) for n, days in ((2, 14), (3, 15))]
    store.put_items(fresh, items, [], TODAY)
    store.expire(later, history_weeks=6)
    assert store.devices(old.member_id) == [] and len(store.devices(fresh.member_id)) == 1
    assert [t.item.id for t in store.team_items()] == [_id(2)]
    assert {(h[0], h[2], h[4]) for h in _history(store, later)} == {
        ("2026-W41", _id(2), "appeared"),
        ("2026-W41", _id(3), "appeared"),
        ("2026-W46", _id(3), "left"),
    }
    store.expire(later, history_weeks=5)
    assert {(h[0], h[2]) for h in _history(store, later)} == {("2026-W46", _id(3))}
    store.expire(later, history_weeks=0)
    assert _history(store, later) == set()


def test_a_hub_made_before_packs_migrates_with_items_and_history_intact(tmp_path):
    path = tmp_path / "hub" / "hub.db"
    old = Store(path)
    dana = _join(old, "dana@example.com")
    old.put_items(dana, [_item(1), _item(2)], [], WEEK_AGO)
    old.put_items(dana, [_item(1)], [], TODAY)
    before = ([t.item for t in old.team_items()], _history(old))
    old._db.executescript(  # back to the schema before packs
        "ALTER TABLE items DROP COLUMN pack; ALTER TABLE items DROP COLUMN related_to;"
        " ALTER TABLE items DROP COLUMN stage; ALTER TABLE items DROP COLUMN ticket;"
        " DROP TABLE past_packs; ALTER TABLE linear_links DROP COLUMN stage;"
        " ALTER TABLE history DROP COLUMN repo;"
        " DELETE FROM meta WHERE key = 'schema_version';"
    )
    old._db.close()
    store = Store(path)
    assert ([t.item for t in store.team_items()], _history(store)) == before  # stage plan
    assert len(store.linear_rows()) == 1 and store.linear_links() == []  # links get a stage
    store.put_items(dana, [dataclasses.replace(_item(1), stage="pr", ticket="ENG-7")], [], TODAY)
    assert [(t.item.stage, t.item.ticket) for t in store.team_items()] == [("pr", "ENG-7")]
    store.put_items(dana, [_item(1, pack=PACK), _item(2, pack=PACK)], [], TODAY)
    store.put_items(dana, [_item(1, pack=PACK)], [], TODAY)  # item 2's pack is kept
    assert [t.item.pack for t in Store(path).team_items()] == [PACK]  # reopening changes nothing
    version = "SELECT value FROM meta WHERE key = 'schema_version'"
    assert Store(path)._db.execute(version).fetchone()[0] == 3  # written when it was missing
    four = '{"code": "the ledger", "decided": "Kept retries.", "failed": "", "gotchas": ""}'
    for sql in ("UPDATE items SET pack = ?", "UPDATE past_packs SET pack = ?"):
        store._db.execute(sql, (four,))  # as a schema-2 hub stored a pack
    store._db.execute("UPDATE meta SET value = 2 WHERE key = 'schema_version'")
    store._db.commit()
    store = Store(path)  # converted once, to one paragraph
    packs = [t.item.pack for t in store.team_items()] + [k.item.pack for k in store.past_packs()]
    assert packs == ["Kept retries. the ledger"] * 2
    assert store._db.execute(version).fetchone()[0] == 3
    store._db.execute("UPDATE meta SET value = 4 WHERE key = 'schema_version'")
    store._db.commit()
    assert Store(path)._db.execute(version).fetchone()[0] == 4  # a newer version is not relabelled


def test_a_pack_outlives_its_item_both_ways_off_the_board_for_pack_days(store):
    dana = _join(store, "dana@example.com")
    old = [_item(n, pack=pack, active_on=WEEK_AGO) for n, pack in ((2, PACK), (3, None))]
    store.put_items(dana, [_item(1, pack=PACK), *old], [], TODAY)
    store.put_items(dana, old, [], TODAY)  # the laptop stops sending item 1
    later = TODAY + timedelta(days=8)
    store.expire(later, history_weeks=8)  # items 2 and 3 were inactive too long
    assert store.team_items() == []
    assert _kept(store, later) == {("Dana", _id(1), "2026-10-05"), ("Dana", _id(2), "2026-10-13")}
    [newest] = store.past_packs(today=later, limit=1)
    assert newest.item == old[0]
    last = TODAY + timedelta(days=PACK_DAYS)
    assert {k[1] for k in _kept(store, last)} == {_id(1), _id(2)}
    assert {k[1] for k in _kept(store, last + timedelta(days=1))} == {_id(2)}
    store.expire(last + timedelta(days=1), history_weeks=8)
    assert {k.item.id for k in store.past_packs()} == {_id(2)}  # deleted, not hidden


def test_a_kept_pack_is_only_its_members_to_bring_back_or_unshare(store):
    work, kim = _join(store, "dana@example.com", "work"), _join(store, "kim@example.com")
    store.put_items(work, [_item(1, pack=PACK), _item(2, pack=PACK)], [], TODAY)
    store.put_items(work, [], [], TODAY)  # both left the board; their packs are kept
    taken = store.put_items(kim, [_item(1, "Kim's")], [_id(2)], TODAY)
    assert taken.rejected == [(_id(1), "taken")]
    assert _kept(store) == {("Dana", _id(1), "2026-10-05"), ("Dana", _id(2), "2026-10-05")}
    home = _join(store, "dana@example.com", "home")
    assert store.put_items(home, [_item(1, pack=PACK)], [_id(2)], TODAY).accepted == 1
    assert [t.who for t in store.team_items()] == ["Dana"] and _kept(store) == set()


def test_a_member_keeps_only_their_newest_200_packs(store):
    dana = _join(store, "dana@example.com")
    store.put_items(dana, [_item(n, pack=PACK) for n in range(1, 201)], [], WEEK_AGO)
    store.put_items(dana, [_item(201, pack=PACK)], [], WEEK_AGO)  # 200 leave: all kept
    store.put_items(dana, [], [], TODAY)  # one more leaves: the oldest kept pack goes
    assert len(_kept(store)) == 200 and ("Dana", _id(201), "2026-10-05") in _kept(store)


def test_join_codes_are_single_use_short_lived_and_stored_only_as_hashes(store, tmp_path):
    m = store.add_member("dana@example.com", "Dana", read_only=False, today=TODAY)
    code, late = store.create_join_code(m.id, NOW), store.create_join_code(m.id, NOW)
    assert store.redeem_join_code(late, "late", NOW + timedelta(minutes=15)) is None
    token, member = store.redeem_join_code(code, "laptop", NOW + timedelta(minutes=14))
    assert member == m and store.redeem_join_code(code, "again", NOW) is None
    assert [d.label for d in store.devices(m.id)] == ["laptop"]
    db = sqlite3.connect(tmp_path / "hub" / "hub.db")
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    dump = repr([db.execute(f"SELECT * FROM {t}").fetchall() for t in tables])
    for secret in (code, late, token):
        assert secret.partition("_")[2] not in dump
    pending = store.create_join_code(m.id, NOW)
    store.remove_member(m.id)
    assert store.redeem_join_code(pending, "laptop", NOW) is None


def test_members_are_one_per_email_with_unique_names_and_groups_need_the_version(store):
    def add(email, name):
        return store.add_member(email, name, read_only=False, today=TODAY)

    dana = add("Dana@Example.com", "Dana")
    assert add("dana@example.COM", "Other") == dana == store.member_by_email("DANA@example.com")
    assert add("dana@other.org", "dana").name == "dana 2"
    assert add("x@example.com", "www.x.com").name == "Member"
    kim = add("kim@example.com", "Kim")
    assert store.rename_member(kim.id, "DANA") == ["taken"]
    assert store.rename_member(kim.id, " Kim   Park ") == []  # kept as it shows, one space each
    assert store.member(kim.id).name == "Kim Park"
    assert store.rename_member(kim.id, "Kim 2") == ["bad_name:name"]
    assert store.rename_member(kim.id, "Kim Park") == []
    assert store.member(kim.id).name == "Kim Park"
    first = [{"name": "First", "projects": ["A"]}]
    assert store.put_groups(0, first) == 1
    assert store.put_groups(0, [{"name": "Second", "projects": ["B"]}]) is None
    assert store.groups() == (1, first)


def _old_links_table(path):
    """A hub from before ticket links: linear_links made with the two-kind CHECK, one issue."""
    old = Store(path)
    dana = _join(old, "dana@example.com")
    old.put_items(dana, [_item(1), _item(2)], [], TODAY)
    old._db.executescript(
        "DROP TABLE linear_links; CREATE TABLE linear_links ("
        " item_id TEXT PRIMARY KEY, member_id INTEGER NOT NULL,"
        " kind TEXT NOT NULL CHECK (kind IN ('comment', 'issue')),"
        " linear_id TEXT NOT NULL, sent TEXT NOT NULL, unshared INTEGER NOT NULL DEFAULT 0,"
        " stage TEXT NOT NULL DEFAULT '', approved TEXT NOT NULL DEFAULT '');"
    )
    with old._db:  # as that hub wrote it: no number
        old._db.execute(
            "INSERT INTO linear_links (item_id, member_id, kind, linear_id, sent, stage, approved)"
            " VALUES (?, ?, 'issue', 'issue-1', 'h', 'plan', 'issue:ENG')",
            (_id(1), dana.member_id),
        )
    old._db.close()
    return dana


def test_a_hub_from_before_ticket_links_keeps_its_links_and_takes_ticket_ones(tmp_path):
    path = tmp_path / "hub" / "hub.db"
    dana = _old_links_table(path)
    store = Store(path)
    assert [(k.linear_id, k.kind, k.approved, k.number) for k in store.linear_links()] == [
        ("issue-1", "issue", "issue:ENG", "")  # its number is looked up later
    ]
    store.save_linear_link(
        _id(2), dana.member_id, "t-1", "x", "plan", "ticket:ENG-123", kind="ticket"
    )
    assert {k.linear_id: k.kind for k in store.linear_links()} == {
        "issue-1": "issue",
        "t-1": "ticket",
    }
    store.save_link_number(_id(1), "issue-1", "ENG-12")
    reopened = Store(path).linear_links()  # opening it again changes nothing
    assert [(k.linear_id, k.number) for k in reopened] == [("issue-1", "ENG-12"), ("t-1", "")]


def test_a_migration_cut_short_after_making_the_new_links_table_is_done_at_the_next_start(
    tmp_path,
):
    """CREATE TABLE commits on its own: a start that failed after it (a full disk, a kill)
    leaves linear_links_new behind, with the old linear_links whole."""
    path = tmp_path / "hub" / "hub.db"
    dana = _old_links_table(path)
    db = sqlite3.connect(path)
    db.execute(
        "INSERT INTO linear_links (item_id, member_id, kind, linear_id, sent, stage, approved)"
        " VALUES (?, ?, 'comment', 'comment-2', 'h2', '', '')",
        (_id(2), dana.member_id),
    )
    db.execute(f"CREATE TABLE linear_links_new {LINEAR_LINKS}")
    db.execute(  # partly copied
        "INSERT INTO linear_links_new"
        " (item_id, member_id, kind, linear_id, sent, unshared, stage, approved)"
        " SELECT * FROM linear_links"
    )
    db.commit()
    db.close()
    store = Store(path)
    assert [dataclasses.astuple(k) for k in store.linear_links()] == [
        (_id(1), dana.member_id, "issue", "issue-1", "h", False, "plan", "issue:ENG", ""),
        (_id(2), dana.member_id, "comment", "comment-2", "h2", False, "", "", ""),
    ]
    store.save_linear_link(_id(2), dana.member_id, "t-1", "x", "plan", "ticket:ENG-1", "ticket")
    assert {k.linear_id: k.kind for k in store.linear_links()} == {
        "issue-1": "issue",
        "t-1": "ticket",
    }


TICKET = OpenTicket("ENG-123", "Grid is slow", "Todo", "ENG", "lin-1", {"plan": "", "pr": "Done"})


def test_a_members_open_tickets_are_kept_whole_and_go_with_the_member(store):
    dana = _join(store, "dana@example.com")
    member = store.member(dana.member_id)
    checked = NOW.isoformat()
    assert store.linear_tickets(member.id) == LinearTickets()
    store.save_linear_tickets(member, "u-1", [TICKET], checked)
    assert store.linear_tickets(member.id) == LinearTickets("u-1", (TICKET,), checked)
    assert TICKET.to_wire() == {
        "number": "ENG-123",
        "title": "Grid is slow",
        "status": "Todo",
        "moves": {"plan": "", "pr": "Done"},
    }
    store.save_linear_tickets(member, "u-2", [], checked)  # replaced, not added to
    assert store.linear_tickets(member.id) == LinearTickets("u-2", (), checked)
    store.remove_member(member.id)
    assert store.linear_tickets(member.id) == LinearTickets()
    store.save_linear_tickets(member, "u-1", [TICKET], checked)  # one who left stays gone
    assert store.linear_tickets(member.id) == LinearTickets()


def test_a_stored_ticket_that_no_longer_reads_is_skipped(store):
    dana = _join(store, "dana@example.com")
    member = store.member(dana.member_id)
    store.save_linear_tickets(member, "u-1", [TICKET], NOW.isoformat())
    good = dataclasses.asdict(TICKET)
    for stored, kept in [
        ([good, {"number": "ENG-9"}, "ENG-10", good | {"moves": "x"}, good | {"more": 1}], 1),
        ([good | {"title": 7}, good | {"moves": {"plan": 1}}], 0),
        ("not json", 0),
        ({"number": "ENG-1"}, 0),
    ]:
        text = stored if isinstance(stored, str) else json.dumps(stored)
        with store._tx() as db:
            db.execute("UPDATE linear_tickets SET tickets = ?", (text,))
        assert store.linear_tickets(member.id).tickets == (TICKET,) * kept, stored


def test_the_linear_workspace_is_kept_in_meta(store):
    assert store.linear_workspace() == ""
    store.save_linear_workspace("acme")
    store.save_linear_workspace("acme-2")
    assert store.linear_workspace() == "acme-2"


def _stamped(n, linear):
    return dataclasses.replace(_item(n), linear=linear)


# each item approved as its link below was written for
STAMPS = {1: "ticket:ENG-123", 2: "ticket:ENG-124", 3: "issue:ENG", 4: "ticket:ENG-125"}
STAMPS |= {5: "issue:ENG", 6: "comment:ENG-1", 7: "issue:ENG"}


def test_link_states_say_where_each_current_item_of_the_member_goes(store):
    dana, kim = _join(store, "dana@example.com"), _join(store, "kim@example.com")
    store.put_items(dana, [_stamped(n, STAMPS[n]) for n in range(1, 7)], [], TODAY)
    store.put_items(kim, [_stamped(7, STAMPS[7])], [], TODAY)
    link = store.save_linear_link
    link(_id(1), dana.member_id, "t1", "h", "commit", "ticket:ENG-123", kind="ticket")
    link(_id(2), dana.member_id, "t2", "h", "stopped", "ticket:ENG-124", kind="ticket")
    link(_id(3), dana.member_id, "i3", "h", "plan", "issue:ENG")
    link(_id(4), dana.member_id, "i4", "h", "plan", "ticket:ENG-125")  # a fallback issue
    link(_id(5), dana.member_id, "gone", "h", "plan", "issue:ENG")
    link(_id(7), kim.member_id, "i7", "h", "plan", "issue:ENG")
    link(_id(6), dana.member_id, "c6", "h", "", "comment:ENG-1", kind="comment")
    store.put_items(dana, [_stamped(n, STAMPS[n]) for n in (1, 2, 3, 4, 6)], [], TODAY)  # 5 left
    assert store.linear_link_states(dana.member_id) == {
        _id(1): "ticket:ENG-123",
        _id(2): "stopped:ENG-124",
        _id(3): "issue",
        _id(4): "issue",
    }


def test_issue_numbers_go_only_with_the_issue_links_the_member_is_told_of(store):
    """A number is told where linear_link_states says "issue" (a fallback issue too), once
    known and well formed; never a ticket's, another member's, or one written for an earlier
    approval. A later write keeps it unless Linear gave another; a lookup is for its issue."""
    dana, kim = _join(store, "dana@example.com"), _join(store, "kim@example.com")
    stamps = {1: "issue:ENG", 2: "ticket:ENG-125", 3: "issue:ENG", 4: "ticket:ENG-123"}
    stamps |= {5: "issue:ENG", 6: "issue:ENG"}
    store.put_items(dana, [_stamped(n, stamps[n]) for n in range(1, 7)], [], TODAY)
    store.put_items(kim, [_stamped(7, "issue:ENG")], [], TODAY)
    link = store.save_linear_link
    link(_id(1), dana.member_id, "i1", "h", "plan", "issue:ENG", number="ENG-11")
    link(_id(2), dana.member_id, "i2", "h", "plan", "ticket:ENG-125", number="ENG-12")
    link(_id(3), dana.member_id, "i3", "h", "plan", "issue:ENG")  # not known yet
    link(_id(4), dana.member_id, "t4", "h", "plan", "ticket:ENG-123", "ticket", number="ENG-123")
    link(_id(5), dana.member_id, "i5", "h", "plan", "issue:MOB", number="MOB-5")  # approved since
    link(_id(6), dana.member_id, "i6", "h", "plan", "issue:ENG", number="Eng 6")
    link(_id(7), kim.member_id, "i7", "h", "plan", "issue:ENG", number="ENG-17")
    assert store.linear_issue_numbers(dana.member_id) == {_id(1): "ENG-11", _id(2): "ENG-12"}
    store.save_link_number(_id(3), "i3", "ENG-13")  # looked up since
    store.save_link_number(_id(1), "i-other", "ENG-99")  # about another issue: not this link
    store.linear_sent(_id(1), "h2", "commit")  # written again, Linear giving no number
    assert store.linear_issue_numbers(dana.member_id) == {
        _id(1): "ENG-11",
        _id(2): "ENG-12",
        _id(3): "ENG-13",
    }
    store.linear_sent(_id(1), "h3", "commit", "issue:ENG", number="OPS-4")  # moved: renumbered
    assert store.linear_issue_numbers(dana.member_id)[_id(1)] == "OPS-4"
    assert store.linear_link_states(dana.member_id)[_id(1)] == "issue"  # links say no more


def test_a_link_is_reported_only_once_written_for_the_items_approval_now(store):
    """While the writer has yet to catch up with an item's newer approval, its old link says
    nothing about it: the laptop then goes by the item's own stamp."""
    dana = _join(store, "dana@example.com")
    now = {1: "ticket:ENG-124", 2: "issue:ENG", 3: "ticket:ENG-125", 4: "issue:ENG"}
    now |= {5: "issue:ENG"}
    store.put_items(dana, [_stamped(n, linear) for n, linear in now.items()], [], TODAY)
    link = store.save_linear_link
    link(_id(1), dana.member_id, "i1", "h", "plan", "issue:ENG")  # Onthat's own; ENG-124 picked
    link(_id(2), dana.member_id, "t2", "h", "plan", "ticket:ENG-123", kind="ticket")  # Not this
    link(_id(3), dana.member_id, "t3", "h", "plan", "ticket:ENG-123", kind="ticket")  # another
    link(_id(4), dana.member_id, "t4", "h", "stopped", "ticket:ENG-123", kind="ticket")
    link(_id(5), dana.member_id, "i5", "h", "plan", "")  # from before links kept their approval
    assert store.linear_link_states(dana.member_id) == {}
    store.approve_link(_id(5), "issue:ENG")  # the writer caught up with it
    store.save_linear_link(
        _id(1), dana.member_id, "i-124", "h", "plan", "ticket:ENG-124", kind="ticket"
    )
    assert store.linear_link_states(dana.member_id) == {
        _id(1): "ticket:ENG-124",
        _id(5): "issue",
    }


def test_a_laptop_removed_since_it_signed_in_writes_nothing_and_its_id_is_never_reused(store):
    device = _join(store, "dana@example.com")
    store.remove_member(device.member_id)
    with pytest.raises(DeviceGone):
        store.put_items(device, [_item(1)], [], TODAY)
    with pytest.raises(DeviceGone):
        store.put_groups(0, [{"name": "Mobile", "projects": ["App"]}], by=device)
    eve = store.add_member("eve@example.com", "Eve", read_only=False, today=TODAY)
    assert eve.id != device.member_id
    assert store.team_items() == [] and store.groups() == (0, [])
