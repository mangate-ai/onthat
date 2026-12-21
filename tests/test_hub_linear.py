"""The hub's Linear writer against a fake Linear: no test reaches the real API."""

import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs

import pytest

from onthat.hub import linear
from onthat.hub.config import HubConfig, LinearConfig
from onthat.hub.linear import LinearClient, LinearError, team_for, writer_for
from onthat.hub.store import LinearTickets, Store
from onthat.shared import Item, destination_key, linear_destination

NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
TODAY = date(2026, 10, 5)
KEY = "lin_api_secret-value"
CFG = LinearConfig(api_key=KEY, team="ENG")
# a team's workflow, not in position order; Onthat picks by type, name and position
STATES = [
    {"id": "s-review", "name": "In Review", "type": "started", "position": 3},
    {"id": "s-blocked", "name": "Blocked", "type": "started", "position": 1},
    {"id": "s-progress", "name": "in progress", "type": "started", "position": 2},
    {"id": "s-todo", "name": "Todo", "type": "unstarted", "position": 1},
    {"id": "s-backlog", "name": "Backlog", "type": "backlog", "position": 0},
    {"id": "s-triage", "name": "Triage", "type": "triage", "position": 0},
    {"id": "s-dup", "name": "Duplicate", "type": "canceled", "position": 6},
    {"id": "s-canceled", "name": "Canceled", "type": "canceled", "position": 5},
    {"id": "s-done", "name": "Done", "type": "completed", "position": 4},
]
TEAMS = {"ENG": "team-1", "MOB": "team-mob", "WEB": "team-web", "OPS": "team-ops"}  # key sees
USERS = {"dana@example.com": ["MOB"], "ben@example.com": ["MOB", "WEB"], "eve@example.com": ["SEC"]}
USERS |= {"cy@example.com": ["x1"]}  # a key no laptop takes


def _states_of(team_id: str) -> list[dict]:
    """ENG's STATES, or another team's with its own state ids ("mob-s-todo" for team-mob)."""
    prefix = team_id.removeprefix("team-")
    return STATES if team_id == "team-1" else [s | {"id": f"{prefix}-{s['id']}"} for s in STATES]


class FakeLinear:
    """Linear's GraphQL API as the writer uses it; records (operation, variables). `users`
    maps an email to the keys of the Linear teams that user is in."""

    def __init__(self, label: bool = True, fail: int = 0, users: dict | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.history: list[tuple[str, dict]] = []  # every call, kept when a test clears calls
        self.label, self.fail, self.headers = label, fail, []
        self.users = dict(users or {})
        self.teams = dict(TEAMS)  # key: id, as the key sees them now
        self.issue_team: dict[str, str] = {}  # issue id: the id of the team it is in
        self.numbers: dict[str, str] = {}  # issue id: its number now; absent is not found
        self.on_lookup = None  # called with the email a UserTeams query asks about
        self.tickets: dict[str, dict] = {}  # number: the Ticket node; absent is not found
        self.refuse: set[str] = set()  # operations Linear answers with a GraphQL error
        self.rate_limited: set[str] = set()  # operations Linear answers 400 RATELIMITED
        self.assigned: list[dict] = []  # the OpenTickets nodes for the user, then the team's
        self.unassigned: list[dict] = []
        self.url_key = "acme"  # the workspace's, as Organization answers it

    def ops(self, *names: str) -> list[tuple[str, dict]]:
        return [(op, v) for op, v in self.calls if op in names]

    def __call__(self, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        request = json.loads(body)
        op = re.search(r"(?:query|mutation) (\w+)", request["query"]).group(1)
        variables = request.get("variables", {})
        self.calls.append((op, variables))
        self.history.append((op, variables))
        self.headers.append(headers)
        if op in self.refuse:
            return 200, json.dumps({"errors": [{"extensions": {"code": "FORBIDDEN"}}]}).encode()
        if op in self.rate_limited:
            limited = {"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}
            return 400, json.dumps({"errors": [limited]}).encode()
        if self.fail:
            self.fail -= 1
            return 500, b"{}"
        ok = {"success": True}
        labels = [{"id": "label-other", "team": {"id": "t-9"}}]  # another team's
        labels += [{"id": "label-1", "team": None}] if self.label else []
        email = variables.get("email")
        if op == "UserTeams" and self.on_lookup is not None:
            self.on_lookup(email)
        keys = self.users.get(email)
        in_teams = [{"teams": {"nodes": [{"key": k} for k in keys]}}] if keys is not None else []
        team_id = variables.get("teamId")
        made = "label-new" if team_id == "team-1" else f"label-{team_id}"
        n = len(self.calls)
        key, given = variables.get("key"), variables.get("input") or {}
        if op == "IssueCreate":
            self.issue_team[f"issue-{n}"] = given["teamId"]
        if op == "IssueUpdate" and "teamId" in given:
            self.issue_team[variables["id"]] = given["teamId"]
        team = self.teams.get(key)
        in_team = self.issue_team.get(variables.get("id"), "team-1")
        key_of = {team_id: k for k, team_id in self.teams.items()}
        if op == "IssueCreate":  # numbered in its team; a move to another team renumbers it
            self.numbers[f"issue-{n}"] = f"{key_of[given['teamId']]}-{n}"
        if op == "IssueUpdate" and "teamId" in given:
            self.numbers[variables["id"]] = f"{key_of[given['teamId']]}-{n}"
        number = self.numbers.get(variables.get("id"))
        user = {"id": "user-1", "assignedIssues": {"nodes": self.assigned}}
        open_tickets = {"users": {"nodes": [user] if email in self.users else []}}
        if "unassigned:" in request["query"]:  # a member with no teams is not asked it
            open_tickets["unassigned"] = {"nodes": self.unassigned}
        data = {
            "IssueTeamKey": lambda: {"issue": {"team": {"key": key_of[in_team]}}},
            "Team": lambda: {
                "teams": {"nodes": [{"id": team, "states": {"nodes": _states_of(team)}}]}
                if team
                else {"nodes": []}
            },
            "IssueTeam": lambda: {"issue": {"team": {"states": {"nodes": _states_of(in_team)}}}},
            "Labels": lambda: {"issueLabels": {"nodes": labels}},
            "LabelCreate": lambda: {"issueLabelCreate": ok | {"issueLabel": {"id": made}}},
            "UserTeams": lambda: {"users": {"nodes": in_teams}},
            "IssueCreate": lambda: {
                "issueCreate": ok
                | {"issue": {"id": f"issue-{n}", "identifier": self.numbers[f"issue-{n}"]}}
            },
            "IssueUpdate": lambda: {
                "issueUpdate": ok | {"issue": {"identifier": number} if number else None}
            },
            "IssueNumber": lambda: {"issue": {"identifier": number} if number else None},
            "CommentDelete": lambda: {"commentDelete": ok},
            "Organization": lambda: {"organization": {"urlKey": self.url_key}},
            "OpenTickets": lambda: open_tickets,
            "Ticket": lambda: {"issue": self.tickets.get(variables.get("id"))},
            "CommentCreate": lambda: {"commentCreate": ok},
            "RelationCreate": lambda: {"issueRelationCreate": ok},
        }[op]()
        if op in ("Ticket", "IssueNumber") and data["issue"] is None:
            return 200, json.dumps({"data": None, "errors": [{"message": "not found"}]}).encode()
        return 200, json.dumps({"data": data}).encode()


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "hub.db")


def _device(store, email):
    member = store.add_member(email, email.split("@")[0].title(), read_only=False, today=TODAY)
    token = store.redeem_join_code(store.create_join_code(member.id, NOW), "laptop", NOW)[0]
    return store.device_for_token(token, TODAY)


def _item(n, stage="plan", headline="Cache thumbnails in the grid", linear=None):
    """An item approved on a laptop that named its Linear destination, unless `linear` says
    what the approval named instead."""
    text = (headline, "Adds a cache.", "Grid", "acme/mobile", TODAY.isoformat())
    if linear is None:
        linear = destination_key(linear_destination("ENG"))
    return Item(f"{n:016x}", *text, stage=stage, linear=linear)


def _writer(store, fake, clock=lambda: NOW):
    return linear.LinearWriter(store, CFG, LinearClient(KEY, transport=fake), clock=clock)


def _moves(fake):
    return [(v["id"], v["input"]["stateId"]) for _, v in fake.ops("IssueUpdate")]


def _old_comment(store, device, n):
    """Item n's comment on a ticket, from before Onthat kept its own issues."""
    store._db.execute(
        "INSERT INTO linear_links (item_id, member_id, kind, linear_id, sent)"
        " VALUES (?, ?, 'comment', ?, 'x')",
        (_item(n).id, device.member_id, f"c-{n}"),
    )


def test_every_item_becomes_a_onthat_issue_whose_state_follows_its_stage(store):
    dana, ben = _device(store, "dana@example.com"), _device(store, "ben@example.com")
    store.put_items(dana, [_item(1), _item(2, "commit")], [], TODAY)
    store.put_items(ben, [_item(3, "pr")], [], TODAY)
    fake = FakeLinear(label=False)
    writer = _writer(store, fake)
    writer.run()
    created = [v["input"] for _, v in fake.ops("IssueCreate")]
    assert [new["stateId"] for new in created] == ["s-todo", "s-progress", "s-review"]
    assert not any("assigneeId" in new for new in created)  # no "assigned to you" push
    assert {tuple(new["labelIds"]) for new in created} == {("label-new",)}
    assert created[0]["title"] == "Cache thumbnails in the grid"
    assert "Shared in Onthat by Dana · project Grid · stage plan" in created[0]["description"]
    assert fake.ops("LabelCreate") == [("LabelCreate", {"teamId": "team-1"})]
    sent_headers = {"Authorization": KEY, "Content-Type": "application/json"}
    assert all(h == sent_headers for h in fake.headers)
    # an approved update rewrites the issue and moves it; an unchanged item calls nothing
    fake.calls.clear()
    edited = [_item(1, "commit", headline="Cache and resize"), _item(2, "commit")]
    store.put_items(dana, edited, [], TODAY)
    writer.run()
    writer.run()
    assert [op for op, _ in fake.calls] == ["IssueTeam", "IssueUpdate"]  # its team's states
    ((_, update),) = fake.ops("IssueUpdate")
    change = update["input"]
    assert (change["stateId"], change["title"]) == ("s-progress", "Cache and resize")
    assert "stage commit" in change["description"]


def test_only_an_item_whose_approval_named_that_destination_reaches_linear(store):
    dana = _device(store, "dana@example.com")
    unnamed = [_item(1, "commit", linear=""), _item(2, linear="")]  # approved in hub mode
    older = [_item(3, "pr", linear="comment:ENG-9"), _item(4, linear="issue:OPS")]
    store.put_items(dana, [*unnamed, *older], [], TODAY)
    fake = FakeLinear()
    _writer(store, fake).run()
    assert [op for op, _ in fake.calls] == ["UserTeams"]  # OPS is not one of Dana's teams
    assert store.linear_links() == []


def test_unshare_cancels_the_issue_or_deletes_an_earlier_comment_and_failures_are_retried(
    store, caplog
):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "pr"), _item(2, linear="comment:ENG-12")], [], TODAY)
    _old_comment(store, dana, 2)
    fake = FakeLinear(fail=2)
    writer = _writer(store, fake)
    with caplog.at_level(logging.ERROR, logger="onthat.hub"):
        writer.run()  # Linear answers 500 twice: the lookup and that item wait for the next tick
    assert len(store.linear_links()) == 1 and "LinearError" in caplog.text
    writer.run()
    issue = next(link for link in store.linear_links() if link.kind == "issue")
    store.put_items(dana, [], [_item(1).id, _item(2).id], TODAY)
    fake.calls.clear()
    writer.run()
    assert fake.ops("CommentDelete") == [("CommentDelete", {"id": "c-2"})]
    assert _moves(fake) == [(issue.linear_id, "s-canceled")]
    assert store.linear_links() == [] and KEY not in caplog.text


