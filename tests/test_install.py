import json
import signal
from datetime import datetime
from pathlib import Path

import pytest

from onthat.cli import _parser, main
from onthat.install import apply, merge_hooks, plan
from onthat.reload import run_reload

ONTHAT = Path("/opt/onthat/.venv/bin/onthat")
UV, VENV = "/u/.local/share/uv/tools/onthat/bin/onthat", '"/u/My Code/onthat/.venv/bin/onthat"'
SETTINGS = {"effortLevel": "high", "hooks": {"UserPromptSubmit": [{"hooks": [{"command": "x"}]}]}}
SETTINGS["hooks"]["PostToolUse"] = [  # the user's: not an `onthat` binary, or more than `hook pr`
    {"matcher": "Bash", "hooks": [{"command": "y"}, {"command": "/opt/ponthat hook pr"}]},
    {"hooks": [{"command": f"{UV} hook pr --verbose"}]},
]
STALE = json.loads(json.dumps(SETTINGS))  # Onthat's entries from two other onthat binaries
STALE["hooks"]["UserPromptSubmit"][0]["hooks"].append({"command": f"{UV} hook prompt"})
for old in (UV, VENV):
    STALE["hooks"]["UserPromptSubmit"].append({"hooks": [{"command": f"{old} hook prompt"}]})
    for matcher, event in (
        ("ExitPlanMode", "plan"),
        ("Bash", "pr"),
        ("mcp__onthat__onthat_check", "check"),
    ):
        STALE["hooks"]["PostToolUse"].append(
            {"matcher": matcher, "hooks": [{"type": "command", "command": f"{old} hook {event}"}]}
        )
CODEX = "[features]\njs_repl = true\n"
FAKE_CLAUDE = """#!/bin/sh
s="$(dirname "$0")/mcp-added" j="$(dirname "$0")/home/.claude.json"
case "$2" in get) test -f "$s";; remove) rm -f "$j"; rm "$s";;
  add) echo "$@" > "$s"; printf '{"mcpServers": {"onthat": {"command": "%s"}}}' "$7" > "$j";; esac
"""


@pytest.mark.parametrize("before", [SETTINGS, STALE])
def test_install_merges_beside_user_settings_and_uninstall_removes_only_onthat(tmp_path, before):
    home, claude = tmp_path / "home", tmp_path / "claude"
    settings, codex = home / ".claude/settings.json", home / ".codex/config.toml"
    codex_hooks = home / ".codex/hooks.json"
    (home / ".claude/skills/mine").mkdir(parents=True)  # a skill of the user's own
    codex.parent.mkdir()
    settings.write_text(json.dumps(before))
    if before is STALE:
        prompts = [{"hooks": [{"command": f"{old} hook prompt"}]} for old in (UV, VENV)]
        codex_hooks.write_text(json.dumps({"hooks": {"UserPromptSubmit": prompts}}))
    codex.write_text(CODEX)
    if before is STALE:  # both agents' Onthat servers run a repo's .venv
        venv = VENV.strip('"')
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"onthat": {"command": venv}}})
        )
        (tmp_path / "mcp-added").write_text(f"mcp add -- {venv} mcp")
        codex.write_text(f'{CODEX}\n[mcp_servers.onthat]\ncommand = "{venv}"\nargs = ["mcp"]\n')
    claude.write_text(FAKE_CLAUDE)
    claude.chmod(0o755)
    touched = ["settings.json", ".claude/skills", "config.toml", ".codex/skills", "hooks.json"]
    lines = "\n".join(plan(home, ONTHAT, claude=True, codex=True))
    assert all(name in lines for name in touched)
    assert len(apply(home, ONTHAT, claude, claude=True, codex=True)) == 6
    hooks = json.loads(settings.read_text())["hooks"]
    assert hooks["UserPromptSubmit"][0] == SETTINGS["hooks"]["UserPromptSubmit"][0]
    assert [e["hooks"][0]["command"] for e in hooks["UserPromptSubmit"][1:]] == [
        f"{ONTHAT} hook prompt"
    ]
    assert [
        e["hooks"][0]["command"]
        for e in json.loads(codex_hooks.read_text())["hooks"]["UserPromptSubmit"]
    ] == [f"{ONTHAT} hook prompt"]
    post = [(e.get("matcher"), e["hooks"][0]["command"]) for e in hooks["PostToolUse"]]
    assert post == [
        ("Bash", "y"),
        (None, f"{UV} hook pr --verbose"),
        ("ExitPlanMode", f"{ONTHAT} hook plan"),
        ("mcp__onthat__onthat_check", f"{ONTHAT} hook check"),
        ("Bash", f"{ONTHAT} hook pr"),
        ("mcp__onthat__onthat_share|mcp__onthat__onthat_unshare", f"{ONTHAT} hook shared"),
    ]
    assert hooks["PostToolUse"][0] == SETTINGS["hooks"]["PostToolUse"][0]
    events = ["prompt"] + [command.split()[-1] for _, command in post[2:]]
    assert [_parser().parse_args(["hook", e]).event for e in events] == events
    assert settings.with_name("settings.json.onthat-backup").exists()
    assert codex.read_text().startswith(CODEX) and "[mcp_servers.onthat]" in codex.read_text()
    assert codex.read_text().count("command =") == 1 and f'"{ONTHAT}"' in codex.read_text()
    assert (tmp_path / "mcp-added").read_text().split()[-3:] == ["--", str(ONTHAT), "mcp"]
    synced = home / ".onthat"
    synced.mkdir()
    for name in ("hub.json", "team.json", "shared-items.json", "hub-state.json"):
        (synced / name).write_text("{}")
    assert apply(home, ONTHAT, claude, claude=True, codex=True) == []
    apply(home, ONTHAT, claude, claude=True, codex=False, remove=True)  # Codex still syncs
    assert len(list(synced.iterdir())) == 4
    codex.write_text(codex.read_text() + "[x]\n")  # the user adds a section after ours
    apply(home, ONTHAT, claude, claude=True, codex=True, remove=True)
    assert json.loads(settings.read_text()) == SETTINGS and codex.read_text() == CODEX + "\n[x]\n"
    assert [p.name for p in (home / ".claude/skills").iterdir()] == ["mine"]
    assert "hooks" not in json.loads(codex_hooks.read_text())
    assert not (tmp_path / "mcp-added").exists()
    assert sorted(p.name for p in synced.iterdir()) == ["hub.json", "shared-items.json"]


