import io
import json
import socket
import ssl
import urllib.error
from datetime import UTC, datetime

import pytest
from builders import c_user, write_jsonl
from hubtest import wire

from onthat import hubcli, settings
from onthat import hubclient as hc
from onthat.cli import main
from onthat.hubclient import HubLocal, load_hub, load_shares, record_share, save_hub

SID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SID_B = "bbbbbbbb-0000-0000-0000-000000000002"
CODE = "ontj_" + "a" * 32
OLD = HubLocal("http://localhost:8787", "ont_test", "machine 1", "Dana")
HOST = "http://localhost:9999"
SYNC_FILES = (hc.TEAM_FILE, hc.STATE_FILE, hc.STAMP_FILE, hc.LINKS_TOLD_FILE)
LOCAL_FILES = (hc.HUB_FILE, hc.ITEMS_FILE, *SYNC_FILES)
FIELDS = {"headline": "Cache thumbnails", "details": "", "project": "Mobile app"}
SHARE = ["hub", "share", "--session", SID_A, "--headline", "Cache thumbnails in the grid"]
SHARE += ["--details", "Proposed details.", "--project", "Mobile app"]


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    save_hub(tmp_path, OLD)
    now = datetime.now(UTC)  # the CLI reads the real clock: "today" means today
    for sid in (SID_A, SID_B):
        path = tmp_path / ".claude" / "projects" / "-work-demo-app" / f"{sid}.jsonl"
        write_jsonl(path, [c_user("Cache the grid thumbnails", now, sessionId=sid)], now)
    return tmp_path


@pytest.fixture
def syncs(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "onthat.hubcli.sync",
        lambda home, now: calls.append(home) or {"pushed": True, "pulled": True, "error": None},
    )
    return calls


def _answers(monkeypatch, *answers: str) -> list[str]:
    """Type `answers` at the prompts, in order; returns the prompts shown."""
    monkeypatch.setattr("sys.stdin", Tty())
    typed, prompts = iter(answers), []
    monkeypatch.setattr("builtins.input", lambda prompt="": prompts.append(prompt) or next(typed))
    return prompts


def _record(home, session_id: str, update_id: str | None = None):
    share, _ = record_share(
        home, **FIELDS, session_id=session_id, update_id=update_id, now=datetime.now(UTC)
    )
    for rel in SYNC_FILES:
        (home / rel).write_text("{}")
    return share


class FakeHub:
    """The hub's join and leave routes; records (hub url, method, path, Authorization)."""

    def __init__(self):
        self.calls = []
        self.join_body = None
        self.join_reply = (200, {"token": "ont_new_token", "name": "Dana"})
        self.put_reply = (200, {"accepted": 0, "rejected": []})
        self.leave_reply = (200, {})  # or an exception to raise
        self.on_leave = lambda: None

    def transport(self, url):
        def send(method, path, body, headers):
            self.calls.append((url, method, path, headers.get("Authorization")))
            if method == "PUT":  # leave (and join, for the old device) unshares everything first
                self.pushed, reply = body, self.put_reply
            elif method == "DELETE":
                self.on_leave()
                reply = self.leave_reply
            else:
                self.join_body, reply = body, self.join_reply
            if isinstance(reply, Exception):
                raise reply
            return reply[0], reply[1], {}

        return send


@pytest.fixture
def fake_hub(monkeypatch):
    hub, real = FakeHub(), hubcli.urllib_transport  # the real one still checks the URL
    monkeypatch.setattr(
        "onthat.hubcli.urllib_transport", lambda url, timeout=5.0: real(url) and hub.transport(url)
    )
    return hub


@pytest.mark.parametrize("answers", [None, ("n",), ("no",)])
def test_share_needs_a_terminal_and_sends_nothing_on_a_no(home, syncs, monkeypatch, answers):
    if answers is None:
        monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
        monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    else:
        _answers(monkeypatch, *answers)
    assert main(SHARE) == (2 if answers is None else 0)
    assert load_shares(home) == ({}, []) and syncs == []


