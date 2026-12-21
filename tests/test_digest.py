from datetime import timedelta

import pytest
from builders import NOW

from onthat.digest import build_digest
from onthat.session import Prompt, Session


def _digest(tmp_path, prompts: list[tuple[float, str]], **extra) -> str | None:
    repo = tmp_path / "demo-app"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    ps = [Prompt(NOW - timedelta(hours=h), text) for h, text in prompts]
    s = Session("claude", "s1", tmp_path / "s1.jsonl", cwd=str(repo), prompts=ps, **extra)
    return build_digest(s, NOW)


def test_digest_holds_the_spec_window(tmp_path):
    recent = [(4 - i, f"recent{i}" + "R" * 600) for i in range(4)]
    paths = [f"f{i:02d}.py" for i in range(20)]
    d = _digest(tmp_path, [(5, "F" * 2000), *recent], written_paths=paths)
    assert "F" * 1200 in d and "F" * 1201 not in d
    assert "recent0" not in d  # only the last 3
    assert d.count("R" * 393) == 3 and "R" * 394 not in d  # 400-char cap
    assert "f14.py" in d and "f15.py" not in d  # 15 paths at most

    assert "ANCIENT" not in _digest(tmp_path, [(24 * 41, "x"), (24 * 40, "ANCIENT"), (1, "y")])
    d = _digest(tmp_path, [(30, "OLD-FIRST"), (1, "LATEST")])
    assert "OLD-FIRST" not in d and "first prompt: (dropped" in d  # >24 h before the last
    assert 'first prompt: "FIRST-ELIGIBLE"' in _digest(tmp_path, [(24, "FIRST-ELIGIBLE"), (1, "x")])
    assert _digest(tmp_path, [(24 * 31, "old")]) is None


GHP = "ghp_" + "a" * 36


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"use {GHP} here", GHP),
        ("-----BEGIN RSA PRIVATE KEY-----\nZmFrZS1r\n-----END RSA PRIVATE KEY-----", "ZmFrZS1r"),
        ("-----BEGIN PGP PRIVATE KEY BLOCK-----\nZmFrZS1r\n-----END PGP PRIVATE KEY BLOCK-----",
         "ZmFrZS1r"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----\nZmFrZS1r and the rest", "ZmFrZS1r"),
        ("and DB_PASSWORD=hunter2hunter2 too", "hunter2hunter2"),
        ("GITHUB_TOKEN=abcdefgh12345678", "abcdefgh12345678"),
        ("AWS_SECRET_ACCESS_KEY=abcdefgh12345678", "abcdefgh12345678"),
        ('settings {"password": "correct horse battery staple"}', "horse battery"),
    ],
)  # fmt: skip
def test_secrets_never_reach_the_digest(tmp_path, text, secret):
    d = _digest(tmp_path, [(1, text)], written_paths=[f"keys/{GHP}.txt"])
    assert secret not in d and GHP not in d and "[REDACTED]" in d
