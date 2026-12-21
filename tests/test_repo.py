import subprocess

from onthat.repo import effort_root, remote_name, repo_label
from onthat.session import Session


def _git_repo(path, remote=None):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if remote:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", remote], check=True)
    return path.resolve()


def test_the_repo_is_named_by_its_remote_never_its_credentials(tmp_path):
    ssh = _git_repo(tmp_path / "wt-random-name", "git@github.com:acme/mobile.git")
    https = _git_repo(tmp_path / "b", "https://user:TOKEN@github.com/mangate-ai/onthat.git")
    assert repo_label(ssh) == "acme/mobile"
    assert remote_name(https) == "mangate-ai/onthat"
    assert repo_label(_git_repo(tmp_path / "local-only")) == "local-only"


def test_an_effort_belongs_to_the_repo_it_wrote_in_not_where_it_started(tmp_path):
    started, worked = _git_repo(tmp_path / "mobile"), _git_repo(tmp_path / "onthat")
    s = Session(
        vendor="claude",
        session_id="s",
        path=tmp_path / "s.jsonl",
        cwd=str(started),
        written_paths=[str(worked / "src/a.py"), str(worked / "src/b.py")],
        read_paths=[str(started / "CLAUDE.md")],
    )
    assert effort_root(s) == worked