def test_leaving_the_board_closes_an_issue_once_and_coming_back_reopens_it(store):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "pr"), _item(2, "commit")], [], TODAY)
    fake = FakeLinear()
    writer = _writer(store, fake)
    writer.run()
    ids = {link.item_id: link.linear_id for link in store.linear_links()}
    store.put_items(dana, [], [], TODAY)  # dropped, not unshared
    fake.calls.clear()
    writer.run()
    writer.run()
    assert _moves(fake) == [(ids[_item(1).id], "s-done"), (ids[_item(2).id], "s-canceled")]
    fake.calls.clear()
    store.put_items(dana, [_item(2, "commit")], [], TODAY)
    writer.run()
    assert _moves(fake) == [(ids[_item(2).id], "s-progress")]
    fake.calls.clear()  # unsharing an issue Onthat already closed leaves it closed: Done stays Done
    store.put_items(dana, [_item(2, "commit")], [_item(1).id], TODAY)
    writer.run()
    assert fake.calls == [] and [link.item_id for link in store.linear_links()] == [_item(2).id]


def test_an_item_approved_again_trades_its_earlier_comment_for_its_own_issue(store):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "commit")], [], TODAY)  # its approval named the team now
    _old_comment(store, dana, 1)
    fake = FakeLinear()
    _writer(store, fake).run()
    assert fake.ops("CommentDelete") == [("CommentDelete", {"id": "c-1"})]
    assert [(link.kind, link.stage) for link in store.linear_links()] == [("issue", "commit")]


def test_an_earlier_comment_linear_refuses_to_delete_stays_and_its_link_goes(store, caplog):
    # the app may not delete what an earlier key wrote; asking again would be refused forever
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "commit"), _item(2, linear="comment:ENG-12")], [], TODAY)
    _old_comment(store, dana, 1)
    _old_comment(store, dana, 2)
    fake = FakeLinear()
    forbidden = json.dumps({"errors": [{"extensions": {"code": "FORBIDDEN"}}]}).encode()

    def refuse_deletes(body, headers):
        return (200, forbidden) if b"CommentDelete" in body else fake(body, headers)

    writer = _writer(store, refuse_deletes)
    with caplog.at_level(logging.WARNING, logger="onthat.hub"):
        writer.run()  # item 1 gets its own issue anyway
        store.put_items(dana, [_item(1, "commit")], [_item(2).id], TODAY)  # item 2 unshared
        writer.run()
    assert [(link.kind, link.item_id) for link in store.linear_links()] == [("issue", _item(1).id)]
    assert "linear comment left in place (CommentDelete: graphql error FORBIDDEN)" in caplog.text
    assert "linear write failed" not in caplog.text


def test_each_members_issues_go_to_their_linear_team_else_the_hubs(store):
    dana, ben, eve, cy = (_device(store, f"{n}@example.com") for n in ("dana", "ben", "eve", "cy"))
    store.add_member("pat@example.com", "Pat", read_only=True, today=TODAY)  # shares nothing
    fake = FakeLinear(users=USERS)
    writer = _writer(store, fake)
    writer.run()  # looks every sharing member up; no label is read or made yet
    looked_up = [v["email"] for _, v in fake.ops("UserTeams")]
    assert sorted(looked_up) == [f"{n}@example.com" for n in ("ben", "cy", "dana", "eve")]
    assert fake.ops("Labels", "LabelCreate") == []
    teams = [team_for(store.linear_teams(d.member_id), "ENG") for d in (dana, ben, eve, cy)]
    assert teams == ["MOB", "ENG", "ENG", "ENG"]  # one; several; one the key can't see; a bad key
    assert store.linear_teams(eve.member_id).teams == store.linear_teams(cy.member_id).teams == ()
    assert [v["key"] for _, v in fake.ops("Team")] == ["MOB", "WEB", "SEC"]  # x1 never asked
    store.choose_linear_team(ben.member_id, "WEB")
    assert team_for(store.linear_teams(ben.member_id), "ENG") == "WEB"
    store.put_items(dana, [_item(1, linear="issue:MOB")], [], TODAY)
    store.put_items(ben, [_item(2, "commit", linear="issue:WEB")], [], TODAY)
    store.put_items(cy, [_item(3, linear="issue:MOB")], [], TODAY)  # not one of Cy's teams
    writer.run()
    created = [v["input"] for _, v in fake.ops("IssueCreate")]
    assert [(new["teamId"], new["stateId"], new["labelIds"]) for new in created] == [
        ("team-mob", "mob-s-todo", ["label-1"]),
        ("team-web", "web-s-progress", ["label-1"]),
    ]
    assert {link.item_id: link.approved for link in store.linear_links()} == {
        _item(1).id: "issue:MOB",
        _item(2).id: "issue:WEB",
    }
    # a pick that is no longer one of theirs falls back: their only team, else the hub's
    store.save_linear_teams(store.member(ben.member_id), ["MOB"], NOW.isoformat())
    assert team_for(store.linear_teams(ben.member_id), "ENG") == "MOB"


