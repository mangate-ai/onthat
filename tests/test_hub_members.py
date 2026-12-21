import argparse
import os
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from onthat.cli import main
from onthat.hub import members
from onthat.hub.api import build_api_app
from onthat.hub.config import HubConfig
from onthat.hub.store import Store
from onthat.shared import Item

BARE = 'api_url = "https://hub-api.example.com"\n'  # a shared database, without web pages


@pytest.fixture
def hub(tmp_path):
    """Runs `onthat hub …` against a config; the hub has started once, so its database exists."""
    (tmp_path / "hub.toml").write_text(f'db_path = "{tmp_path / "hub.db"}"\n' + BARE)
    store = Store(tmp_path / "hub.db")

    def run(*args: str) -> int:
        return main(["hub", *args, "--config", str(tmp_path / "hub.toml")])

    run.store, run.dir = store, tmp_path
    return run


def _join(hub, code: str, *, at: datetime | None = None):
    cfg = HubConfig(db_path=hub.dir / "hub.db")
    app = build_api_app(hub.store, cfg, clock=lambda: at or datetime.now(UTC))
    return TestClient(app).post("/v1/join", json={"code": code, "label": "machine 1"})


def _command(out: str) -> list[str]:
    (line,) = [ln for ln in out.splitlines() if "onthat hub join" in ln]
    return line.split()


def test_an_invite_is_a_command_that_joins_one_laptop_once_without_web_pages(hub, capsys):
    assert hub("invite", "Dana.Levi@example.com") == 0
    command = _command(capsys.readouterr().out)
    assert command[:5] == ["uv", "tool", "install", "--force", HubConfig.install_source]
    assert command[5:9] == ["&&", "onthat", "install-agent", "--yes"]
    assert command[-2] == "https://hub-api.example.com"
    member = hub.store.member_by_email("dana.levi@example.com")
    assert member.name == "dana.levi" and not member.read_only
    joined = _join(hub, command[-1])
    assert joined.status_code == 200 and joined.json()["name"] == "dana.levi"
    assert _join(hub, command[-1]).status_code == 410  # spent


def test_a_hub_on_this_machine_gives_only_the_join(hub, capsys):
    config = hub.dir / "hub.toml"
    config.write_text(config.read_text().replace(BARE, 'api_url = "http://127.0.0.1:8787"\n'))
    hub("invite", "dana@example.com")
    out = capsys.readouterr().out
    assert "uv tool install" not in out  # it would replace the hub's own install
    assert _command(out)[:4] == ["onthat", "hub", "join", "http://127.0.0.1:8787"]


def test_an_invite_lasts_a_day_unlike_the_web_pages_code(hub, capsys):
    now = datetime.now(UTC)
    hub("invite", "dana@example.com", "--name", "Dana")
    code = _command(capsys.readouterr().out)[-1]
    assert _join(hub, code, at=now + timedelta(hours=25)).status_code == 410
    assert _join(hub, code, at=now + timedelta(hours=23)).status_code == 200
    page = hub.store.create_join_code(hub.store.member_by_email("dana@example.com").id, now)
    assert _join(hub, page, at=now + timedelta(minutes=16)).status_code == 410


def test_inviting_a_member_again_adds_a_laptop_and_says_what_a_rejoin_does(hub, capsys):
    hub("invite", "dana@example.com", "--name", "Dana")
    _join(hub, _command(capsys.readouterr().out)[-1])
    assert hub("invite", "DANA@example.com", "--name", "Someone Else") == 0
    out = capsys.readouterr().out
    assert "Dana is a member already" in out and "take back what that laptop shared" in out
    _join(hub, _command(out)[-1])
    [dana] = hub.store.members()
    assert dana.name == "Dana" and len(hub.store.devices(dana.id)) == 2


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (["not-an-email"], "that is not an email address"),
        (["dana@example.com; rm -rf"], "that is not an email address"),
        (["dana@example.com", "--name", "<b>"], "a name is letters"),
        (["dana@other.example"], "this hub takes only addresses at example.com"),
    ],
)
def test_a_bad_invite_adds_nobody(hub, capsys, args, why):
    with (hub.dir / "hub.toml").open("a") as f:
        f.write('domain = "example.com"\n')
    assert hub("invite", *args) == 2
    said = capsys.readouterr()
    assert why in said.err and said.out == "" and hub.store.members() == []


def test_a_read_only_member_is_not_turned_into_a_laptop_member(hub, capsys):
    hub.store.add_member("pat@example.com", "Pat", read_only=True, today=datetime.now(UTC).date())
    assert hub("invite", "pat@example.com") == 2
    assert "Pat joined read only" in capsys.readouterr().err


def test_members_lists_people_and_remove_deletes_everything_of_one(hub, capsys, monkeypatch):
    assert hub("members") == 0 and "No members yet" in capsys.readouterr().out
    today = datetime.now(UTC).date()
    hub("invite", "dana@example.com", "--name", "Dana")
    code = _command(capsys.readouterr().out)[-1]
    token = _join(hub, code).json()["token"]
    item = Item("a" * 16, "Cache thumbnails", "", "Android app", None, today.isoformat())
    hub.store.put_items(hub.store.device_for_token(token, today), [item], [], today)
    hub("members")
    assert capsys.readouterr().out == "Dana <dana@example.com>  laptops: 1, shared items: 1\n"

    assert hub("remove", "ben@example.com") == 2 and hub("remove", "dana@example.com") == 2
    assert "add --yes" in capsys.readouterr().err  # no terminal here to ask in
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert hub("remove", "dana@example.com") == 1 and hub.store.members() != []
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    assert hub("remove", "Dana@example.com") == 0
    assert hub.store.members() == [] and hub.store.team_items() == []
    assert hub.store.device_for_token(token, today) is None


def test_the_commands_refuse_a_bad_config_a_missing_database_and_another_users(
    hub, capsys, monkeypatch
):
    owner = os.geteuid()
    monkeypatch.setattr(members.os, "geteuid", lambda: owner + 1)
    assert hub("members") == 2 and "sudo -u " in capsys.readouterr().err
    monkeypatch.undo()
    config = hub.dir / "hub.toml"
    config.write_text(f'db_path = "{hub.dir / "other.db"}"\n' + BARE)
    assert hub("invite", "dana@example.com") == 2
    assert "start the hub once first" in capsys.readouterr().err
    assert not (hub.dir / "other.db").exists()
    config.write_text(f'db_path = "{hub.dir / "hub.db"}"\n')
    assert hub("members") == 2
    assert "missing hub config key: api_url" in capsys.readouterr().err
    args = argparse.Namespace(hub_command="members", config=hub.dir / "gone.toml")
    assert members.run_members(args) == 2 and "FileNotFoundError" in capsys.readouterr().err
