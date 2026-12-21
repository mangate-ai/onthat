"""Run guard: a full run fails if any test file did not run a test.

"Ran" means at least one test body in the file executed. Opt-in files (live tests that
call the real CLI) must still be collected, but may skip every test.
"""

from __future__ import annotations

import pytest

OPT_IN_FILES = {"tests/live/test_live_claude.py", "tests/live/test_live_assistant.py"}

_RAN = pytest.StashKey[set[str]]()
_COLLECTED = pytest.StashKey[set[str]]()


@pytest.fixture(autouse=True, scope="session")
def _fake_launchers(tmp_path_factory: pytest.TempPathFactory) -> None:
    try:
        import fake_claude
    except ImportError:  # a pytester copy of this conftest, without the fakes beside it
        return
    fake_claude.LAUNCHERS = tmp_path_factory.mktemp("fake-launchers")


@pytest.fixture(autouse=True)
def _no_real_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test posts a real system notification or reads its real parent process: an Onthat
    server under test looks started by a shell, outside Orca, whatever terminal
    runs the tests."""
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.delenv("ORCA_TERMINAL_HANDLE", raising=False)
    try:
        from onthat import hubclient, notify
    except ImportError:  # a pytester copy of this conftest
        return
    monkeypatch.setattr(notify, "_spawn", lambda *args, **kwargs: None)
    monkeypatch.setattr(hubclient, "_parent_command", lambda: "-zsh")


def pytest_configure(config: pytest.Config) -> None:
    config.stash[_RAN] = set()
    config.stash[_COLLECTED] = set()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    config.stash[_COLLECTED].update(item.nodeid.split("::")[0] for item in items)


def pytest_runtest_call(item: pytest.Item) -> None:
    item.config.stash[_RAN].add(item.nodeid.split("::")[0])


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error) -> None:
    """xdist controller: merge what each worker collected and ran."""
    out = getattr(node, "workeroutput", {})
    node.config.stash[_RAN].update(out.get("onthat_ran", ()))
    node.config.stash[_COLLECTED].update(out.get("onthat_collected", ()))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    config = session.config
    if hasattr(config, "workerinput"):  # an xdist worker: the controller judges the whole run
        config.workeroutput["onthat_ran"] = sorted(config.stash[_RAN])
        config.workeroutput["onthat_collected"] = sorted(config.stash[_COLLECTED])
        return
    if config.getoption("keyword") or config.getoption("markexpr") or config.option.collectonly:
        return
    root = config.rootpath
    if config.args_source == pytest.Config.ArgsSource.TESTPATHS:
        dirs = [root / testpath for testpath in config.getini("testpaths")]
    else:  # `pytest tests` or `pytest tests/live` is still a whole-directory run
        dirs = [(config.invocation_params.dir / arg).resolve() for arg in config.args]
        if not all(d.is_dir() and d.is_relative_to(root) for d in dirs):
            return  # a file or node id picked by hand: nothing to compare against
    expected = {path.relative_to(root).as_posix() for d in dirs for path in d.rglob("test_*.py")}
    ran, collected = config.stash[_RAN], config.stash[_COLLECTED]
    missing = sorted(
        f for f in expected if f not in ran and not (f in OPT_IN_FILES and f in collected)
    )
    if missing:
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(
                "onthat run guard: these test files did not run: " + ", ".join(missing), red=True
            )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