@pytest.mark.parametrize(
    ("answers", "sent"),
    [
        (("",), ("Cache thumbnails in the grid", "Proposed details.", "Mobile app")),  # Enter
        (("y",), ("Cache thumbnails in the grid", "Proposed details.", "Mobile app")),
        # e: each field once (Enter keeps it, - clears it), then it sends
        (("e", "New headline", "-", "", ""), ("New headline", "", "Mobile app")),
        (("e", "-", "", "", ""), None),  # an empty headline is refused
    ],
)
def test_share_shows_the_whole_proposal_then_one_answer_sends_it(
    home, syncs, monkeypatch, capsys, answers, sent
):
    prompts = _answers(monkeypatch, *answers)
    assert main(SHARE) == (0 if sent else 1)
    assert prompts[0] == "Send? [Y/n/e] " and len(prompts) == len(answers)
    shown = capsys.readouterr().out
    assert all(text in shown for text in ("Cache thumbnails in the grid", "Proposed details."))
    shares = [(s.headline, s.details, s.project) for s in load_shares(home)[0].values()]
    assert shares == ([sent] if sent else []) and syncs == ([home] if sent else [])


def test_share_update_replaces_only_your_item_of_the_same_session(home, syncs, monkeypatch):
    mine, other = _record(home, SID_A), _record(home, SID_B)
    _answers(monkeypatch, "", "", "")
    assert main([*SHARE, "--update", other.id]) == 1
    assert main([*SHARE, "--update", "0123456789abcdef"]) == 1
    for uid in (other.id, "0123456789abcdef"):  # record_share checks again, under the lock
        assert _record(home, SID_A, uid) is None
    assert main([*SHARE, "--update", mine.id]) == 0
    shares = load_shares(home)[0]
    assert {i: (s.headline, s.session_id) for i, s in shares.items()} == {
        mine.id: ("Cache thumbnails in the grid", SID_A),
        other.id: ("Cache thumbnails", SID_B),
    }


def test_share_takes_a_pack_and_an_update_keeps_it_unless_cleared(home, syncs, monkeypatch):
    pack = "Chose an LRU cache. Touched the asset grid."
    _answers(monkeypatch, "")
    assert main([*SHARE, "--learned", pack]) == 0
    (share,) = load_shares(home)[0].values()
    assert share.pack == pack
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", share.id]) == 0  # proposed without a pack: it is kept
    assert load_shares(home)[0][share.id].pack == pack
    _answers(monkeypatch, "e", "", "", "-", "")
    assert main([*SHARE, "--update", share.id]) == 0
    assert load_shares(home)[0][share.id].pack == ""


def test_share_last_starts_from_the_saved_proposal_and_flags_override_it(home, syncs, monkeypatch):
    mine = _record(home, SID_A)
    _answers(monkeypatch)
    assert main(["hub", "share", "--last"]) == 1  # nothing saved yet
    saved = {"session_id": SID_A, "update_id": mine.id, "headline": "Cache grid thumbnails"}
    saved |= {"details": "", "pack": "Chose an LRU cache.", "project": "Grid", "related_to": ""}
    hc.save_proposal(home, saved)
    _answers(monkeypatch, "n")
    assert main(["hub", "share", "--last"]) == 0 and load_shares(home)[0][mine.id] == mine
    _answers(monkeypatch, "")
    assert main(["hub", "share", "--last", "--project", "Mobile app"]) == 0
    share = load_shares(home)[0][mine.id]
    sent = ("Cache grid thumbnails", "Chose an LRU cache.", "Mobile app", SID_A)
    assert (share.headline, share.pack, share.project, share.session_id) == sent
    assert main(["hub", "share", "--last"]) == 1  # shared: the saved proposal is gone