def test_an_issue_approved_again_for_another_of_their_teams_moves_and_closes_there(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    writer = _writer(store, fake)
    store.put_items(dana, [_item(1)], [], TODAY)  # approved for ENG, the hub's team
    writer.run()
    (link,) = store.linear_links()
    assert (link.approved, fake.ops("IssueCreate")[0][1]["input"]["teamId"]) == (
        "issue:ENG",
        "team-1",
    )
    fake.calls.clear()
    store.put_items(dana, [_item(1, linear="issue:MOB")], [], TODAY)  # approved again, for MOB
    writer.run()
    ((_, update),) = fake.ops("IssueUpdate")
    moved = {k: update["input"][k] for k in ("teamId", "stateId", "addedLabelIds")}
    assert (update["id"], moved) == (
        link.linear_id,
        {"teamId": "team-mob", "stateId": "mob-s-todo", "addedLabelIds": ["label-1"]},
    )
    assert "labelIds" not in update["input"]  # labels people added stay
    assert [link.approved for link in store.linear_links()] == ["issue:MOB"]
    fake.calls.clear()
    writer.run()
    assert fake.calls == []  # moved once
    store.put_items(dana, [], [], TODAY)  # it leaves the board: closed with MOB's own state
    writer.run()
    assert _moves(fake) == [(link.linear_id, "mob-s-canceled")]


def _old_issue(store, device, item, linear_id, sent="old text", stage="plan"):
    """Item's issue from before links recorded the approval they were written for."""
    store._db.execute(
        "INSERT INTO linear_links (item_id, member_id, kind, linear_id, sent, stage)"
        " VALUES (?, ?, 'issue', ?, ?, ?)",
        (item.id, device.member_id, linear_id, sent, stage),
    )


def test_after_the_hubs_team_changes_an_issue_stays_and_is_updated_where_it_is(store):
    """hub.toml's team went from ENG to OPS. An issue from before, as it was last written,
    counts as written for its item's approval: then moved by hand, it is rewritten where it is
    with that team's states, until it is approved for another team; an approval for ENG with
    no issue yet stays on the hub."""
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1), _item(2)], [], TODAY)  # both approved for ENG
    as_written = linear._hash(linear.linear_text(store.linear_rows()[0]))
    _old_issue(store, dana, _item(1), "issue-9", sent=as_written)
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    fake.issue_team["issue-9"] = "team-mob"  # someone moved it to MOB in Linear
    ops = LinearConfig(api_key=KEY, team="OPS")
    writer = linear.LinearWriter(store, ops, LinearClient(KEY, transport=fake), clock=lambda: NOW)
    writer.run()
    assert fake.ops("IssueTeam", "IssueTeamKey", "IssueUpdate", "IssueCreate") == []
    assert [link.approved for link in store.linear_links()] == ["issue:ENG"]
    store.put_items(dana, [_item(1, "commit"), _item(2)], [], TODAY)  # same approval, moved on
    writer.run()
    ((_, update),) = fake.ops("IssueUpdate")  # rewritten where it is, not moved back
    assert (update["id"], update["input"]["stateId"]) == ("issue-9", "mob-s-progress")
    assert "teamId" not in update["input"]
    fake.calls.clear()
    store.put_items(dana, [_item(1, "commit", linear="issue:OPS"), _item(2)], [], TODAY)
    writer.run()  # approved again for the hub's new team: it moves there
    ((_, update),) = fake.ops("IssueUpdate")
    assert (update["input"]["teamId"], update["input"]["stateId"]) == ("team-ops", "ops-s-progress")
    assert [link.approved for link in store.linear_links()] == ["issue:OPS"]


def test_an_old_issue_approved_again_before_the_hub_learned_its_approval_moves(store):
    """The window before the deploy: the item was approved again for the hub's new team while
    the old code could not move its issue. Changed since it was last written, the issue counts
    as written for the team it is in, so the new approval moves it."""
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "commit", linear="issue:OPS")], [], TODAY)
    _old_issue(store, dana, _item(1), "issue-9")  # written for ENG, in team-1
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    ops = LinearConfig(api_key=KEY, team="OPS")
    linear.LinearWriter(store, ops, LinearClient(KEY, transport=fake), clock=lambda: NOW).run()
    assert [v["id"] for _, v in fake.ops("IssueTeamKey")] == ["issue-9"]  # asked once
    ((_, update),) = fake.ops("IssueUpdate")
    assert (update["input"]["teamId"], update["input"]["stateId"]) == ("team-ops", "ops-s-progress")


def test_an_unchanged_issue_from_before_costs_no_call_even_one_linear_lost(store):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1)], [], TODAY)
    unchanged = linear._hash(linear.linear_text(store.linear_rows()[0]))
    _old_issue(store, dana, _item(1), "issue-gone", sent=unchanged)  # purged from Linear
    _old_issue(store, dana, _item(7), "issue-old", stage="closed")  # left the board long ago
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    writer = _writer(store, fake)
    writer.run()
    writer.run()
    assert fake.ops("IssueTeam", "IssueUpdate", "IssueCreate") == []  # only the team lookup


def test_a_members_teams_are_looked_up_once_a_day_and_a_failed_lookup_keeps_the_last(store):
    dana = _device(store, "dana@example.com")
    now = [NOW]
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    writer = _writer(store, fake, clock=lambda: now[0])
    writer.run()
    writer.run()
    assert len(fake.ops("UserTeams")) == 1
    fake.users["dana@example.com"] = ["WEB"]
    now[0] = NOW + timedelta(hours=23)
    writer.run()
    assert store.linear_teams(dana.member_id).teams == ("MOB",)
    now[0] = NOW + timedelta(days=1)
    writer.run()
    assert store.linear_teams(dana.member_id).teams == ("WEB",)
    fake.fail, now[0] = 1, NOW + timedelta(days=2)
    writer.run()  # Linear fails: the last lookup stays, and it is tried again next pass
    assert store.linear_teams(dana.member_id).teams == ("WEB",)
    writer.run()
    assert store.linear_teams(dana.member_id).checked == now[0].isoformat()


def test_an_issue_closes_and_cancels_in_the_team_it_is_in_even_after_its_key_changes(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    writer = _writer(store, fake)
    writer.run()
    store.put_items(dana, [_item(1, linear="issue:MOB"), _item(2, linear="issue:MOB")], [], TODAY)
    writer.run()
    ids = {link.item_id: link.linear_id for link in store.linear_links()}
    fake.teams = {"ENG": "team-1", "MOBI": "team-mob"}  # MOB's key became MOBI in Linear
    writer = _writer(store, fake)  # a restart: nothing cached
    fake.calls.clear()
    store.put_items(dana, [_item(2, linear="issue:MOB")], [_item(1).id], TODAY)  # 1 unshared
    writer.run()
    assert _moves(fake) == [(ids[_item(1).id], "mob-s-canceled")]
    store.put_items(dana, [], [], TODAY)  # 2 leaves the board
    writer.run()
    assert _moves(fake)[1:] == [(ids[_item(2).id], "mob-s-canceled")]
    assert [link.stage for link in store.linear_links()] == ["closed"]


def test_a_lookup_never_brings_back_a_member_who_left_during_it(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    fake.on_lookup = lambda email: store.remove_member(dana.member_id)  # Leave, mid-lookup
    _writer(store, fake).run()
    newcomer = store.add_member("zed@example.com", "Zed", read_only=False, today=TODAY)
    assert newcomer.id != dana.member_id  # an id is never given to someone else
    assert store.linear_teams(newcomer.id) == linear.LinearTeams()
    assert store._db.execute("SELECT count(*) FROM linear_members").fetchone()[0] == 0


def test_the_client_checks_the_http_status_and_graphql_errors(monkeypatch):
    client = LinearClient(KEY, transport=lambda body, headers: (401, b'{"data": {}}'))
    with pytest.raises(LinearError):
        client.user_teams("dana@example.com")
    errors = json.dumps({"errors": [{"message": KEY}]}).encode()
    client = LinearClient(KEY, transport=lambda body, headers: (200, errors))
    with pytest.raises(LinearError) as err:
        client.user_teams("dana@example.com")
    assert KEY not in str(err.value)


@pytest.mark.parametrize("status", [200, 400])
def test_a_refusal_is_logged_with_its_step_and_linears_code_never_its_text(store, caplog, status):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1)], [], TODAY)
    refusal = {"message": f"no label for you {KEY}", "extensions": {"code": "FORBIDDEN"}}
    odd = {"message": "x", "extensions": {"code": "not a code; DROP TABLE"}}
    fake = FakeLinear(label=False)

    def refuse_labels(body, headers):
        if b"LabelCreate" in body:
            return status, json.dumps({"errors": [refusal, odd]}).encode()
        return fake(body, headers)

    with caplog.at_level(logging.ERROR, logger="onthat.hub"):
        _writer(store, refuse_labels).run()
    reason = "http 400 FORBIDDEN" if status == 400 else "graphql error FORBIDDEN"
    assert f"linear write failed (Refused: LabelCreate: {reason})" in caplog.text
    assert KEY not in caplog.text and "no label" not in caplog.text and "DROP" not in caplog.text


def test_hub_mode_never_calls_linear(store, tmp_path, monkeypatch):
    monkeypatch.setattr(linear, "urllib_transport", lambda *a: pytest.fail("Linear called"))
    assert writer_for(store, HubConfig(db_path=tmp_path / "hub.db")) is None
    on = HubConfig(db_path=tmp_path / "hub.db", record="hub+linear", linear=CFG)
    assert writer_for(store, on, transport=FakeLinear()) is not None


@pytest.mark.parametrize(("approved", "moved_to"), [("issue:MOB", "team-mob"), ("issue:ENG", None)])
def test_an_old_issue_off_the_board_moves_when_its_item_comes_back_for_another_team(
    store, approved, moved_to
):
    dana = _device(store, "dana@example.com")
    _old_issue(store, dana, _item(1), "issue-9", stage="closed")  # left the board before
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    writer = _writer(store, fake)
    writer.run()
    store.put_items(dana, [_item(1, "commit", linear=approved)], [], TODAY)  # back, approved
    writer.run()
    ((_, update),) = fake.ops("IssueUpdate")
    assert update["input"].get("teamId") == moved_to  # where it was approved for; else in place
    assert [link.approved for link in store.linear_links()] == [approved]


def test_an_earlier_comment_stays_until_its_item_can_have_its_own_issue(store):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "commit", linear="issue:WEB")], [], TODAY)  # not her team
    _old_comment(store, dana, 1)
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    _writer(store, fake).run()
    assert fake.ops("CommentDelete", "IssueCreate") == []
    assert [link.kind for link in store.linear_links()] == ["comment"]