CHANGED = datetime(2026, 10, 13, 12).timestamp()  # the installed code's newest mtime, local
OLD, NEW = "Mon Oct 12 10:54:32 2026", "Wed Oct 14  9:00:00 2026"
BIN = "/u/.local/bin/onthat"
VENV_PY = "/u/onthat/.venv/bin/python3 /u/onthat/.venv/bin/onthat"


ME = 501  # this user's uid; ps lines read "pid ppid uid lstart command"
STOP, KEEP, UNREAD = "Reloaded 1 Onthat server(s)", "Nothing to reload", "could not read"
IN_CODEX, OTHER = "1 Codex chat(s) still run older", "1 other Onthat server(s) run older"
CLAUDE_APP = (  # Claude Code's desktop session: a path with a space in it
    "/u/Library/Application Support/Claude/claude-code/2.1.0/ab12/claude.app/Contents/MacOS/claude"
)
PARENTS = (  # the agents a server can run under: 50 and 51 restart a stopped one
    f"50 1 {ME} {OLD} {CLAUDE_APP} --output-format stream-json\n"
    f"51 1 {ME} {OLD} claude --resume\n"
    f"60 1 {ME} {OLD} /Applications/ChatGPT.app/Contents/Resources/codex -c x=1 app-server\n"
    f"70 1 {ME} {OLD} /bin/zsh -l\n"
)