def test_unshare_takes_back_exactly_the_item_numbered_in_status(home, syncs, capsys):
    now = datetime.now(UTC)
    for sid, headline in ((SID_A, "Zoom the grid"), (SID_B, "Cache thumbnails")):
        fields = {"headline": headline, "details": "", "project": "Mobile app"}
        record_share(home, **fields, session_id=sid, update_id=None, now=now)
    assert main(["hub", "status"]) == 0
    out = capsys.readouterr().out
    assert out.index("1. Cache thumbnails") < out.index("2. Zoom the grid")
    assert main(["hub", "unshare", "3"]) == hubcli.EXIT_USAGE
    assert main(["hub", "unshare", "2"]) == 0
    assert [s.headline for s in load_shares(home)[0].values()] == ["Cache thumbnails"]
    assert main(["hub", "unshare", "--all"]) == 0 and load_shares(home)[0] == {}


def test_join_leaves_the_old_device_first_with_its_old_token(home, syncs, fake_hub):
    share = _record(home, SID_A)
    seen = []
    fake_hub.on_leave = lambda: seen.append(load_hub(home))
    assert main(["hub", "join", "https://hub.example/", CODE, "--label", "laptop"]) == 0
    assert fake_hub.calls == [
        ("https://hub.example/", "POST", "/v1/join", None),
        (OLD.url, "PUT", "/v1/items", "Bearer ont_test"),  # as leave: kept packs go too
        (OLD.url, "DELETE", "/v1/device", "Bearer ont_test"),
    ]
    assert (fake_hub.pushed["items"], fake_hub.pushed["unshared"]) == ([], [share.id])
    assert fake_hub.join_body == {"code": CODE, "label": "laptop"} and seen == [OLD]
    assert load_hub(home) == HubLocal("https://hub.example", "ont_new_token", "laptop", "Dana")
    assert not any((home / rel).exists() for rel in LOCAL_FILES[1:])
    assert syncs == [home]


@pytest.mark.parametrize(
    ("put", "url", "carried"),
    [
        ((200, {"accepted": 0, "rejected": []}), OLD.url, False),  # the old token took them
        ((401, {"error": "unauthorized"}), OLD.url, True),  # removed: the new device takes them
        ((401, {"error": "unauthorized"}), HOST, False),  # another hub has no packs of yours
    ],
)
def test_rejoining_still_takes_back_the_old_devices_packs(home, syncs, fake_hub, put, url, carried):
    gone, kept = _record(home, SID_A), _record(home, SID_B)
    hc.record_unshare(home, [gone.id])  # its unshare never reached the hub
    fake_hub.put_reply = fake_hub.leave_reply = put
    assert main(["hub", "join", url, CODE]) == 0
    assert fake_hub.pushed == {"schema": hc.SCHEMA, "items": [], "unshared": [gone.id, kept.id]}
    assert load_shares(home) == ({}, [gone.id, kept.id] if carried else [])
    assert (home / hc.ITEMS_FILE).exists() == carried and load_hub(home).token == "ont_new_token"


@pytest.mark.parametrize(
    ("url", "code", "reply", "calls"),
    [
        ("http://hub.example", CODE, None, []),
        (HOST, "not-a-code", None, []),
        (
            HOST,
            CODE,
            (200, {"token": "someone_elses", "name": "Dana"}),
            ["POST"],
        ),
        (HOST, CODE, (410, {"error": "gone"}), ["POST"]),
    ],
)
def test_a_refused_join_changes_nothing(home, syncs, fake_hub, url, code, reply, calls):
    _record(home, SID_A)
    fake_hub.join_reply = reply
    assert main(["hub", "join", url, code]) in (1, 2)
    assert [c[1] for c in fake_hub.calls] == calls
    assert load_hub(home) == OLD and load_shares(home)[0] and syncs == []


def _untrusted():
    err = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] secret-ish detail")
    err.verify_message = "self-signed certificate in certificate chain"
    return err


@pytest.mark.parametrize(
    ("reason", "said"),
    [
        (_untrusted(), "certificate is not trusted on this laptop (self-signed certificate in"),
        (socket.gaierror(8, "secret-ish detail"), "could not look up the hub's address"),
        (TimeoutError("secret-ish detail"), "timed out"),
        (ConnectionRefusedError(61, "secret-ish detail"), "refused"),
        ("secret-ish detail", ""),  # an unknown reason: the type only
    ],
)
def test_an_unreached_hub_says_why_in_fixed_words(home, syncs, fake_hub, capsys, reason, said):
    fake_hub.join_reply = urllib.error.URLError(reason)
    assert main(["hub", "join", HOST, CODE]) == 1
    err = capsys.readouterr().err
    assert "onthat hub join: failed (URLError" in err and said in err
    assert "secret-ish" not in err
    assert ("system keychain" in err) == isinstance(reason, ssl.SSLCertVerificationError)