def test_an_old_issue_whose_teams_key_changed_is_still_updated_where_it_is(store):
    """MOB's key became MOBI in Linear before the hub learned the old issue's approval. Its
    item, still approved for MOB, changed: no team it could move to, so it is updated where it
    is, without asking Linear which team that is."""
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1, "commit", linear="issue:MOB")], [], TODAY)
    _old_issue(store, dana, _item(1), "issue-9")
    fake = FakeLinear(users={"dana@example.com": ["MOBI"]})
    fake.teams = {"ENG": "team-1", "MOBI": "team-mob"}
    fake.issue_team["issue-9"] = "team-mob"
    _writer(store, fake).run()
    assert fake.ops("IssueTeamKey") == []
    ((_, update),) = fake.ops("IssueUpdate")
    assert (update["input"]["stateId"], "teamId" in update["input"]) == ("mob-s-progress", False)


APP = LinearConfig("", "ENG", client_id="onthat-app-id", client_secret="onthat-app-secret")


class FakeSignIn:
    """Linear's token endpoint: hands out tok-1, tok-2, ... or refuses with `refuse`."""

    def __init__(self, refuse: tuple[int, bytes] | None = None) -> None:
        self.forms: list[dict[str, list[str]]] = []
        self.refuse = refuse

    def __call__(self, body: bytes) -> tuple[int, bytes]:
        self.forms.append(parse_qs(body.decode()))
        if self.refuse:
            return self.refuse
        return 200, json.dumps({"access_token": f"tok-{len(self.forms)}"}).encode()


def test_the_onthat_app_signs_in_once_and_writes_as_itself_never_with_a_key(store, tmp_path):
    dana = _device(store, "dana@example.com")
    store.put_items(dana, [_item(1), _item(2, "commit")], [], TODAY)
    fake, sign_in = FakeLinear(), FakeSignIn()
    on = HubConfig(db_path=tmp_path / "hub.db", record="hub+linear", linear=APP)
    writer_for(store, on, transport=fake, sign_in=sign_in, clock=lambda: NOW).run()
    assert len(fake.ops("IssueCreate")) == 2
    (form,) = sign_in.forms
    assert form == {
        "grant_type": ["client_credentials"],
        "client_id": ["onthat-app-id"],
        "client_secret": ["onthat-app-secret"],
        "scope": ["read,issues:create"],
    }
    assert {h["Authorization"] for h in fake.headers} == {"Bearer tok-1"}


def test_an_expired_app_token_is_renewed_once_and_the_call_sent_again():
    sign_in, sent = FakeSignIn(), []

    def expire_first(body, headers):
        sent.append(headers["Authorization"])
        if len(sent) == 1:
            return 401, b'{"errors": [{"extensions": {"code": "AUTHENTICATION_ERROR"}}]}'
        teams = {"teams": {"nodes": [{"key": "ENG"}]}}
        return 200, json.dumps({"data": {"users": {"nodes": [teams]}}}).encode()

    client = LinearClient("", expire_first, app=("id", "secret"), sign_in=sign_in)
    assert client.user_teams("dana@example.com") == ["ENG"]
    assert sent == ["Bearer tok-1", "Bearer tok-2"]
    refused, sign_in = (lambda b, h: (401, b"{}")), FakeSignIn()
    always = LinearClient("", refused, app=("id", "secret"), sign_in=sign_in, clock=lambda: NOW)
    with pytest.raises(LinearError, match="UserTeams: http 401"):
        always.user_teams("dana@example.com")  # one retry, not a loop
    with pytest.raises(LinearError, match="SignIn: paused"):
        always.user_teams("dana@example.com")  # a new token refused too: no sign-in per call
    assert len(sign_in.forms) == 2


def test_a_refused_sign_in_names_oauths_code_never_the_secret_and_waits_a_minute():
    now = [NOW]
    refusal = json.dumps({"error": "invalid_client", "error_description": "onthat-app-secret"})
    sign_in = FakeSignIn(refuse=(400, refusal.encode()))
    client = LinearClient(
        "",
        FakeLinear(users={"dana@example.com": ["ENG"]}),
        app=("id", "onthat-app-secret"),
        sign_in=sign_in,
        clock=lambda: now[0],
    )
    with pytest.raises(LinearError) as err:
        client.user_teams("dana@example.com")
    assert str(err.value) == "SignIn: http 400 invalid_client"
    with pytest.raises(LinearError, match="paused"):
        client.user_teams("dana@example.com")
    assert len(sign_in.forms) == 1
    now[0] += linear.SIGN_IN_PAUSE
    sign_in.refuse = None
    assert client.user_teams("dana@example.com") == ["ENG"]


def test_an_unreachable_sign_in_is_named_and_paused_like_a_refusal():
    def down(body):
        raise TimeoutError("timed out")

    client = LinearClient("", FakeLinear(), app=("id", "secret"), sign_in=down, clock=lambda: NOW)
    with pytest.raises(LinearError, match="SignIn: unreachable"):
        client.user_teams("dana@example.com")
    with pytest.raises(LinearError, match="SignIn: paused"):
        client.user_teams("dana@example.com")


def test_the_token_asks_for_comments_only_with_tickets_on(store, tmp_path):
    def scope(tickets):
        sign_in = FakeSignIn()
        cfg = LinearConfig("", "ENG", client_id="id", client_secret="secret", tickets=tickets)
        on = HubConfig(db_path=tmp_path / "hub.db", record="hub+linear", linear=cfg)
        writer = writer_for(store, on, transport=FakeLinear(), sign_in=sign_in, clock=lambda: NOW)
        writer._client.workspace()  # the first call signs in
        return sign_in.forms[0]["scope"]

    assert scope(False) == ["read,issues:create"]
    assert scope(True) == ["read,issues:create,comments:create"]


def test_a_ticket_moves_only_forward_and_never_to_done_or_canceled():
    by = {s["id"]: s for s in STATES}
    todo = {"plan": "", "commit": "in progress", "pr": "In Review"}
    assert linear.ticket_moves(by["s-todo"], STATES) == todo
    assert linear.ticket_moves(by["s-backlog"], STATES)["plan"] == "Todo"
    assert linear.ticket_moves(by["s-triage"], STATES)["plan"] == "Todo"
    assert linear.ticket_moves(by["s-blocked"], STATES)["commit"] == "in progress"
    none = {"plan": "", "commit": "", "pr": ""}
    assert linear.ticket_moves(by["s-review"], STATES) == none
    assert linear.ticket_moves(by["s-done"], STATES) == none
    assert linear.ticket_moves(by["s-canceled"], STATES) == none
    assert not linear._ahead(by["s-done"], by["s-todo"])


def test_the_new_calls_send_what_linear_expects():
    fake, queries = FakeLinear(users={"dana@example.com": ["ENG"]}), []

    def spy(body, headers):
        queries.append(json.loads(body)["query"])
        return fake(body, headers)

    client = LinearClient(KEY, transport=spy)
    assert client.workspace() == "acme"
    client.comment("issue-1", "Plan: a cache")
    client.mark_duplicate("issue-2", "issue-1")
    assert fake.ops("CommentCreate") == [
        ("CommentCreate", {"issueId": "issue-1", "body": "Plan: a cache"})
    ]
    assert fake.ops("RelationCreate") == [
        ("RelationCreate", {"issueId": "issue-2", "relatedIssueId": "issue-1"})
    ]
    assert "type: duplicate" in queries[-1]
    fake.tickets["ENG-123"] = {"id": "i-123", "identifier": "ENG-123"}
    assert client.ticket("ENG-123")["id"] == "i-123"
    assert fake.ops("Ticket")[-1] == ("Ticket", {"id": "ENG-123"})
    assert client.ticket("ENG-999") is None  # Linear refuses it
    fake.assigned, fake.unassigned = [{"identifier": "ENG-1"}], [{"identifier": "ENG-2"}]
    fake.calls.clear()
    user, nodes = client.open_tickets("dana@example.com", ["ENG", "MOB"])
    assert (user, nodes) == ("user-1", [{"identifier": "ENG-1"}, {"identifier": "ENG-2"}])
    assert fake.calls == [("OpenTickets", {"email": "dana@example.com", "teams": ["ENG", "MOB"]})]
    assert client.open_tickets("nobody@example.com", ["ENG"])[0] == ""
    fake.fail = 1
    with pytest.raises(LinearError):  # a server error is not "refused": the caller retries
        client.ticket("ENG-123")


def test_open_tickets_names_the_closed_state_types_as_text():
    """Linear matches a state's type as text (WorkflowStateFilter.type is a StringComparator,
    whose nin takes [String!]), so unquoted names fail its validation: the live hub answered
    OpenTickets with GRAPHQL_VALIDATION_FAILED, which this fake would never notice."""
    fake, queries = FakeLinear(users={"dana@example.com": ["ENG"]}), []

    def spy(body, headers):
        queries.append(json.loads(body)["query"])
        return fake(body, headers)

    LinearClient(KEY, transport=spy).open_tickets("dana@example.com", ["ENG"])
    assert 'state: {type: {nin: ["completed", "canceled"]}}' in queries[-1]


TICKETS = LinearConfig(api_key=KEY, team="ENG", tickets=True)
STATE = {s["id"]: s for s in STATES}
DANA = {"id": "user-1", "email": "Dana@Example.com"}  # Linear's user for Dana, as Linear spells it
BEN = {"id": "user-2", "email": "ben@example.com"}


