import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
from starlette.testclient import TestClient

from onthat import update
from onthat.hub.api import build_api_app
from onthat.hub.config import HubConfig
from onthat.hub.serve import deployed_commit_reader
from onthat.hub.store import Store
from onthat.hubclient import HubHTTP, HubLocal, pull, save_hub

NOW = datetime(2026, 10, 26, 9, 0, tzinfo=UTC)
URL = "ssh://git@github.com/Acme/onthat.git"
OLD, NEW = "a" * 40, "b" * 40
ONTHAT = "/tools/onthat/bin/onthat"


class FakeRun:
    """subprocess.run for the update's steps, with the laptop's install as state: a uv
    install moves it (unless its commit is in `uninstallable`), and the installed Onthat
    answers its checks unless its commit is in `bad`. `codes` maps argv text to an exit code,
    `raises` text to a timeout. Each call is kept."""

    def __init__(self, codes=None, raises=(), bad=(), uninstallable=()):
        self.calls, self.codes, self.raises = [], dict(codes or {}), set(raises)
        self.bad, self.uninstallable, self.at = set(bad), set(uninstallable), OLD

    def installed(self):
        return URL, self.at

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        joined = " ".join(argv)
        if any(word in joined for word in self.raises):
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        code = next((c for text, c in self.codes.items() if text in joined), 0)
        if argv[0] == "/bin/uv" and not code:
            commit = argv[-1].rsplit("@", 1)[1]
            if commit in self.uninstallable:
                code = 1
            else:
                self.at = commit
        if argv[0] == ONTHAT or "python" in argv[0]:
            code = code or (1 if self.at in self.bad else 0)
        return subprocess.CompletedProcess(argv, code)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(update, "find_uv", lambda home: "/bin/uv")
    monkeypatch.setattr(update.shutil, "which", lambda name: f"/usr/bin/{name}")
    _hub_says(tmp_path, NEW)
    return tmp_path


def _go(home, monkeypatch, run, at=NOW):
    monkeypatch.setattr(update, "installed", run.installed)
    return update.maybe_update(home, at, update.Path(ONTHAT), run=run)


def _hub_says(home, commit):
    (home / ".onthat").mkdir(exist_ok=True)
    (home / ".onthat/team.json").write_text(json.dumps({"onthat_commit": commit}))


def test_the_hub_says_the_commit_it_last_deployed_and_a_laptop_keeps_only_a_commit(tmp_path):
    store = Store(tmp_path / "hub.db")
    for said, kept in [(NEW, NEW), ("not a commit", None), (None, None), (NEW.upper(), None)]:
        cfg = HubConfig(db_path=tmp_path / "hub.db", dev=True)
        app = build_api_app(store, cfg, clock=lambda: NOW, onthat_commit=lambda s=said: s)
        client = TestClient(app)

        def transport(method, path, body, headers, client=client):
            r = client.request(method, path, json=body, headers=headers)
            return r.status_code, (r.json() if r.content else {}), dict(r.headers)

        member = store.member_by_email("dana@example.com") or store.add_member(
            "dana@example.com", "Dana", read_only=False, today=NOW.date()
        )
        token = HubHTTP(transport).join(store.create_join_code(member.id, NOW), "m")["token"]
        assert (
            client.get("/v1/items", headers={"authorization": f"Bearer {token}"}).json()[
                "onthat_commit"
            ]
            == said
        )
        save_hub(tmp_path, HubLocal("http://testserver", token, "m", "Dana"))
        pull(tmp_path, HubHTTP(transport, token), NOW)
        assert update.hub_commit(tmp_path) == kept


def test_the_hub_reads_its_last_healthy_deploy_not_head_and_keeps_it_a_minute(tmp_path):
    repo = tmp_path / "onthat"
    git = ["git", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, *ident, "commit", "-q", "--allow-empty", "-m", "one"], check=True)
    assert deployed_commit_reader(repo)() is None  # before a first deploy
    subprocess.run([*git, "update-ref", "refs/onthat/deployed", "HEAD"], check=True)
    deployed = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True)
    subprocess.run([*git, *ident, "commit", "-q", "--allow-empty", "-m", "two"], check=True)
    calls = []

    def run(*a, **kw):
        calls.append(a)
        return subprocess.run(*a, **kw)

    read = deployed_commit_reader(repo, run)
    assert read() == read() == deployed.stdout.strip()  # HEAD moved on; the ref did not
    assert len(calls) == 1
    assert deployed_commit_reader(tmp_path / "not-a-checkout")() is None