@pytest.mark.parametrize(
    ("put", "reply", "forgets"),
    [
        (200, (200, {}), True),
        (200, (401, {"error": "unauthorized"}), True),
        (200, (500, {}), False),
        (200, urllib.error.URLError("unreachable"), False),
        (401, None, True),  # already removed there: no DELETE
        (500, None, False),  # the unshares wait for a re-run
    ],
)
def test_leave_revokes_the_token_before_forgetting_local_state(home, fake_hub, put, reply, forgets):
    share = _record(home, SID_A)
    fake_hub.put_reply, fake_hub.leave_reply = (put, {"accepted": 0, "rejected": []}), reply
    assert main(["hub", "leave"]) == (0 if forgets else 1)
    calls = [("PUT", "/v1/items")] + [("DELETE", "/v1/device")] * (reply is not None)
    assert [c[1:3] for c in fake_hub.calls] == calls
    assert (fake_hub.pushed["items"], fake_hub.pushed["unshared"]) == ([], [share.id])
    assert [(home / rel).exists() for rel in LOCAL_FILES] == [not forgets] * len(LOCAL_FILES)
    assert load_shares(home)[1] == ([share.id] if put == 500 else [])


@pytest.mark.parametrize(("tell", "kept"), [("", "d" * 16), ("n", "")])
def test_share_links_a_teammates_item_only_when_confirmed(home, syncs, monkeypatch, tell, kept):
    items = [wire("d" * 16, who="Max", mine=False)]  # an own or unknown id: test_share_dialog
    (home / hc.TEAM_FILE).write_text(
        json.dumps({"as_of": datetime.now(UTC).isoformat(), "items": items})
    )
    _answers(monkeypatch, tell, "")
    assert main([*SHARE, "--related-to", "d" * 16]) == 0
    assert [s.related_to for s in load_shares(home)[0].values()] == [kept]
    (share,) = load_shares(home)[0].values()
    _answers(monkeypatch, "", "")  # an update whose id is dropped keeps the link
    assert main([*SHARE, "--update", share.id, "--related-to", "e" * 16]) == 0
    assert [s.related_to for s in load_shares(home)[0].values()] == [kept]


AUTO_ON = ["settings", "share", "auto", "--repos", "Acme/*", "Acme/web"]


def test_auto_share_needs_a_terminal_and_a_yes_and_ask_works_anywhere(home, monkeypatch, capsys):
    (home / settings.SETTINGS_FILE).write_text("not json")
    assert settings.load_settings(home) == settings.Settings("ask", ())  # the default
    monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))  # not a terminal
    assert main(AUTO_ON) == hubcli.EXIT_USAGE
    _answers(monkeypatch, "y")
    assert main(AUTO_ON) == 1 and settings.load_settings(home).share == "ask"
    _answers(monkeypatch, "yes")
    assert main(AUTO_ON) == 0
    assert settings.load_settings(home) == settings.Settings("auto", ("Acme/*", "Acme/web"))
    capsys.readouterr()
    assert main(["hub", "status"]) == 0
    assert "Sharing: automatic for Acme/*, Acme/web" in capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert main(["settings", "share", "ask"]) == 0 and settings.load_settings(home).share == "ask"
    (home / settings.OFF_FILE).touch()
    assert main(["hub", "status"]) == 0
    out = capsys.readouterr().out
    assert "Sharing: ask" in out and "Sharing is off" in out


