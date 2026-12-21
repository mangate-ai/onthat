from datetime import UTC, datetime, timedelta
from pathlib import Path

from onthat.bursts import merge_same_line, split_efforts
from onthat.session import Prompt, Seed, Session
from onthat.summarize import CallResult, Draft

T0 = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)


def _session(prompts: list[tuple[float, str]], writes=(), sid="abc") -> Session:
    return Session("claude", sid, Path("/x/abc.jsonl"), cwd="/repo",
                   prompts=[Prompt(T0 + timedelta(hours=h), t) for h, t in prompts],
                   seed=Seed("Session title", "custom-title"),
                   writes=[(T0 + timedelta(hours=h), p) for h, p in writes],
                   written_paths=[p for _, p in writes])  # fmt: skip


def _ok(goal: str) -> CallResult:
    return CallResult("ok", None, Draft(goal, "", "feature", "none"), 0.01, "m", 1.0)


def test_a_long_pause_starts_a_new_effort_and_near_identical_lines_merge_back():
    s = _session(
        [(0, "a"), (1, "b"), (30, "c"), (31, "d"), (60, "e"), (61, "f")],
        [(0.5, "src/a.py"), (30.5, "src/b.py"), (60.5, "src/c.py")],
    )
    e1, e2, e3 = split_efforts(s)
    assert [p.text for p in e2.prompts] == ["c", "d"] and e2.written_paths == ["src/b.py"]

    merged = merge_same_line([
        (e1, _ok("Add LRU cache for product thumbnails in the gallery"), None),
        (e2, _ok("Add LRU cache for product thumbnails in the gallery grid"), None),
        (e3, _ok("Fix login redirect loop in the admin console"), None),
    ])  # fmt: skip
    assert [len(m.prompts) for m, _, _ in merged] == [4, 2]
    assert merged[0][1].cost_usd == 0.02  # both calls were paid for


def test_efforts_of_different_sessions_are_never_merged():
    items = [(_session([(0, "a")]), _ok("Add LRU cache"), None)]
    items.append((_session([(1, "b")], sid="other"), _ok("Add LRU cache"), None))
    assert len(merge_same_line(items)) == 2