def _ticket(number="ENG-123", state="s-todo", assignee=None, team="ENG", labels=()):
    """The ticket Linear answers for `number` (Ticket): in that team, at that state of STATES.
    Its id (i-ENG-123) is never one of the fake's own issues' (issue-N)."""
    return {
        "id": f"i-{number}",
        "identifier": number,
        "state": STATE[state],
        "team": {"key": team},
        "assignee": assignee,
        "labels": {"nodes": [{"name": name} for name in labels]},
    }


def _listed(number, title="Grid is slow", state="s-todo", labels=()):
    """An open issue as a member's list reads it (OpenTickets)."""
    return {
        "id": f"i-{number}",
        "identifier": number,
        "title": title,
        "state": {k: v for k, v in STATE[state].items() if k != "id"},
        "team": {"key": "ENG"},
        "labels": {"nodes": [{"name": name} for name in labels]},
    }


def _ticket_writer(store, fake, clock=lambda: NOW):
    return linear.LinearWriter(store, TICKETS, LinearClient(KEY, transport=fake), clock=clock)


def _tickets_kept(fake):
    """Every call naming a ticket (i-...) is one Onthat may make on a ticket it did not open: an
    assignment, a move forward to an unstarted or started state, a comment, or the ticket a
    duplicate mark points to. None treats it as Onthat's own issue: rewritten, moved to another
    team, closed or canceled, its team's states read."""
    for op, v in fake.history:
        if op == "IssueUpdate" and v["id"].startswith("i-"):
            assert set(v["input"]) <= {"stateId", "assigneeId"}, v
            state = v["input"].get("stateId", "s-todo")  # ENG's, or another team's: web-s-todo
            assert STATE[state[state.find("s-") :]]["type"] in ("unstarted", "started"), v
        if op in ("IssueTeam", "IssueTeamKey", "CommentDelete"):
            assert not v["id"].startswith("i-"), (op, v)
        if op == "RelationCreate":
            assert not v["issueId"].startswith("i-"), v


def test_open_tickets_are_refreshed_every_ten_minutes_without_onthat_own_issues(store, caplog):
    dana, ben = _device(store, "dana@example.com"), _device(store, "ben@example.com")
    store.add_member("pat@example.com", "Pat", read_only=True, today=TODAY)  # shares nothing
    long = "Grid is\nslow \u202e" + "x" * 136  # 150 characters, two of them control characters
    fake = FakeLinear(users={"dana@example.com": ["ENG"], "ben@example.com": ["ENG"]})
    fake.assigned = [_listed("ENG-1", long), _listed("ENG-2", labels=("onthat",)), _listed("eng-3")]
    fake.unassigned = [_listed("ENG-4", "Fix login", "s-review")]
    now = [NOW]
    writer = _ticket_writer(store, fake, clock=lambda: now[0])
    writer.run()
    asked = [v["email"] for _, v in fake.ops("OpenTickets")]
    assert asked == ["ben@example.com", "dana@example.com"]  # one call each, in name order
    kept = store.linear_tickets(dana.member_id)
    assert (kept.user_id, kept.checked) == ("user-1", NOW.isoformat())
    assert [t.number for t in kept.tickets] == ["ENG-1", "ENG-4"]  # no onthat issue, no bad number
    todo, review = kept.tickets
    assert todo.title == long.replace("\n", "").replace("\u202e", "")[:100]
    assert (len(todo.title), todo.status, todo.team, todo.linear_id) == (
        100,
        "Todo",
        "ENG",
        "i-ENG-1",
    )
    assert todo.moves == {"plan": "", "commit": "in progress", "pr": "In Review"}
    assert (review.status, review.moves) == ("In Review", {"plan": "", "commit": "", "pr": ""})
    fake.calls.clear()
    now[0] = NOW + timedelta(minutes=9)
    writer.run()
    assert fake.ops("OpenTickets") == []
    now[0] = NOW + timedelta(minutes=10)
    writer.run()
    assert len(fake.ops("OpenTickets")) == 2
    fake.assigned, fake.fail = [], 1  # Ben's read, first by name, fails: his last list stays
    now[0] = NOW + timedelta(minutes=20)
    with caplog.at_level(logging.ERROR, logger="onthat.hub"):
        writer.run()
    assert "linear refresh_tickets failed (LinearError: OpenTickets: http 500)" in caplog.text
    bens = store.linear_tickets(ben.member_id)
    assert [t.number for t in bens.tickets] == ["ENG-1", "ENG-4"]
    assert bens.checked == (NOW + timedelta(minutes=10)).isoformat()  # read again next pass
    assert [t.number for t in store.linear_tickets(dana.member_id).tickets] == ["ENG-4"]


def test_a_tickets_state_names_reach_laptops_without_control_characters(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    listed = _listed("ENG-1")
    listed["state"] = listed["state"] | {"name": "To\u202edo\n"}
    fake.assigned = [listed]
    _ticket_writer(store, fake).run()
    assert [t.status for t in store.linear_tickets(dana.member_id).tickets] == ["Todo"]
    # with no state named In Progress, a commit moves to the first started one: its name, clean
    nodes = [s | {"name": "Bloc\u202eked"} if s["id"] == "s-blocked" else s for s in STATES]
    nodes = [s for s in nodes if s["id"] != "s-progress"]
    assert linear.ticket_moves(STATE["s-todo"], nodes)["commit"] == "Blocked"


def test_a_member_without_a_linear_user_gets_an_empty_list(store, caplog):
    dana, eve = _device(store, "dana@example.com"), _device(store, "eve@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})  # no Linear user has Eve's email
    fake.unassigned = [_listed("ENG-4")]
    with caplog.at_level(logging.WARNING, logger="onthat.hub"):
        _ticket_writer(store, fake).run()
    assert store.linear_tickets(eve.member_id) == LinearTickets("", (), NOW.isoformat())
    assert [t.number for t in store.linear_tickets(dana.member_id).tickets] == ["ENG-4"]
    assert "linear" not in caplog.text  # no error


def test_the_first_write_assigns_moves_forward_and_comments_once_per_stage(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket()  # unassigned, in Todo
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(1, linear="ticket:ENG-123")], [], TODAY)
    writer.run()
    assigned = {"id": "i-ENG-123", "input": {"assigneeId": "user-1"}}
    assert fake.ops("IssueUpdate") == [("IssueUpdate", assigned)]  # Todo is not ahead of Todo
    ((_, comment),) = fake.ops("CommentCreate")
    assert comment["issueId"] == "i-ENG-123"
    assert comment["body"].startswith("**Cache thumbnails in the grid**\n\nAdds a cache.")
    assert comment["body"].endswith("Shared in Onthat by Dana · project Grid · stage plan")
    assert fake.ops("IssueCreate") == []
    assert store.linear_link_states(dana.member_id) == {_item(1).id: "ticket:ENG-123"}
    fake.tickets["ENG-123"]["assignee"] = DANA  # Linear has it as hers now
    fake.calls.clear()
    edited = _item(1, headline="Cache and resize", linear="ticket:ENG-123")
    store.put_items(dana, [edited], [], TODAY)
    writer.run()
    assert fake.calls == []  # an update within the stage: nothing, not even a read
    store.put_items(dana, [_item(1, "commit", linear="ticket:ENG-123")], [], TODAY)
    writer.run()
    writer.run()
    assert _moves(fake) == [("i-ENG-123", "s-progress")]
    ((_, comment),) = fake.ops("CommentCreate")
    assert comment["body"].endswith("stage commit")
    _tickets_kept(fake)


def test_a_ticket_already_past_the_stage_is_never_moved_back(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket(state="s-review", assignee=DANA)  # moved on by hand
    writer = _ticket_writer(store, fake)
    for stage in ("commit", "pr", "commit"):  # the last goes back a stage
        store.put_items(dana, [_item(1, stage, linear="ticket:ENG-123")], [], TODAY)
        writer.run()
    assert fake.ops("IssueUpdate") == []
    stages = [v["body"].rsplit(" ", 1)[-1] for _, v in fake.ops("CommentCreate")]
    assert stages == ["commit", "pr"]  # one comment a stage, none for going back
    assert len(fake.ops("Ticket")) == 2
    _tickets_kept(fake)


def test_a_ticket_assigned_to_someone_else_or_closed_at_first_write_gets_onthat_own_issue(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})  # her one team: MOB
    fake.tickets["ENG-121"] = _ticket("ENG-121", assignee=BEN)
    fake.tickets["ENG-122"] = _ticket("ENG-122", assignee={"id": "app-1", "email": None})
    fake.tickets["ENG-123"] = _ticket("ENG-123", state="s-done", assignee=DANA)
    fake.tickets["ENG-124"] = _ticket("ENG-124", state="s-canceled", assignee=DANA)  # canceled
    items = [_item(n, linear=f"ticket:ENG-12{n}") for n in (1, 2, 3, 4)]
    store.put_items(dana, items, [], TODAY)
    writer = _ticket_writer(store, fake)
    writer.run()
    created = [v["input"] for _, v in fake.ops("IssueCreate")]
    assert [(new["teamId"], new["stateId"]) for new in created] == [("team-mob", "mob-s-todo")] * 4
    assert fake.ops("CommentCreate", "IssueUpdate", "RelationCreate") == []
    assert store.linear_link_states(dana.member_id) == {item.id: "issue" for item in items}
    fake.calls.clear()
    store.put_items(dana, [_item(1, "commit", linear="ticket:ENG-121"), *items[1:]], [], TODAY)
    writer.run()
    assert fake.ops("Ticket") == []  # Onthat's own issue from then on, updated as any
    ((_, update),) = fake.ops("IssueUpdate")
    assert update["input"]["stateId"] == "mob-s-progress"
    assert "stage commit" in update["input"]["description"]
    _tickets_kept(fake)


def test_a_ticket_linear_cannot_find_is_treated_as_not_theirs(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})  # ENG-123 renamed, moved or deleted
    store.put_items(dana, [_item(1, linear="ticket:ENG-123")], [], TODAY)
    _ticket_writer(store, fake).run()
    assert [v["id"] for _, v in fake.ops("Ticket")] == ["ENG-123"]
    ((_, created),) = fake.ops("IssueCreate")
    assert created["input"]["teamId"] == "team-1" and fake.ops("CommentCreate") == []
    assert store.linear_link_states(dana.member_id) == {_item(1).id: "issue"}