def test_notifications_are_off_until_turned_on_and_sharing_settings_keep_them(
    home, monkeypatch, capsys
):
    path = home / settings.SETTINGS_FILE
    assert settings.load_settings(home).notify is False  # the default
    monkeypatch.setattr("sys.stdin", io.StringIO())  # no terminal or yes needed
    assert main(["settings", "notify", "on"]) == 0 and settings.load_settings(home).notify
    _answers(monkeypatch, "yes")
    assert main(AUTO_ON) == 0
    assert settings.load_settings(home) == settings.Settings(
        "auto", ("Acme/*", "Acme/web"), (), True
    )
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert main(["settings", "share", "ask"]) == 0 and settings.load_settings(home).notify
    assert (
        main(["settings", "never-share", "Acme/old"]) == 0 and settings.load_settings(home).notify
    )
    capsys.readouterr()
    assert main(["hub", "status"]) == 0
    assert "Notifications: on" in capsys.readouterr().out
    assert main(["settings", "notify", "off"]) == 0
    assert settings.load_settings(home) == settings.Settings(never_repos=("Acme/old",))
    capsys.readouterr()
    assert main(["hub", "status"]) == 0 and "Notifications" not in capsys.readouterr().out
    for value in ("on", 1, "true", None):  # only true turns them on
        path.write_text(json.dumps({"share": "ask", "auto_repos": [], "notify": value}))
        assert settings.load_settings(home).notify is False
    path.write_text(json.dumps({"share": "nope", "notify": True}))  # malformed: sharing asks
    assert settings.load_settings(home) == settings.Settings(notify=True)


def test_never_share_adds_and_removes_patterns_shows_both_lists_and_holds_a_share_back(
    home, syncs, monkeypatch, capsys
):
    path = home / settings.SETTINGS_FILE
    path.write_text(json.dumps({"share": "auto", "auto_repos": ["Acme/*"]}))  # from before
    assert settings.load_settings(home) == settings.Settings("auto", ("Acme/*",))
    monkeypatch.setattr("sys.stdin", io.StringIO())  # no terminal or yes: it only holds back
    assert main(["settings", "never-share", "Acme/secret-*", "Acme/old", "acme/OLD"]) == 0
    for bad in ("Acme", "Acme/a/b", "Acme/\x1b[2J", "Acme/" + "a" * 101):
        assert main(["settings", "never-share", "Acme/web", bad]) == hubcli.EXIT_USAGE
    assert main(["settings", "never-share", "--remove", "ACME/old"]) == 0
    never = ("Acme/secret-*",)
    assert settings.load_settings(home) == settings.Settings("auto", ("Acme/*",), never)
    raw = json.loads(path.read_text())
    path.write_text(json.dumps(raw | {"never_repos": [*never, 7]}))  # malformed: auto goes off
    assert settings.load_settings(home) == settings.Settings(never_repos=never)
    team = {"as_of": datetime.now(UTC).isoformat(), "never_share": ["Acme/private-*", "x\n"]}
    (home / hc.TEAM_FILE).write_text(json.dumps(team))
    capsys.readouterr()
    assert main(["hub", "status"]) == 0
    shown = "Never shared: Acme/secret-* (this laptop); Acme/private-* (the hub)."
    assert shown in capsys.readouterr().out
    repo = home / "secret"
    (repo / ".git").mkdir(parents=True)
    rec = c_user("Rotate the keys", datetime.now(UTC), sessionId=SID_A, cwd=str(repo))
    write_jsonl(home / ".claude" / "projects" / "-work-demo-app" / f"{SID_A}.jsonl", [rec])
    monkeypatch.setattr("onthat.repo.remote_name", lambda root: "acme/Private-keys")
    prompts = _answers(monkeypatch, "")
    assert main(SHARE) == 1 and prompts == [] and load_shares(home) == ({}, []) and syncs == []
    assert "never shared with Onthat" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answer", "sent"), [("", False), ("nope", False), ("x", False), ("y", True)]
)
def test_share_last_of_personal_work_defaults_to_dont_send(
    home, syncs, monkeypatch, capsys, answer, sent
):
    saved = {"session_id": SID_A, "headline": "Book a dentist visit", "project": "Errands"}
    hc.save_proposal(home, saved | {"personal": "yes"})
    prompts = _answers(monkeypatch, answer)
    assert main(["hub", "share", "--last"]) == 0
    assert prompts == ["Send? [y/N/e] "] and "This looks personal" in capsys.readouterr().out
    assert len(load_shares(home)[0]) == sent


