import json
import logging
import time

import pytest
from hubtest import Hub, wire

from onthat.hub import serve as serve_module
from onthat.hub.config import HubConfig, LinearConfig
from onthat.hub.store import OpenTicket

A, B, C, D = "9f2c4a1be03d77aa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc", "dddddddddddddddd"
PROJECT = "Mobile app"
CHANGED = "Cache thumbnails and previews in the asset grid"
ROUTES = [("GET", "/v1/items"), ("PUT", "/v1/items"), ("GET", "/v1/groups")]
ROUTES += [("PUT", "/v1/groups"), ("GET", "/v1/flow"), ("DELETE", "/v1/device")]
PACK = "Kept retries in the worker, in the ledger."


def _item(item_id: str = A, headline: str = "Cache thumbnails in the asset grid") -> dict:
    return {
        "id": item_id,
        "headline": headline,
        "details": "Adds an LRU cache so the grid stops refetching thumbnails on scroll.",
        "project": PROJECT,
        "repo": "acme/mobile",
        "active_on": "2026-10-05",
    }


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _code(hub, email: str) -> str:
    member = hub.store.member_by_email(email) or hub.store.add_member(
        email, email.split("@")[0], read_only=False, today=hub.now.date()
    )
    return hub.store.create_join_code(member.id, hub.now)


def _join(hub, email: str, label: str = "machine 1") -> str:
    r = hub.client.post("/v1/join", json={"code": _code(hub, email), "label": label})
    return r.json()["token"]


def _put(hub, token: str, items: list, unshared: list[str] = ()):
    body = {"schema": "onthat.hub/v1", "items": items, "unshared": list(unshared)}
    return hub.client.put("/v1/items", json=body, headers=_auth(token))


def _seen(hub, token: str, key: str = "items") -> list[dict]:
    r = hub.client.get("/v1/items", headers=_auth(token))
    assert r.status_code == 200
    return r.json()[key]


@pytest.fixture
def hub(tmp_path):
    return Hub(tmp_path)


@pytest.fixture
def team(hub):
    return hub, _join(hub, "dana@example.com"), _join(hub, "ben@example.com")


def test_a_join_code_gives_a_token_once_and_deleting_the_device_revokes_it(team):
    hub, dana, ben = team
    code = _code(hub, "dana@example.com")
    first = hub.client.post("/v1/join", json={"code": code, "label": "machine 2"})
    assert first.status_code == 200 and first.json()["token"].startswith("ont_")
    again = hub.client.post("/v1/join", json={"code": code, "label": "machine 3"})
    assert (again.status_code, again.json()) == (410, {"error": "code_invalid"})
    assert _put(hub, dana, [_item()]).status_code == 200
    assert hub.client.delete("/v1/device", headers=_auth(dana)).status_code == 204
    assert hub.client.get("/v1/items", headers=_auth(dana)).status_code == 401
    assert _seen(hub, ben) == []


@pytest.mark.parametrize("auth", [None, "Bearer ont_unknown", "Basic ont_x", "Bearer"])
def test_every_route_but_join_needs_a_live_device_token(hub, auth):
    headers = {"Authorization": auth} if auth else {}
    for method, path in ROUTES:
        r = hub.client.request(method, path, headers=headers)
        assert (r.status_code, r.json()) == (401, {"error": "unauthorized"}), path


@pytest.mark.parametrize("tail", ["café", "two words", "", "a" * 200])
def test_malformed_tokens_and_join_codes_never_reach_the_store(hub, tail):
    def refuse(*_args):
        raise AssertionError("the store was asked about a malformed value")

    hub.store.device_for_token = hub.store.redeem_join_code = refuse
    r = hub.client.get("/v1/items", headers=[(b"authorization", f"Bearer ont_{tail}".encode())])
    assert r.status_code == 401
    r = hub.client.post("/v1/join", json={"code": f"ontj_{tail}", "label": "machine"})
    assert (r.status_code, r.json()) == (410, {"error": "code_invalid"})