def test_a_ticket_closed_or_reassigned_later_stops_with_nothing_written(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    for n in (1, 2, 3):
        fake.tickets[f"ENG-12{n}"] = _ticket(f"ENG-12{n}", assignee=DANA)
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(n, linear=f"ticket:ENG-12{n}") for n in (1, 2, 3)], [], TODAY)
    writer.run()
    assert len(fake.ops("CommentCreate")) == 3
    fake.tickets["ENG-121"]["state"] = STATE["s-done"]  # closed in Linear
    fake.tickets["ENG-122"]["assignee"] = BEN  # given to Ben
    fake.tickets["ENG-123"]["id"] = "i-other"  # the number names another issue now
    fake.calls.clear()
    store.put_items(
        dana, [_item(n, "commit", linear=f"ticket:ENG-12{n}") for n in (1, 2, 3)], [], TODAY
    )
    writer.run()
    assert fake.ops("CommentCreate", "IssueUpdate", "IssueCreate", "RelationCreate") == []
    assert store.linear_link_states(dana.member_id) == {
        _item(n).id: f"stopped:ENG-12{n}" for n in (1, 2, 3)
    }
    fake.calls.clear()
    store.put_items(
        dana, [_item(n, "pr", linear=f"ticket:ENG-12{n}") for n in (1, 2, 3)], [], TODAY
    )
    writer.run()
    assert fake.calls == []  # stopped for good: not even a read
    _tickets_kept(fake)


def test_a_step_linear_refuses_is_skipped_and_the_comment_still_goes(store, caplog):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket()  # unassigned, in Todo
    fake.tickets["ENG-124"] = _ticket("ENG-124", assignee=DANA)
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(2)], [], TODAY)
    writer.run()  # item 2 gets Onthat's own issue
    fake.refuse = {"IssueUpdate", "RelationCreate"}  # say the scope allows neither
    items = [_item(1, "commit", linear="ticket:ENG-123"), _item(2, linear="ticket:ENG-124")]
    store.put_items(dana, items, [], TODAY)
    fake.calls.clear()
    with caplog.at_level(logging.WARNING, logger="onthat.hub"):
        writer.run()
        # once each: item 1's assignment and move, item 2's cancel of its own issue
        assert len(fake.ops("IssueUpdate")) == 3 and len(fake.ops("RelationCreate")) == 1
        assert [v["issueId"] for _, v in fake.ops("CommentCreate")] == ["i-ENG-123", "i-ENG-124"]
        assert store.linear_link_states(dana.member_id) == {
            _item(1).id: "ticket:ENG-123",
            _item(2).id: "ticket:ENG-124",
        }
        fake.calls.clear()
        writer.run()
        assert fake.calls == []  # nothing is retried
        fake.refuse = {"CommentCreate"}
        store.put_items(dana, [_item(1, "pr", linear="ticket:ENG-123"), items[1]], [], TODAY)
        writer.run()
        writer.run()
    assert len(fake.ops("CommentCreate")) == 1  # refused once, its stage recorded
    for step, op in [
        ("ticket assignment", "IssueUpdate"),
        ("ticket move", "IssueUpdate"),
        ("own issue cancel", "IssueUpdate"),
        ("duplicate mark", "RelationCreate"),
        ("ticket comment", "CommentCreate"),
    ]:
        assert f"linear {step} skipped ({op}: graphql error FORBIDDEN)" in caplog.text
    assert "failed" not in caplog.text
    _tickets_kept(fake)


def test_an_item_with_onthat_own_issue_approved_for_a_ticket_cancels_its_issue_once(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-121"] = _ticket("ENG-121", assignee=DANA)
    fake.tickets["ENG-122"] = _ticket("ENG-122", assignee=BEN)  # not hers
    fake.tickets["ENG-123"] = _ticket("ENG-123", assignee=DANA)
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(1), _item(2), _item(3)], [], TODAY)
    writer.run()  # Onthat's own issues, in ENG
    store.put_items(dana, [_item(1), _item(2)], [], TODAY)
    writer.run()  # 3 leaves the board: its issue is closed
    own = {link.item_id: link.linear_id for link in store.linear_links()}
    fake.calls.clear()
    on_tickets = [_item(n, linear=f"ticket:ENG-12{n}") for n in (1, 2, 3)]
    store.put_items(dana, on_tickets, [], TODAY)  # approved again, each for a ticket
    writer.run()
    writer.run()
    assert _moves(fake) == [(own[_item(1).id], "s-canceled")]  # a closed one stays as it was
    duplicate = {"issueId": own[_item(1).id], "relatedIssueId": "i-ENG-121"}
    assert fake.ops("RelationCreate") == [("RelationCreate", duplicate)]
    assert [v["issueId"] for _, v in fake.ops("CommentCreate")] == ["i-ENG-121", "i-ENG-123"]
    assert store.linear_link_states(dana.member_id) == {
        _item(1).id: "ticket:ENG-121",
        _item(2).id: "issue",
        _item(3).id: "ticket:ENG-123",
    }
    fake.calls.clear()  # item 2 keeps its own issue, updated where it is from then on
    store.put_items(dana, [_item(2, "commit", linear="ticket:ENG-122")], [], TODAY)
    writer.run()
    assert fake.ops("Ticket") == [] and _moves(fake) == [(own[_item(2).id], "s-progress")]
    _tickets_kept(fake)


def test_not_this_ticket_stops_writing_to_it_and_opens_onthat_own_issue(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket(assignee=DANA)
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(1, linear="ticket:ENG-123")], [], TODAY)
    writer.run()
    assert len(fake.ops("CommentCreate")) == 1
    fake.calls.clear()
    store.put_items(dana, [_item(1)], [], TODAY)  # "Not this ticket": approved for ENG instead
    writer.run()
    ((_, created),) = fake.ops("IssueCreate")
    assert created["input"]["teamId"] == "team-1"
    assert fake.ops("Ticket", "CommentCreate", "IssueUpdate") == []
    assert store.linear_link_states(dana.member_id) == {_item(1).id: "issue"}
    store.put_items(dana, [_item(1, "commit")], [], TODAY)
    writer.run()
    (link,) = store.linear_links()
    assert [v["id"] for _, v in fake.ops("IssueUpdate")] == [link.linear_id]  # its own issue
    assert fake.ops("CommentCreate") == []
    _tickets_kept(fake)


def test_an_item_approved_elsewhere_never_rewrites_or_cancels_its_ticket(store):
    """An item on a ticket approved again for Onthat's own issue (in the hub's team or another of
    the member's), for another ticket, after its link stopped, or with tickets turned off: the
    ticket is left as it is, never treated as Onthat's own issue."""
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    for n in (1, 2, 3, 4, 5):
        fake.tickets[f"ENG-12{n}"] = _ticket(f"ENG-12{n}", assignee=DANA)
    writer = _ticket_writer(store, fake)
    for stage in ("plan", "commit"):
        store.put_items(
            dana, [_item(n, stage, linear=f"ticket:ENG-12{n}") for n in (1, 2, 3, 4)], [], TODAY
        )
        writer.run()
        fake.tickets["ENG-124"]["state"] = STATE["s-done"]  # 4's link stops at commit
    assert len(fake.ops("CommentCreate")) == 7
    before = len(fake.history)
    again = [_item(1, "pr"), _item(2, "pr", linear="issue:MOB"), _item(4, "pr")]
    store.put_items(dana, [*again, _item(3, "pr", linear="ticket:ENG-125")], [], TODAY)
    writer.run()
    writer.run()
    store.put_items(dana, [*again, _item(3, "pr")], [], TODAY)  # 3: "Not this ticket" too
    _writer(store, fake).run()  # with tickets turned off
    later = json.dumps(fake.history[before:])
    assert not any(f"i-ENG-12{n}" in later for n in (1, 2, 3, 4))  # left as they are
    created = [v["input"]["teamId"] for _, v in fake.ops("IssueCreate")]
    assert created == ["team-1", "team-mob", "team-1"]  # items 1 and 2, then 3; 4 stays stopped
    assert [v["issueId"] for _, v in fake.ops("CommentCreate")][7:] == ["i-ENG-125"]
    # 4's stopped link is for its ticket, not for Onthat's own issue it is approved for now: not
    # reported, so its laptop goes by the item's own stamp
    states = store.linear_link_states(dana.member_id)
    assert states == {_item(n).id: "issue" for n in (1, 2, 3)}
    _tickets_kept(fake)