def test_share_refuses_while_sharing_is_off(home, syncs, monkeypatch):
    (home / settings.OFF_FILE).touch()
    _answers(monkeypatch, "")
    assert main(SHARE) == 1 and load_shares(home) == ({}, []) and syncs == []


def test_share_names_the_linear_team_it_also_goes_to(home, syncs, monkeypatch, capsys):
    now = datetime.now(UTC)
    path = home / ".claude" / "projects" / "-work-demo-app" / f"{SID_A}.jsonl"
    rec = c_user("Cache the grid", now, sessionId=SID_A, gitBranch="sprint-3/eng-42-grid")
    write_jsonl(path, [rec], now)
    policy = {"mode": "hub+linear", "team": "ENG", "ticket_prefixes": []}
    (home / hc.TEAM_FILE).write_text(json.dumps({"as_of": now.isoformat(), "record": policy}))
    monkeypatch.setattr("sys.stdin", Tty())

    def answer(prompt: str = "") -> str:  # a sync brings another team while the prompt waits
        moved = {"mode": "hub+linear", "team": "MOB"}
        (home / hc.TEAM_FILE).write_text(json.dumps({"as_of": now.isoformat(), "record": moved}))
        return ""

    monkeypatch.setattr("builtins.input", answer)
    assert main(SHARE) == 0
    assert "Linear: opens a new issue in ENG for this work." in capsys.readouterr().out
    # the item carries the destination its approval named; the hub writes only that one
    assert [s.linear for s in load_shares(home)[0].values()] == ["issue:ENG"]


def test_a_terminal_update_keeps_the_items_ticket_and_a_new_share_takes_the_team(
    home, syncs, monkeypatch
):
    """The terminal offers no ticket: an update of an item on one keeps it (and the tickets
    turned down for it), never Onthat's own issue; anything else carries the line it showed."""
    now = datetime.now(UTC)
    policy = {"mode": "hub+linear", "team": "ENG", "ticket_prefixes": []}
    (home / hc.TEAM_FILE).write_text(json.dumps({"as_of": now.isoformat(), "record": policy}))
    linked, _ = record_share(
        home, **FIELDS, session_id=SID_A, update_id=None, now=now, linear="ticket:ENG-123",
        declined=["ENG-9"],
    )  # fmt: skip
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", linked.id]) == 0
    share = load_shares(home)[0][linked.id]
    assert (share.headline, share.linear, share.declined) == (
        "Cache thumbnails in the grid",
        "ticket:ENG-123",
        ("ENG-9",),
    )
    _answers(monkeypatch, "")
    assert main([*SHARE, "--session", SID_B]) == 0  # a new item: today's default
    (new,) = [s for s in load_shares(home)[0].values() if s.session_id == SID_B]
    assert (new.linear, new.declined) == ("issue:ENG", ())

    def answer(prompt: str = "") -> str:  # a sync brings another team while the prompt waits
        moved = {"mode": "hub+linear", "team": "MOB"}
        (home / hc.TEAM_FILE).write_text(json.dumps({"as_of": now.isoformat(), "record": moved}))
        return ""

    monkeypatch.setattr("builtins.input", answer)
    assert main([*SHARE, "--session", SID_B, "--update", new.id]) == 0
    assert load_shares(home)[0][new.id].linear == "issue:ENG"  # the team its line named


def test_status_shows_a_project_once_whatever_case_its_items_use(home, syncs, capsys):
    now = datetime.now(UTC)
    for sid, headline, project in ((SID_A, "Zoom the grid", "Mobile app"),
                                   (SID_B, "Cache thumbnails", "MOBILE APP")):  # fmt: skip
        fields = {"headline": headline, "details": "", "project": project}
        record_share(home, **fields, session_id=sid, update_id=None, now=now)
    assert main(["hub", "status"]) == 0
    out = capsys.readouterr().out
    assert out.lower().count("mobile app") == 1  # one heading, both items under it
    assert out.index("1. Cache thumbnails") < out.index("2. Zoom the grid")