def test_a_pushed_item_reaches_teammates_and_the_members_other_machine(team):
    hub, dana, ben = team
    desktop = _join(hub, "dana@example.com", "machine 2")
    assert _put(hub, dana, [_item()]).json() == {"accepted": 1, "rejected": []}
    [seen] = _seen(hub, ben)
    unset = {"pack": "", "related_to": "", "stage": "plan", "ticket": "", "linear": ""}
    assert seen == _item() | unset | {"who": "dana", "mine": False}
    assert [i["mine"] for i in _seen(hub, desktop)] == [True]
    assert _seen(hub, dana) == []


def test_a_teammates_item_comes_without_its_linear_stamp_and_the_members_own_with_it(team):
    """No laptop reads a teammate's Linear stamp, and an older one drops a pulled item whose
    stamp it does not know (ticket:): a teammate's item comes with none, the member's own,
    from their other laptop, with theirs."""
    hub, dana, ben = team
    desktop = _join(hub, "dana@example.com", "machine 2")
    assert _put(hub, dana, [_item() | {"linear": "ticket:ENG-123"}]).status_code == 200
    assert [(i["mine"], i["linear"]) for i in _seen(hub, ben)] == [(False, "")]
    assert [(i["mine"], i["linear"]) for i in _seen(hub, desktop)] == [(True, "ticket:ENG-123")]


def test_items_failing_the_checks_are_rejected_with_reasons_and_never_stored(team):
    hub, dana, ben = team
    link = _item("aaaaaaaaaaaaaaaa", "See https://example.com/plan for the cache")
    surrogate = _item("cccccccccccccccc", "Cache thumbnails \ud800 in the grid")
    pack = _item("dddddddddddddddd") | {"pack": "Touched src/billing."}
    items = [_item(), link, _item("not-an-id"), "just a string", _item(headline=CHANGED), surrogate]
    items.append(pack)
    body = json.dumps({"schema": "onthat.hub/v1", "items": items, "unshared": []})
    r = hub.client.put("/v1/items", content=body.encode("ascii"), headers=_auth(dana))
    assert r.status_code == 200 and r.json()["accepted"] == 1
    assert [(x["id"], x["reason"].split(",")[0]) for x in r.json()["rejected"]] == [
        ("aaaaaaaaaaaaaaaa", "link:headline"),
        ("", "shape:id"),
        ("", "shape:item"),
        (A, "duplicate"),
        ("cccccccccccccccc", "control:headline"),
        ("dddddddddddddddd", "path:pack"),
    ]
    assert [(i["id"], i["headline"]) for i in _seen(hub, ben)] == [(A, _item()["headline"])]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"schema": "onthat.hub/v0", "items": []}, 400),
        ({"schema": "onthat.hub/v1", "items": [], "unshared": [7]}, 400),
        (b"{", 400),
        (b"[" * 100_000, 400),
        ({"schema": "onthat.hub/v1", "items": [_item(f"{n:016x}") for n in range(201)]}, 413),
        (b" " * (1024 * 1024 + 1), 413),
    ],
)
def test_a_bad_or_oversized_push_is_refused(team, body, status):
    hub, dana, ben = team
    sent = {"content": body} if isinstance(body, bytes) else {"json": body}
    assert hub.client.put("/v1/items", headers=_auth(dana), **sent).status_code == status
    assert _seen(hub, ben) == []


def test_one_push_per_30_s_but_a_removal_is_never_held_back_and_leaves_no_history(team):
    hub, dana, ben = team
    other = _item(B, "Add an eviction cap to the thumbnail cache")
    assert _put(hub, dana, [_item(), other]).status_code == 200
    hub.tick(5)
    assert _put(hub, dana, [_item(headline=CHANGED)]).status_code == 429  # not only a removal
    moved = _item() | {"active_on": "2026-10-06"}
    assert _put(hub, dana, [moved], unshared=[B]).status_code == 200
    assert [(i["id"], i["active_on"]) for i in _seen(hub, ben)] == [(A, "2026-10-06")]
    flow = hub.client.get("/v1/flow", params={"project": PROJECT}, headers=_auth(ben))
    assert {e["item_id"] for e in flow.json()["entries"]} == {A}
    hub.tick(5)
    for again in ([moved], [moved, other]):  # the same set again, or one more item
        r = _put(hub, dana, again)
        assert (r.status_code, r.headers["Retry-After"]) == (429, "20")
    hub.tick(20)
    assert _put(hub, dana, [moved, other]).status_code == 200