def test_unsharing_or_leaving_the_board_leaves_a_ticket_as_it_is(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket(assignee=DANA)
    fake.tickets["ENG-124"] = _ticket("ENG-124", assignee=DANA)
    writer = _ticket_writer(store, fake)
    items = [_item(1, "pr", linear="ticket:ENG-123"), _item(2, "commit", linear="ticket:ENG-124")]
    store.put_items(dana, items, [], TODAY)
    writer.run()
    fake.calls.clear()
    store.put_items(dana, [], [_item(1).id], TODAY)  # 1 unshared; 2 leaves the board
    writer.run()
    writer.run()
    ops = ("IssueUpdate", "IssueTeam", "CommentDelete", "IssueCreate", "CommentCreate")
    assert fake.ops(*ops) == []
    assert [link.item_id for link in store.linear_links()] == [_item(2).id]  # unshare drops it
    _tickets_kept(fake)


def test_with_tickets_off_the_writer_makes_no_new_call(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket()
    fake.assigned = [_listed("ENG-123")]
    writer = _writer(store, fake)  # tickets off
    for stage in ("plan", "commit"):
        store.put_items(dana, [_item(1, stage, linear="ticket:ENG-123"), _item(2)], [], TODAY)
        writer.run()
    new = ("Organization", "OpenTickets", "Ticket", "CommentCreate", "RelationCreate")
    assert fake.ops(*new) == []
    assert [link.item_id for link in store.linear_links()] == [_item(2).id]  # 1 stays on the hub
    assert (store.linear_tickets(dana.member_id), store.linear_workspace()) == (LinearTickets(), "")


def test_an_earlier_comment_is_deleted_before_its_item_goes_to_a_ticket(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket(assignee=DANA)
    store.put_items(dana, [_item(1, "commit", linear="ticket:ENG-123")], [], TODAY)
    _old_comment(store, dana, 1)
    _ticket_writer(store, fake).run()
    assert fake.ops("CommentDelete") == [("CommentDelete", {"id": "c-1"})]
    assert [v["issueId"] for _, v in fake.ops("CommentCreate")] == ["i-ENG-123"]
    assert store.linear_link_states(dana.member_id) == {_item(1).id: "ticket:ENG-123"}


def test_the_workspace_is_read_until_kept_and_kept_only_when_well_formed(store):
    fake = FakeLinear()
    fake.url_key = "acme/../elsewhere"  # never part of a link a laptop builds
    writer = _ticket_writer(store, fake)
    writer.run()
    assert store.linear_workspace() == ""
    fake.url_key = "acme"
    writer.run()
    writer.run()
    assert len(fake.ops("Organization")) == 2 and store.linear_workspace() == "acme"


def test_a_stopped_ticket_stays_stopped_until_its_item_is_approved_for_another(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-121"] = _ticket("ENG-121", assignee=DANA)
    fake.tickets["ENG-122"] = _ticket("ENG-122", assignee=DANA)
    fake.tickets["ENG-125"] = _ticket("ENG-125")  # unassigned, in Todo
    writer = _ticket_writer(store, fake)
    for stage in ("plan", "commit"):
        store.put_items(
            dana, [_item(n, stage, linear=f"ticket:ENG-12{n}") for n in (1, 2)], [], TODAY
        )
        writer.run()
        fake.tickets["ENG-121"]["state"] = fake.tickets["ENG-122"]["state"] = STATE["s-done"]
    before = len(fake.history)  # both links stopped at commit
    store.put_items(dana, [_item(1, "pr"), _item(2, "pr", linear="ticket:ENG-125")], [], TODAY)
    writer.run()
    writer.run()
    later = fake.history[before:]
    assert "ENG-121" not in json.dumps(later) and "ENG-122" not in json.dumps(later)
    assert fake.ops("IssueCreate") == []  # no issue of Onthat's own halfway through
    # 1, approved for Onthat's own issue now, stays stopped and is not reported: its laptop goes
    # by the item's own stamp
    assert store.linear_link_states(dana.member_id) == {_item(2).id: "ticket:ENG-125"}
    # approved for another ticket: a first write there, as for an item without a link
    assert [v["id"] for op, v in later if op == "Ticket"] == ["ENG-125"]
    updates = [v["input"] for op, v in later if op == "IssueUpdate"]
    assert updates == [{"assigneeId": "user-1"}, {"stateId": "s-review"}]
    assert [v["issueId"] for op, v in later if op == "CommentCreate"] == ["i-ENG-125"]
    _tickets_kept(fake)


def test_a_ticket_linear_refuses_to_read_is_logged_by_its_codes_only(caplog):
    refusal = {"message": "Entity ENG-9 is secret-plans", "extensions": {"code": "FORBIDDEN"}}
    answer = json.dumps({"data": None, "errors": [refusal]}).encode()
    client = LinearClient(KEY, transport=lambda body, headers: (200, answer))
    with caplog.at_level(logging.WARNING, logger="onthat.hub"):
        assert client.ticket("ENG-9") is None
    assert "linear ticket not read (Ticket: graphql error FORBIDDEN)" in caplog.text
    assert "secret-plans" not in caplog.text and "ENG-9" not in caplog.text


@pytest.mark.parametrize("status", [200, 400, 429])
def test_a_rate_limit_is_never_a_refusal_whatever_its_status(status):
    limited = {"message": "slow down", "extensions": {"code": "RATELIMITED"}}
    answer = json.dumps({"errors": [{"extensions": {"code": "FORBIDDEN"}}, limited]}).encode()
    client = LinearClient(KEY, transport=lambda body, headers: (status, answer))
    with pytest.raises(LinearError) as err:
        client.ticket("ENG-123")  # raised, never taken for "not found": the caller tries again
    assert not isinstance(err.value, linear.Refused) and "RATELIMITED" in str(err.value)


def test_a_rate_limited_call_is_tried_again_and_never_ends_a_write(store, caplog):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-123"] = _ticket(assignee=DANA)
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(1, linear="ticket:ENG-123")], [], TODAY)
    with caplog.at_level(logging.WARNING, logger="onthat.hub"):
        fake.rate_limited = {"Ticket"}
        writer.run()  # the first write's read: nothing written, no issue of Onthat's own
        assert fake.ops("IssueCreate", "CommentCreate") == [] and store.linear_links() == []
        fake.rate_limited = set()
        writer.run()  # tried again
        assert store.linear_link_states(dana.member_id) == {_item(1).id: "ticket:ENG-123"}
        store.put_items(dana, [_item(1, "commit", linear="ticket:ENG-123")], [], TODAY)
        fake.rate_limited = {"Ticket"}
        writer.run()  # a later write's read: the link does not stop
        assert store.linear_link_states(dana.member_id) == {_item(1).id: "ticket:ENG-123"}
        fake.rate_limited = {"CommentCreate"}
        writer.run()  # the comment: not skipped as refused, so its stage is not recorded
        assert store.linear_links()[0].stage == "plan"
        fake.rate_limited = set()
        writer.run()
        writer.run()
    stages = [v["body"].rsplit(" ", 1)[-1] for _, v in fake.ops("CommentCreate")]
    assert stages == ["plan", "commit", "commit"]  # the first commit one was rate limited
    assert store.linear_links()[0].stage == "commit"
    assert "linear write failed (LinearError: Ticket: http 400 RATELIMITED)" in caplog.text
    assert "linear write failed (LinearError: CommentCreate: http 400 RATELIMITED)" in caplog.text
    assert "skipped" not in caplog.text
    _tickets_kept(fake)


def test_a_member_with_no_usable_teams_is_asked_only_their_own_tickets(store):
    dana = _device(store, "dana@example.com")
    fake, queries = FakeLinear(users={"dana@example.com": ["SEC"]}), []  # SEC: Onthat can't see it
    fake.assigned, fake.unassigned = [_listed("ENG-1")], [_listed("ENG-4")]

    def spy(body, headers):
        queries.append(json.loads(body)["query"])
        return fake(body, headers)

    linear.LinearWriter(store, TICKETS, LinearClient(KEY, transport=spy), clock=lambda: NOW).run()
    assert store.linear_teams(dana.member_id).teams == ()
    assert fake.ops("OpenTickets") == [("OpenTickets", {"email": "dana@example.com"})]
    (query,) = [q for q in queries if "OpenTickets" in q]
    assert "unassigned" not in query and "$teams" not in query and "null: true" not in query
    assert [t.number for t in store.linear_tickets(dana.member_id).tickets] == ["ENG-1"]


def test_an_unassigned_ticket_is_written_to_only_in_one_of_the_members_teams(store):
    """Checked live, as Linear answers, not from her list (minutes old): a ticket of nobody's
    is hers to write to only in one of her usable teams; one assigned to her, in any team."""
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})  # her one usable team: ENG
    fake.tickets["WEB-7"] = _ticket("WEB-7", team="WEB")  # nobody's, in a team not hers
    fake.tickets["WEB-8"] = _ticket("WEB-8", assignee=DANA, team="WEB")  # hers, in WEB
    fake.tickets["ENG-123"] = _ticket()  # nobody's, in ENG
    numbers = {1: "WEB-7", 2: "WEB-8", 3: "ENG-123"}
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(n, linear=f"ticket:{numbers[n]}") for n in numbers], [], TODAY)
    writer.run()
    assert store.linear_link_states(dana.member_id) == {
        _item(1).id: "issue",  # Onthat's own issue instead, in her team
        _item(2).id: "ticket:WEB-8",
        _item(3).id: "ticket:ENG-123",
    }
    assert [v["input"]["teamId"] for _, v in fake.ops("IssueCreate")] == ["team-1"]
    assert [v["issueId"] for _, v in fake.ops("CommentCreate")] == ["i-WEB-8", "i-ENG-123"]
    fake.tickets["ENG-123"]["team"] = {"key": "WEB"}  # moved to WEB, still nobody's
    store.put_items(
        dana, [_item(n, "commit", linear=f"ticket:{numbers[n]}") for n in numbers], [], TODAY
    )
    writer.run()
    assert store.linear_link_states(dana.member_id)[_item(3).id] == "stopped:ENG-123"
    commented = [v["issueId"] for _, v in fake.ops("CommentCreate")]
    assert commented == ["i-WEB-8", "i-ENG-123", "i-WEB-8"]  # WEB-8 is still hers
    assert "i-WEB-7" not in json.dumps(fake.history)  # never written to
    _tickets_kept(fake)