def test_a_newer_commit_on_main_is_installed_checked_and_the_agent_refreshed(home, monkeypatch):
    run = FakeRun()
    assert _go(home, monkeypatch, run) == "ok"
    assert run.calls[-4:] == [
        ["/bin/uv", "tool", "install", "--force", f"git+{URL}@{NEW}"],
        [ONTHAT, "hub", "status"],
        ["/tools/onthat/bin/python", "-c", "import onthat.hook, onthat.mcp_server, onthat.hubcli"],
        [ONTHAT, "install-agent", "--yes"],
    ]
    assert run.calls[0][1:6] == ["clone", "-q", "--bare", "--filter=tree:0", URL]
    assert ["/usr/bin/git", "-C", str(home / update.CHECK_REPO), "merge-base", "--is-ancestor",
            OLD, NEW] in run.calls  # fmt: skip
    state = update.load_state(home)
    assert (state["target"], state["from"], state["result"], state["attempts"]) == (
        NEW,
        OLD,
        "ok",
        1,
    )
    assert _go(home, monkeypatch, run) is None  # done


@pytest.mark.parametrize(
    "codes, result, again",
    [
        ({f"--is-ancestor {NEW} main": 1}, "not_on_main", False),  # a branch or fork commit
        ({f"--is-ancestor {OLD} {NEW}": 1}, "older", False),  # behind or beside this laptop
        # this laptop runs a local build the repo does not have: it is left as it is
        ({f"--is-ancestor {OLD} {NEW}": 128, "cat-file": 1}, "yours_not_on_main", False),
        ({f"--is-ancestor {NEW} main": 128}, "check_failed", True),  # git broke: not final
        ({f"--is-ancestor {OLD} {NEW}": 128}, "check_failed", True),
        ({"clone": 128}, "fetch_failed", True),
    ],
)
def test_only_a_commit_on_main_ahead_of_this_laptop_is_installed(
    home, monkeypatch, codes, result, again
):
    run = FakeRun(codes)
    assert _go(home, monkeypatch, run) == result
    assert not any(argv[0] == "/bin/uv" for argv in run.calls)
    later = _go(home, monkeypatch, FakeRun(codes), NOW + timedelta(hours=2))
    assert (later is not None) == again


def test_a_new_version_that_fails_its_check_goes_back_and_the_way_back_is_checked(
    home, monkeypatch
):
    run = FakeRun(bad={NEW})
    assert _go(home, monkeypatch, run) == "rolled_back"
    assert run.at == OLD and run.calls[-2][0] == ONTHAT  # the old one was checked again
    _hub_says(home, "c" * 40)
    broken = FakeRun(bad={"c" * 40, OLD})  # this laptop, not the version, is broken
    assert _go(home, monkeypatch, broken) == "broken"


def test_an_install_by_hand_meanwhile_is_left_as_it_is(home, monkeypatch):
    run = FakeRun(bad={NEW})
    seen = iter([(URL, OLD), (URL, OLD), (URL, "d" * 40), (URL, "d" * 40)])
    monkeypatch.setattr(update, "installed", lambda: next(seen))
    assert update.maybe_update(home, NOW, update.Path(ONTHAT), run=run) == "changed_by_hand"
    assert [a[-1] for a in run.calls if a[0] == "/bin/uv"] == [f"git+{URL}@{NEW}"]  # no rollback


def test_a_failed_agent_refresh_is_finished_later_without_installing_again(home, monkeypatch):
    run = FakeRun({"install-agent": 1})
    assert _go(home, monkeypatch, run) == "agent_failed" and run.at == NEW
    assert _go(home, monkeypatch, run, NOW + timedelta(minutes=30)) is None
    again = FakeRun()
    again.at = NEW
    assert _go(home, monkeypatch, again, NOW + timedelta(hours=1)) == "ok"
    assert again.calls == [[ONTHAT, "install-agent", "--yes"]]


def test_an_update_cut_short_is_recorded_and_backs_off(home, monkeypatch):
    class Shutdown(BaseException):
        pass

    def cut(argv, **kw):
        if argv[0] == "/bin/uv":
            raise Shutdown
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(update, "installed", lambda: (URL, OLD))
    with pytest.raises(Shutdown):
        update.maybe_update(home, NOW, update.Path(ONTHAT), run=cut)
    assert update.load_state(home)["result"] == "installing"
    assert _go(home, monkeypatch, FakeRun(), NOW + timedelta(minutes=30)) is None
    assert _go(home, monkeypatch, FakeRun(), NOW + timedelta(hours=1)) == "ok"