@pytest.mark.parametrize(
    ("line", "said"),
    [
        (f"101 50 {ME} {OLD} {BIN} mcp", STOP),  # started before the code changed
        (f"102 50 {ME} {NEW} {BIN} mcp", KEEP),  # already runs the current code
        (f"103 50 {ME} {OLD} {BIN} hook pr", KEEP),
        (f"104 50 {ME} {OLD} {BIN} mcp --verbose", KEEP),
        (f"105 50 {ME} {OLD} /u/onthat/.venv/bin/ponthat mcp", KEEP),
        (f"106 50 {ME} {OLD} /usr/bin/grep /u/onthat/bin/onthat mcp", KEEP),
        (f"4242 50 {ME} {OLD} {BIN} mcp", KEEP),  # its own process
        (f"7 50 {ME} {OLD} {BIN} mcp", KEEP),  # its parent
        ("not a ps line", KEEP),
        (f"108 50 {ME} Mon Oct 99 10:54:32 2026 {BIN} mcp", UNREAD),
        (f"109 50 {ME} {OLD} {VENV_PY} mcp", STOP),  # a repo's .venv: python running bin/onthat
        (f"110 50 0 {OLD} {BIN} mcp", KEEP),  # another user's server
        (f"111 50 {ME} Mi. 12 Okt. 10:54:32 2026 {BIN} mcp", UNREAD),  # a localized lstart
        (f"112 51 {ME} {OLD} {BIN} mcp", STOP),  # under the claude CLI
        (f"113 60 {ME} {OLD} {BIN} mcp", IN_CODEX),  # Codex's app-server never restarts it
        (f"114 60 {ME} {NEW} {BIN} mcp", KEEP),
        (f"115 70 {ME} {OLD} {BIN} mcp", OTHER),  # an agent Onthat does not know
        (f"116 99 {ME} {OLD} {BIN} mcp", OTHER),  # its parent is not in the listing
    ],
)
def test_reload_stops_only_this_users_onthat_servers_older_than_the_code(capsys, line, said):
    killed = []
    code = run_reload(
        ps_output=f"{PARENTS}{line}\n",
        code_changed=CHANGED,
        kill=lambda pid, sig: killed.append((pid, sig)),
        own=(4242, 7),
        uid=ME,
    )
    assert killed == ([(int(line.split()[0]), signal.SIGTERM)] if said == STOP else [])
    out = capsys.readouterr().out
    assert [s for s in (STOP, KEEP, UNREAD, IN_CODEX, OTHER) if s in out] == [said]
    assert code == (1 if said == UNREAD else 0)


@pytest.mark.parametrize(
    ("error", "said"),
    [(ProcessLookupError, "Nothing to reload"), (PermissionError, "permission denied: 101")],
)
def test_reload_skips_a_vanished_server_and_reports_a_forbidden_one(capsys, error, said):
    def kill(pid, sig):
        raise error

    ps = f"{PARENTS}101 50 {ME} {OLD} {BIN} mcp\n"
    run_reload(ps_output=ps, code_changed=CHANGED, kill=kill, own=(1, 2), uid=ME)
    assert said in capsys.readouterr().out


def test_reload_reads_ps_in_the_c_locale(monkeypatch):
    runs = []
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setattr(
        "onthat.reload.subprocess.run",
        lambda cmd, **kw: runs.append(kw["env"]) or type("P", (), {"stdout": ""})(),
    )
    run_reload(code_changed=CHANGED, kill=lambda pid, sig: None)
    assert runs[0]["LC_ALL"] == "C"


def _raise():
    raise RuntimeError("ps broke")


@pytest.mark.parametrize(
    ("yes", "reload"),
    [(False, lambda: 0), (True, lambda: 0), (True, _raise)],  # reload never fails an install
)
def test_install_agent_reloads_servers_only_when_applying(monkeypatch, capsys, yes, reload):
    ran = []
    monkeypatch.setenv("HOME", "/nonexistent-home")
    monkeypatch.setattr("onthat.install.apply", lambda *a, **k: ["claude: skill"])
    monkeypatch.setattr("onthat.reload.run_reload", lambda: ran.append(1) or reload())
    assert main(["install-agent", "--claude"] + (["--yes"] if yes else [])) == 0
    out = capsys.readouterr().out
    assert ran == ([1] if yes else [])
    assert ("onthat reload" in out) != yes  # the plan says it will reload


def test_a_private_settings_file_stays_private_and_a_linked_one_stays_a_link(tmp_path):
    kept = tmp_path / "dotfiles" / "settings.json"
    kept.parent.mkdir()
    kept.write_text('{"model": "opus"}')
    kept.chmod(0o600)
    settings = tmp_path / "settings.json"
    settings.symlink_to(kept)
    assert merge_hooks(settings, Path("/opt/onthat"))
    assert settings.is_symlink() and kept.stat().st_mode & 0o777 == 0o600
    assert json.loads(kept.read_text())["model"] == "opus" and "onthat" in kept.read_text()
    fresh = tmp_path / "hooks.json"
    assert merge_hooks(fresh, Path("/opt/onthat"), codex=True)
    assert fresh.stat().st_mode & 0o777 == 0o600