def test_onthat_own_issues_are_left_out_of_both_parts_of_a_members_list():
    """In the query itself, so Onthat's issues (nobody's, and the most recently updated) never
    crowd a member's tickets out of the 50 and 30 it reads; the writer drops any that slip in,
    and the write check reads a ticket's labels for the same rule."""
    fake, queries = FakeLinear(users={"dana@example.com": ["ENG"]}), []

    def spy(body, headers):
        queries.append(json.loads(body)["query"])
        return fake(body, headers)

    client = LinearClient(KEY, transport=spy)
    client.open_tickets("dana@example.com", ["ENG"])
    client.open_tickets("dana@example.com", [])  # no teams: their own issues only
    left_out = 'labels: {every: {name: {neq: "onthat"}}}'  # true of an issue with no labels too
    theirs, unassigned = queries[0].split("unassigned:")
    assert left_out in theirs and left_out in unassigned
    assert queries[1].count(left_out) == 1
    client.ticket("ENG-123")
    assert "labels { nodes { name } }" in queries[2]


def test_a_onthat_issue_a_laptop_stamps_as_a_ticket_is_never_written_to(store):
    """The write check holds to the list's own rule: one of Onthat's issues (here a teammate's,
    nobody's, in the sharer's team) fails it as a closed ticket does, at the first write and
    later."""
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.tickets["ENG-200"] = _ticket("ENG-200", labels=("onthat",))  # Ben's item's issue
    fake.tickets["ENG-123"] = _ticket(assignee=DANA)
    writer = _ticket_writer(store, fake)
    store.put_items(dana, [_item(1)], [], TODAY)
    writer.run()  # item 1 has Onthat's own issue
    numbers = {1: "ENG-200", 2: "ENG-200", 3: "ENG-123"}
    store.put_items(dana, [_item(n, linear=f"ticket:{numbers[n]}") for n in numbers], [], TODAY)
    writer.run()
    assert "i-ENG-200" not in json.dumps(fake.history)  # no comment, move or assignment
    assert fake.ops("IssueUpdate", "RelationCreate") == []  # her own issue is not canceled
    assert [v["issueId"] for _, v in fake.ops("CommentCreate")] == ["i-ENG-123"]
    fake.tickets["ENG-123"]["labels"] = {"nodes": [{"name": "onthat"}]}  # labelled since
    store.put_items(
        dana, [_item(n, "commit", linear=f"ticket:{numbers[n]}") for n in numbers], [], TODAY
    )
    writer.run()
    assert store.linear_link_states(dana.member_id) == {
        _item(1).id: "issue",  # kept
        _item(2).id: "issue",  # opened instead
        _item(3).id: "stopped:ENG-123",
    }
    assert set(store.linear_issue_numbers(dana.member_id)) == {_item(1).id, _item(2).id}
    assert len(fake.ops("CommentCreate")) == 1
    _tickets_kept(fake)


# ---- each of Onthat's own issues keeps its number, for the approval that updates it -----------


def test_issue_writes_ask_linear_for_the_number_in_the_same_call():
    """The fake answers any query, so the queries themselves are checked here: the number
    comes with the issue made and with every rewrite, as Linear's IssuePayload carries it."""
    fake, queries = FakeLinear(), []

    def spy(body, headers):
        queries.append(json.loads(body)["query"])
        return fake(body, headers)

    client = LinearClient(KEY, transport=spy)
    issue, number = client.create_issue("team-1", "s-todo", "label-1", "Cache", "Adds a cache.")
    assert client.update_issue(issue, stateId="s-review") == number == fake.numbers[issue]
    assert client.issue_number(issue) == number
    assert "{ success issue { id identifier } }" in queries[0]
    assert "{ success issue { identifier } }" in queries[1]
    assert "issue(id: $id) { identifier }" in queries[2]


@pytest.mark.parametrize(
    ("issue", "number"),
    [
        ({"identifier": "ENG-12"}, "ENG-12"),
        ({"identifier": "eng-12"}, ""),  # not a number a laptop takes
        ({"identifier": "ENG-12 https://x.example"}, ""),
        ({"identifier": 12}, ""),
        ({}, ""),
        (None, ""),  # an update Linear answered without the issue
    ],
)
def test_only_a_well_formed_number_is_kept(issue, number):
    assert linear._number(issue) == number


def test_an_issue_keeps_the_number_linear_gives_it_and_a_move_renumbers_it(store):
    dana = _device(store, "dana@example.com")
    fake = FakeLinear(users={"dana@example.com": ["MOB"]})
    writer = _writer(store, fake)
    store.put_items(dana, [_item(1)], [], TODAY)
    writer.run()
    (made,) = store.linear_links()
    assert made.number == fake.numbers[made.linear_id] and made.number.startswith("ENG-")
    store.put_items(dana, [_item(1, "commit")], [], TODAY)
    writer.run()  # rewritten where it is: the same number
    assert store.linear_links()[0].number == made.number
    store.put_items(dana, [_item(1, "commit", linear="issue:MOB")], [], TODAY)
    writer.run()  # approved for MOB: moved there, which renumbers it
    (moved,) = store.linear_links()
    assert moved.number == fake.numbers[made.linear_id] and moved.number.startswith("MOB-")


def _written_before_numbers(store, device, numbers: dict[int, str]) -> FakeLinear:
    """Items 1-4 on the board, each with Onthat's own issue as written before the hub kept
    numbers (old-1 ... old-4), unchanged since; Linear has the numbers in `numbers` (by item),
    and none for the others (purged)."""
    store.put_items(device, [_item(n) for n in (1, 2, 3, 4)], [], TODAY)
    for n, row in enumerate(store.linear_rows(), 1):
        sent = linear._hash(linear.linear_text(row))
        store.save_linear_link(row.item.id, device.member_id, f"old-{n}", sent, "plan", "issue:ENG")
    fake = FakeLinear(users={"dana@example.com": ["ENG"]})
    fake.numbers |= {f"old-{n}": number for n, number in numbers.items()}
    return fake


def test_with_tickets_on_the_numbers_of_older_issues_are_looked_up_a_few_a_pass(
    store, monkeypatch, caplog
):
    """Laptops are told numbers only with tickets on, so only then are older issues' looked
    up: at most NUMBERS_PER_PASS a pass. One Linear no longer has is asked once."""
    monkeypatch.setattr(linear, "NUMBERS_PER_PASS", 2)
    dana = _device(store, "dana@example.com")
    fake = _written_before_numbers(store, dana, {1: "ENG-1", 2: "ENG-2", 4: "ENG-4"})
    _writer(store, fake).run()  # tickets off
    assert fake.ops("IssueNumber", "IssueUpdate", "IssueCreate") == []
    writer = _ticket_writer(store, fake)
    asked = []
    for _ in range(4):
        fake.calls.clear()
        writer.run()
        asked.append([v["id"] for _, v in fake.ops("IssueNumber")])
    assert asked == [["old-1", "old-2"], ["old-3", "old-4"], [], []]
    assert fake.ops("IssueUpdate", "IssueCreate") == []  # looked up, never rewritten for it
    numbers = store.linear_issue_numbers(dana.member_id)
    assert numbers == {_item(n).id: f"ENG-{n}" for n in (1, 2, 4)}
    failed = [r.getMessage() for r in caplog.records if r.getMessage().startswith("linear number")]
    assert failed == ["linear number failed (Refused: IssueNumber: graphql error)"]


def test_an_older_issue_that_left_the_board_or_was_rewritten_is_not_looked_up(store):
    dana = _device(store, "dana@example.com")
    fake = _written_before_numbers(store, dana, {1: "ENG-1", 2: "ENG-2", 3: "ENG-3", 4: "ENG-4"})
    store.put_items(dana, [_item(1), _item(2, "commit"), _item(3)], [], TODAY)  # 4 left
    _ticket_writer(store, fake).run()
    assert [v["id"] for _, v in fake.ops("IssueNumber")] == ["old-1", "old-3"]
    assert [v["id"] for _, v in fake.ops("IssueUpdate")] == ["old-4", "old-2"]  # closed; rewritten
    numbers = store.linear_issue_numbers(dana.member_id)
    assert numbers == {_item(n).id: f"ENG-{n}" for n in (1, 2, 3)}