def test_a_link_is_returned_only_while_it_names_another_members_current_item(team):
    hub, dana, ben = team
    _put(hub, ben, [_item(B, "Retry failed webhooks")])
    links = {A: B, C: A, D: "eeeeeeeeeeeeeeee"}  # Ben's item, Dana's own, an unknown id
    _put(hub, dana, [_item(i) | {"pack": PACK, "related_to": to} for i, to in links.items()])
    seen = _seen(hub, ben)
    assert {i["id"]: i["related_to"] for i in seen} == {A: B, C: "", D: ""}
    assert {i["id"]: i["pack"] for i in seen} == {A: PACK, C: PACK, D: PACK}
    _put(hub, ben, [])  # Ben's item leaves the board
    assert {i["related_to"] for i in _seen(hub, ben)} == {""}


def test_every_members_kept_packs_come_back_newest_first_the_callers_own_marked(team):
    hub, dana, ben = team
    other = _item(B, "Add an eviction cap to the thumbnail cache") | {"pack": PACK}
    _put(hub, dana, [_item() | {"pack": PACK}, other])
    _put(hub, dana, [other])  # A leaves the board today
    hub.tick(24 * 3600)
    _put(hub, dana, [])  # B leaves the next day
    packs = _seen(hub, ben, "packs")
    assert [(p["item_id"], p["left_on"]) for p in packs] == [(B, "2026-10-06"), (A, "2026-10-05")]
    keys = ("headline", "details", "project", "repo", "pack", "active_on")
    wire = {k: other[k] for k in keys} | {"item_id": B, "who": "dana", "mine": False}
    assert packs[0] == wire | {"left_on": "2026-10-06"}
    assert [p["mine"] for p in _seen(hub, dana, "packs")] == [True, True]


def test_unsharing_an_item_that_already_left_the_board_is_never_held_back(team):
    hub, dana, ben = team
    assert _put(hub, dana, [_item() | {"pack": PACK}]).status_code == 200
    assert _put(hub, dana, []).status_code == 200  # left the board; its pack is kept
    assert [p["item_id"] for p in _seen(hub, ben, "packs")] == [A]
    assert _put(hub, dana, [], unshared=[A]).status_code == 200
    assert _seen(hub, ben, "packs") == []
    assert _put(hub, dana, [], unshared=[B]).status_code == 429  # nothing of hers: limited


def test_a_full_push_of_packs_in_another_script_fits_the_body_limit(team):
    hub, dana, _ = team
    pack = ("שמירה במטמון " * 80)[:1000]
    items = [_item(f"{n:016x}") | {"pack": pack} for n in range(200)]  # 2 bytes a letter
    body = json.dumps(
        {"schema": "onthat.hub/v1", "items": items, "unshared": []}, ensure_ascii=False
    )
    r = hub.client.put("/v1/items", content=body.encode(), headers=_auth(dana))
    assert r.status_code == 200 and r.json()["accepted"] == 200