def test_a_failed_commit_backs_off_and_a_new_hub_commit_is_tried_at_once(home, monkeypatch):
    def attempt(at):
        return _go(home, monkeypatch, FakeRun(uninstallable={NEW}), at)

    assert attempt(NOW) == "install_failed"
    assert attempt(NOW + timedelta(minutes=59)) is None
    assert attempt(NOW + timedelta(hours=1)) == "install_failed"
    assert attempt(NOW + timedelta(hours=6, minutes=59)) is None
    assert attempt(NOW + timedelta(hours=7)) == "install_failed"
    assert update.load_state(home)["attempts"] == 3
    assert attempt(NOW + timedelta(hours=30)) is None  # every 24 h from here
    _hub_says(home, "c" * 40)
    assert _go(home, monkeypatch, FakeRun(), NOW + timedelta(hours=8)) == "ok"


def test_nothing_runs_when_off_not_from_git_up_to_date_or_another_update_holds_the_lock(
    home, monkeypatch
):
    run = FakeRun()
    update.set_auto_update(home, False)
    assert _go(home, monkeypatch, run) is None
    update.set_auto_update(home, True)
    _hub_says(home, OLD)  # already there
    assert _go(home, monkeypatch, run) is None
    _hub_says(home, NEW)
    monkeypatch.setattr(update, "installed", lambda: None)  # editable or index install
    assert update.maybe_update(home, NOW, update.Path(ONTHAT), run=run) is None
    lock = update.os.open(home / update.UPDATE_LOCK, update.os.O_WRONLY | update.os.O_CREAT)
    update.fcntl.flock(lock, update.fcntl.LOCK_EX)
    try:
        assert _go(home, monkeypatch, run) is None
    finally:
        update.os.close(lock)
    assert run.calls == []


def test_the_main_check_with_real_git(tmp_path, monkeypatch):
    """A real repo: main has A then B, a branch has C after B; the check's copy is real."""
    origin = tmp_path / "origin"
    git = ["git", "-C", str(origin), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)

    def commit(message):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", message], check=True)
        out = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True)
        return out.stdout.strip()

    a, b = commit("a"), commit("b")
    subprocess.run([*git, "checkout", "-q", "-b", "side"], check=True)
    c = commit("c")
    subprocess.run([*git, "checkout", "-q", "main"], check=True)
    url, env = f"file://{origin}", update._env()
    home = tmp_path / "home"
    (home / ".onthat").mkdir(parents=True)

    def where(target, current):
        return update._on_main(home, url, target, current, subprocess.run, env)

    assert where(b, a) == "newer"
    assert where(a, b) == "older"
    assert where(c, a) == "not_on_main"  # a branch commit is never installed
    assert where(b, c) == "older"  # beside a pushed branch build: never moved back
    assert where(b, "d" * 40) == "yours_not_on_main"  # a local build: left as it is


def test_steps_never_prompt_and_an_unknown_commit_is_never_fetched_by_its_id(monkeypatch):
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    env = update._env()
    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"] and env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_NO_LAZY_FETCH"] == "1"
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/work")  # the person's own wins
    assert update._env()["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/work"


@pytest.mark.parametrize(
    "direct_url, found",
    [
        ({"url": URL, "vcs_info": {"vcs": "git", "commit_id": OLD}}, (URL, OLD)),
        (
            {
                "url": "https://github.com/Acme/onthat.git",
                "vcs_info": {"vcs": "git", "commit_id": OLD},
            },
            ("https://github.com/Acme/onthat.git", OLD),
        ),  # fmt: skip
        ({"url": "file:///Users/me/onthat", "dir_info": {"editable": True}}, None),
        ({"url": URL + "; rm -rf ~", "vcs_info": {"vcs": "git", "commit_id": OLD}}, None),
        ({"url": URL, "vcs_info": {"vcs": "git", "commit_id": "main"}}, None),
        (None, None),
    ],
)
def test_only_a_git_install_with_a_plain_url_and_commit_updates(monkeypatch, direct_url, found):
    class Dist:
        def read_text(self, name):
            return None if direct_url is None else json.dumps(direct_url)

    monkeypatch.setattr(update.metadata, "distribution", lambda name: Dist())
    assert update.installed() == found