def test_auto_update_is_on_until_turned_off_and_status_says_where_it_stands(
    home, monkeypatch, capsys
):
    from onthat import update

    url = "ssh://git@github.com/Acme/onthat.git"
    monkeypatch.setattr(update, "installed", lambda: (url, "a" * 40))
    (home / ".onthat" / "team.json").write_text(json.dumps({"onthat_commit": "b" * 40}))
    assert main(["hub", "status"]) == 0
    out = capsys.readouterr().out
    assert "Updates: automatic. This laptop runs aaaaaaa, the hub bbbbbbb." in out
    monkeypatch.setattr("sys.stdin", io.StringIO())  # no terminal or yes needed
    assert main(["settings", "update", "off"]) == 0 and not update.auto_update_on(home)
    capsys.readouterr()
    assert main(["hub", "status"]) == 0 and "Updates: off" in capsys.readouterr().out
    assert main(["settings", "update", "on"]) == 0 and update.auto_update_on(home)
    last = {"target": "b" * 40, "result": "no_uv", "last_attempt": "2026-10-26T09:00:00"}
    (home / update.UPDATE_FILE).write_text(json.dumps(last))
    capsys.readouterr()
    assert main(["hub", "status"]) == 0
    assert "Last update to bbbbbbb (2026-10-26): uv not found." in capsys.readouterr().out
    monkeypatch.setattr(update, "installed", lambda: None)
    assert main(["hub", "status"]) == 0
    assert "Updates: not automatic for this install" in capsys.readouterr().out


def test_a_background_sync_ends_with_the_update_check_with_this_install_s_onthat(home, monkeypatch):
    order = []
    monkeypatch.setattr(hubcli, "sync", lambda home, now: order.append("sync"))
    monkeypatch.setattr(
        hubcli, "maybe_update", lambda home, now, onthat_bin: order.append(("update", onthat_bin))
    )
    assert main(["hub", "sync", "--background"]) == 0
    assert order == ["sync", ("update", hubcli.Path(hubcli.sys.executable).with_name("onthat"))]


GRID = {"plan": "", "commit": "In Progress", "pr": "In Review"}
ON_ENG = {"mode": "hub+linear", "team": "ENG", "ticket_prefixes": []}
WITH_TICKETS = ON_ENG | {
    "tickets": [{"number": "ENG-123", "title": "Grid is slow", "status": "Todo", "moves": GRID}],
    "workspace": "acme",
}


@pytest.mark.parametrize(
    ("state", "says"),
    [
        ("ticket:ENG-123", 'Linear: stays on ENG-123 "Grid is slow"; no new comment until'),
        ("stopped:ENG-123", "Linear: ENG-123 is closed or no longer yours: nothing more goes"),
        (None, None),  # tickets off: no links, and the hub writes nothing for the item then
    ],
)
def test_a_terminal_update_of_an_item_on_a_ticket_says_what_linear_gets(
    home, syncs, monkeypatch, capsys, state, says
):
    now = datetime.now(UTC)
    on_ticket, _ = record_share(
        home, **FIELDS, session_id=SID_A, update_id=None, now=now, linear="ticket:ENG-123"
    )
    other = FIELDS | {"headline": "Cache thumbnails on disk"}  # same text: same item (_twin)
    on_issue, _ = record_share(
        home, **other, session_id=SID_A, update_id=None, now=now, linear="issue:ENG"
    )
    record = ON_ENG if state is None else WITH_TICKETS | {"links": {on_ticket.id: state}}
    pulled = {"as_of": now.isoformat(), "record": record}
    pulled["link_stamps"] = {on_ticket.id: "ticket:ENG-123"}  # the stamp the hub held
    (home / hc.TEAM_FILE).write_text(json.dumps(pulled))
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", on_ticket.id]) == 0
    out = capsys.readouterr().out
    assert "new issue" not in out and "Onthat's own issue in" not in out
    if says is None:
        assert "Linear" not in out
    else:
        assert says in out
    assert load_shares(home)[0][on_ticket.id].linear == "ticket:ENG-123"
    _answers(monkeypatch, "")  # an update of an item on its own issue says it updates that
    assert main([*SHARE, "--update", on_issue.id]) == 0
    assert "Linear: updates Onthat's own issue in ENG for this work." in capsys.readouterr().out