def test_a_repo_never_sent_to_onthat_is_refused_on_push_and_purged_at_startup(
    team, tmp_path, monkeypatch, caplog
):
    hub, dana, ben = team
    secret = _item(C, "Rotate the signing keys") | {"repo": "Acme/secret-keys", "pack": PACK}
    retired = _item(D, "Retire the old signing keys") | {"repo": "acme/secret-x", "pack": PACK}
    bare = _item(B, "Price the merger") | {"repo": "Acme/secret-deal"}
    _put(hub, dana, [_item(), secret, retired, bare])
    hub.tick()
    _put(hub, dana, [_item(), secret])  # D left the board: its pack is kept; B left only history
    member_id = hub.store.member_by_email("dana@example.com").id
    hub.store.save_linear_link(C, member_id, "issue-1", "sent", "plan", "ENG")  # its open issue
    cfg = HubConfig(db_path=tmp_path / "hub.db", never_share=("acme/SECRET-*",))
    monkeypatch.setattr(serve_module, "_server", lambda app, listener: app)

    async def not_served(*args):
        pass

    monkeypatch.setattr(serve_module, "_run", not_served)
    with caplog.at_level(logging.INFO, logger="onthat.hub"):
        assert serve_module.serve(cfg) == 0
    assert caplog.messages == ["never_share: deleted 3 stored item(s)"]
    assert [i["id"] for i in _seen(hub, ben)] == [A] and _seen(hub, ben, "packs") == []
    flow = hub.client.get("/v1/flow", headers=_auth(ben)).json()["entries"]
    assert {e["item_id"] for e in flow} == {A}
    assert [link.unshared for link in hub.store.linear_links()] == [True]  # the writer cancels it

    strict = Hub(tmp_path, never_share=cfg.never_share)  # the same hub, restarted with the list
    r = _put(strict, dana, [_item(), secret])
    assert r.json() == {"accepted": 1, "rejected": [{"id": C, "reason": "never_share"}]}
    assert [i["id"] for i in _seen(strict, ben)] == [A] and _seen(strict, ben, "packs") == []
    assert _seen(strict, ben, "never_share") == ["acme/SECRET-*"]


def test_each_laptop_is_told_its_own_members_linear_team(tmp_path):
    hub = Hub(tmp_path, record="hub+linear", linear=LinearConfig("key", "ENG"))
    dana, ben = _join(hub, "dana@example.com"), _join(hub, "ben@example.com")
    dana_id = hub.store.member_by_email("dana@example.com").id
    hub.store.save_linear_teams(hub.store.member(dana_id), ["MOB"], hub.now.isoformat())

    def record(token: str) -> dict:
        return hub.client.get("/v1/items", headers=_auth(token)).json()["record"]

    assert record(dana) == {"mode": "hub+linear", "team": "MOB", "ticket_prefixes": []}
    assert record(ben)["team"] == "ENG"  # not looked up yet: the hub's team
    hub.store.choose_linear_team(dana_id, "ENG")
    assert record(dana)["team"] == "ENG"


TICKET = OpenTicket("ENG-123", "Grid is slow", "Todo", "ENG", "lin-1", {"plan": "", "pr": "Done"})


def _ticket_hub(tmp_path, tickets: bool):
    cfg = LinearConfig("", "ENG", "id", "secret", tickets)
    return Hub(tmp_path, record="hub+linear", linear=cfg)


def test_a_laptop_gets_only_its_own_members_tickets_and_links(tmp_path):
    hub = _ticket_hub(tmp_path, True)
    dana, ben = _join(hub, "dana@example.com"), _join(hub, "ben@example.com")
    dana_m, ben_m = (hub.store.member_by_email(f"{n}@example.com") for n in ("dana", "ben"))
    hub.store.save_linear_tickets(dana_m, "u-dana", [TICKET], hub.now.isoformat())
    other = OpenTicket("ENG-9", "Ben only", "Todo", "ENG", "lin-9", {})
    hub.store.save_linear_tickets(ben_m, "u-ben", [other], hub.now.isoformat())
    hub.store.save_linear_workspace("acme")
    assert _put(hub, dana, [_item(A) | {"linear": "ticket:ENG-123"}]).status_code == 200
    webhooks = _item(B, "Retry failed webhooks") | {"linear": "ticket:ENG-9"}
    assert _put(hub, ben, [webhooks]).status_code == 200
    hub.store.save_linear_link(A, dana_m.id, "lin-1", "sent", "plan", "ticket:ENG-123", "ticket")
    hub.store.save_linear_link(B, ben_m.id, "lin-9", "sent", "plan", "ticket:ENG-9", "ticket")

    record = hub.client.get("/v1/items", headers=_auth(dana)).json()["record"]
    assert record["tickets"] == [TICKET.to_wire()] and record["workspace"] == "acme"
    assert record["links"] == {A: "ticket:ENG-123"}  # Ben's items and tickets never appear
    assert "user_id" not in json.dumps(record) and "lin-1" not in json.dumps(record)


def test_a_laptop_is_told_its_own_issues_numbers_beside_links_as_they_were(tmp_path):
    """An older laptop drops a link state it does not know, so links stay "issue" and the
    numbers go in a key of their own, which it ignores. Only the member's own are told."""
    hub = _ticket_hub(tmp_path, True)
    dana, ben = _join(hub, "dana@example.com"), _join(hub, "ben@example.com")
    dana_m, ben_m = (hub.store.member_by_email(f"{n}@example.com") for n in ("dana", "ben"))
    on_issue = [_item(A) | {"linear": "issue:ENG"}, _item(C, "Retry") | {"linear": "issue:ENG"}]
    assert _put(hub, dana, on_issue).status_code == 200
    assert _put(hub, ben, [_item(B, "Ben only") | {"linear": "issue:ENG"}]).status_code == 200
    hub.store.save_linear_link(A, dana_m.id, "lin-1", "sent", "plan", "issue:ENG", number="ENG-12")
    hub.store.save_linear_link(C, dana_m.id, "lin-3", "sent", "plan", "issue:ENG")  # not yet known
    hub.store.save_linear_link(B, ben_m.id, "lin-9", "sent", "plan", "issue:ENG", number="ENG-9")

    record = hub.client.get("/v1/items", headers=_auth(dana)).json()["record"]
    assert record["links"] == {A: "issue", C: "issue"}
    assert record["issues"] == {A: "ENG-12"}
    assert "lin-1" not in json.dumps(record)


def test_with_tickets_off_the_record_is_as_before(tmp_path):
    hub = _ticket_hub(tmp_path, False)
    dana = _join(hub, "dana@example.com")
    dana_m = hub.store.member_by_email("dana@example.com")
    hub.store.save_linear_tickets(dana_m, "u-dana", [TICKET], hub.now.isoformat())
    record = hub.client.get("/v1/items", headers=_auth(dana)).json()["record"]
    assert record == {"mode": "hub+linear", "team": "ENG", "ticket_prefixes": []}


def test_a_push_or_group_save_that_lands_after_a_removal_is_refused(team, monkeypatch):
    hub, dana, ben = team
    member = hub.store.member_by_email("dana@example.com")
    for name in ("put_items", "put_groups"):  # removed while the request's body was arriving
        real = getattr(hub.store, name)

        def late(*args, real=real, **kwargs):
            hub.store.remove_member(member.id)
            return real(*args, **kwargs)

        monkeypatch.setattr(hub.store, name, late)
    groups = {"version": 0, "groups": [{"name": "Mobile", "projects": ["App"]}]}
    assert hub.client.put("/v1/groups", json=groups, headers=_auth(dana)).status_code == 401
    assert hub.store.groups() == (0, []) and _seen(hub, ben) == []


def test_oversized_pushes_and_groups_are_refused_without_holding_up_the_hub(team):
    hub, dana, _ = team
    huge = wire(A) | {"headline": "a." * 200_000}
    many = [{"name": f"Group {n}", "projects": []} for n in range(201)]
    wide = [{"name": "Mobile", "projects": [f"Project {n}" for n in range(1001)]}]
    long = [{"name": "a." * 200_000, "projects": []}]
    started = time.process_time()
    assert _put(hub, dana, [huge]).json()["rejected"][0]["reason"].endswith("too_long:headline")
    refused = [(many, "too_many:group"), (wide, "too_many:project"), (long, "too_long:group")]
    for groups, reason in refused:
        sent = {"version": 0, "groups": groups}
        r = hub.client.put("/v1/groups", json=sent, headers=_auth(dana))
        assert r.status_code == 400 and reason in r.json()["reasons"]
    assert time.process_time() - started < 2 and hub.store.groups() == (0, [])