def test_a_terminal_update_of_an_item_on_its_own_issue_names_that_issue(
    home, syncs, monkeypatch, capsys
):
    now = datetime.now(UTC)
    item, _ = record_share(
        home, **FIELDS, session_id=SID_A, update_id=None, now=now, linear="issue:ENG"
    )
    record = WITH_TICKETS | {"links": {item.id: "issue"}, "issues": {item.id: "ENG-12"}}
    pulled = {"as_of": now.isoformat(), "record": record, "link_stamps": {item.id: "issue:ENG"}}
    (home / hc.TEAM_FILE).write_text(json.dumps(pulled))
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", item.id]) == 0
    out = capsys.readouterr().out
    assert (
        "Linear: updates ENG-12, Onthat's own issue for this work.\n"
        "  https://linear.app/acme/issue/ENG-12\n"
    ) in out
    assert "new issue" not in out and "Onthat's own issue in" not in out
    assert load_shares(home)[0][item.id].linear == "issue:ENG"


def test_a_terminal_update_soon_after_a_share_names_the_issue_the_hub_opened_since(
    home, syncs, monkeypatch, capsys
):
    """The last pull is from before the hub opened the item's issue: one read brings its number,
    none is made when the hub sends no numbers, and a failed one says only what it updates."""
    now = datetime.now(UTC)
    item, _ = record_share(
        home, **FIELDS, session_id=SID_A, update_id=None, now=now, linear="issue:ENG"
    )
    record = WITH_TICKETS | {"links": {item.id: "issue"}, "issues": {}}  # not numbered yet
    team = {"as_of": now.isoformat(), "link_stamps": {item.id: "issue:ENG"}}
    (home / hc.TEAM_FILE).write_text(json.dumps(team | {"record": record}))
    pulls = []

    def numbered(*args):
        pulls.append(1)
        told = record | {"issues": {item.id: "ENG-12"}}
        (home / hc.TEAM_FILE).write_text(json.dumps(team | {"record": told}))

    monkeypatch.setattr("onthat.hubclient.pull", numbered)
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", item.id]) == 0
    assert "Linear: updates ENG-12, Onthat's own issue for this work." in capsys.readouterr().out
    assert pulls == [1]

    def unreachable(*args):
        raise hc.HubError(503, "unavailable")

    monkeypatch.setattr("onthat.hubclient.pull", unreachable)
    (home / hc.TEAM_FILE).write_text(json.dumps(team | {"record": record}))
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", item.id]) == 0
    assert "Linear: updates Onthat's own issue in ENG for this work." in capsys.readouterr().out


def test_a_terminal_update_names_the_ticket_just_picked_until_the_hub_has_written_it(
    home, syncs, monkeypatch, capsys
):
    """The last pull said Onthat's own issue, for the approval before the item's ticket was
    picked: that says nothing of the ticket, so the terminal names it."""
    now = datetime.now(UTC)
    item, _ = record_share(
        home, **FIELDS, session_id=SID_A, update_id=None, now=now, linear="ticket:ENG-123"
    )
    pulled = {"as_of": now.isoformat(), "record": WITH_TICKETS | {"links": {item.id: "issue"}}}
    pulled["link_stamps"] = {item.id: "issue:ENG"}  # the stamp the hub held at that pull
    (home / hc.TEAM_FILE).write_text(json.dumps(pulled))
    _answers(monkeypatch, "")
    assert main([*SHARE, "--update", item.id]) == 0
    out = capsys.readouterr().out
    assert 'Linear: updates ENG-123 "Grid is slow", adds this as a comment' in out
    assert "new issue" not in out and "Onthat's own issue in" not in out
    assert load_shares(home)[0][item.id].linear == "ticket:ENG-123"
