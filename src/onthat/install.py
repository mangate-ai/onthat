"""`onthat install-agent` / `uninstall-agent`: connect Onthat to Claude Code and Codex.

It adds the `onthat` MCP server, the `onthat` skill, and hooks: new work starting, and in
Claude Code also a plan accepted, a note to the person whenever onthat_check gave the agent
context packs, a pull request opened, and a note to the person of every share or unshare
approved in the agent's question card. Settings files are merged, never rewritten
wholesale: each is backed up first, Onthat's hooks are found by their command (`<dir>/onthat
hook <event>`, from any onthat binary, so install leaves one entry per hook), and uninstall
removes only those.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

from onthat.hook import SHARED_MATCHER

MARK = "onthat"  # the MCP server and skill name
TOML_BLOCK = "[mcp_servers.onthat]"


def skill_text() -> str:
    return (files("onthat") / "skill" / "SKILL.md").read_text()


def _hook(command: str, matcher: str | None = None) -> dict:
    entry: dict = {"hooks": [{"type": "command", "command": command}]}
    if matcher:
        entry["matcher"] = matcher
    return entry


def _our_hooks(onthat_bin: Path, codex: bool = False) -> dict[str, list[dict]]:
    prompt = _hook(f"{onthat_bin} hook prompt")
    if codex:  # Codex has no plan-accepted event; its shell tool's name is unverified
        return {"UserPromptSubmit": [prompt]}
    return {
        "UserPromptSubmit": [prompt],
        "PostToolUse": [
            _hook(f"{onthat_bin} hook plan", "ExitPlanMode"),
            _hook(f"{onthat_bin} hook check", "mcp__onthat__onthat_check"),
            _hook(f"{onthat_bin} hook pr", "Bash"),
            _hook(f"{onthat_bin} hook shared", SHARED_MATCHER),
        ],
    }


def _is_ours(command: object, onthat_bin: Path) -> bool:
    """A hook command that is exactly `<dir>/onthat hook <event>`, quoted or not, from any
    onthat binary (a repo's .venv beside the uv tool, say): Onthat's own, never the user's."""
    if not isinstance(command, str):
        return False
    if command.startswith(f"{onthat_bin} hook "):  # this binary's, even with a space in it
        return True
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return len(words) == 3 and Path(words[0]).name == MARK and words[1] == "hook"


def _without_ours(entries: object, onthat_bin: Path) -> list:
    """The entries with every Onthat hook taken out; an entry left with none is dropped, and
    an entry holding none is kept exactly as it was."""
    kept = []
    for entry in entries if isinstance(entries, list) else []:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(hooks, list):
            kept.append(entry)
            continue
        theirs = [
            h for h in hooks if not (isinstance(h, dict) and _is_ours(h.get("command"), onthat_bin))
        ]
        if len(theirs) == len(hooks):
            kept.append(entry)
        elif theirs:
            kept.append(entry | {"hooks": theirs})
    return kept


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())  # a file we can't parse is not ours to rewrite
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def _backup(path: Path) -> None:
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".onthat-backup"))


def _write_json(path: Path, data: dict) -> None:
    """Replace the file whole, keeping its permissions; a link (dotfiles) keeps pointing at it."""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".onthat-tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(json.dumps(data, indent=2) + "\n")
    if path.exists():
        shutil.copymode(path, tmp)
    tmp.replace(path)


def merge_hooks(path: Path, onthat_bin: Path, *, codex: bool = False, remove: bool = False) -> bool:
    """Add (or remove) Onthat's hook entries in a settings/hooks JSON file; True if changed."""
    data = _read_json(path)
    hooks = data.setdefault("hooks", {})
    before = json.dumps(hooks, sort_keys=True)
    for event in ("UserPromptSubmit", "PostToolUse"):
        kept = _without_ours(hooks.get(event, []), onthat_bin)
        if not remove:
            kept += _our_hooks(onthat_bin, codex).get(event, [])
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks:
        data.pop("hooks")
    if json.dumps(data.get("hooks", {}), sort_keys=True) == before:
        return False
    _backup(path)
    _write_json(path, data)
    return True


def merge_codex_mcp(config: Path, onthat_bin: Path, *, remove: bool = False) -> bool:
    text = config.read_text() if config.exists() else ""
    lines = text.splitlines()
    block = f'{TOML_BLOCK}\ncommand = "{onthat_bin}"\nargs = ["mcp"]\n'
    if TOML_BLOCK in lines:
        start = lines.index(TOML_BLOCK)
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines)
        )
        if not remove and f'command = "{onthat_bin}"' in lines[start + 1 : end]:
            return False
        # removed, or pointed at this binary when it runs another one (a repo's .venv, say)
        keep = lines[:start] + ([] if remove else block.splitlines() + [""]) + lines[end:]
        new = "\n".join(keep).rstrip("\n") + "\n"
    else:
        if remove:
            return False
        new = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    _backup(config)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(new)
    return True


def _skill(dir_: Path, *, remove: bool = False) -> bool:
    target = dir_ / MARK / "SKILL.md"
    if remove:
        if not target.exists():
            return False
        shutil.rmtree(target.parent)
        return True
    if target.exists() and target.read_text() == skill_text():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(skill_text())
    return True


def _claude_mcp_command(home: Path) -> str | None:
    """The command of Claude Code's user-scope `onthat` server, from ~/.claude.json, or None."""
    try:
        command = json.loads((home / ".claude.json").read_text())["mcpServers"][MARK]["command"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return command if isinstance(command, str) else None


def _claude_mcp(home: Path, claude_bin: Path, onthat_bin: Path, *, remove: bool = False) -> bool:
    """Add or remove Claude Code's user-scope `onthat` server. One that runs another onthat
    binary (a repo's .venv, say) is pointed at this one, so the installed version is what runs."""

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(claude_bin), "mcp", *args], capture_output=True, timeout=60)

    present = run("get", MARK).returncode == 0
    if remove:
        if not present:
            return False
        run("remove", "--scope", "user", MARK).check_returncode()
        return True
    if present:
        if _claude_mcp_command(home) in (None, str(onthat_bin)):
            return False  # this binary's, or not in user scope: a project's own entry stays
        run("remove", "--scope", "user", MARK).check_returncode()
    run("add", "--scope", "user", MARK, "--", str(onthat_bin), "mcp").check_returncode()
    return True


def plan(
    home: Path, onthat_bin: Path, *, claude: bool, codex: bool, remove: bool = False
) -> list[str]:
    """What install-agent (or uninstall-agent) will change, for the user to read first."""
    out = []
    if claude:
        out += [
            f"Claude Code: add MCP server 'onthat' (user scope), or point it at: {onthat_bin} mcp",
            f"Claude Code: add skill {home / '.claude/skills/onthat/SKILL.md'}",
            f"Claude Code: add 5 hooks to {home / '.claude/settings.json'} (backup kept): "
            f"UserPromptSubmit -> '{onthat_bin} hook prompt', "
            f"PostToolUse[ExitPlanMode] -> '{onthat_bin} hook plan', "
            f"PostToolUse[mcp__onthat__onthat_check] -> '{onthat_bin} hook check', "
            f"PostToolUse[Bash] -> '{onthat_bin} hook pr', "
            f"PostToolUse[{SHARED_MATCHER}] -> '{onthat_bin} hook shared'",
        ]
    if codex:
        out += [
            f"Codex: add [mcp_servers.onthat] to {home / '.codex/config.toml'}, or point it at "
            f"{onthat_bin} (backup kept)",
            f"Codex: add skill {home / '.codex/skills/onthat/SKILL.md'}",
            f"Codex: add a UserPromptSubmit hook to {home / '.codex/hooks.json'} "
            "(Codex asks you to approve it in /hooks; hooks may not run in Codex Desktop)",
        ]
    if not remove:
        out.append(
            "Onthat: then run `onthat reload`: stop Claude Code's Onthat MCP servers running "
            "older code, so its sessions start this version at their next Onthat call; Codex "
            "chats need a new chat or a Codex app restart"
        )
    if remove and claude and codex:
        out.append(
            f"Onthat: delete the synced files in {home / '.onthat'} (the team view and its "
            "context packs, the sync state); hub.json and your shared items stay. Run `onthat "
            "hub leave` first to also take your items and their context packs off the hub."
        )
    return out


def _forget_synced(home: Path) -> bool:
    """Uninstalling from every agent deletes what sync keeps, team.json included: nothing
    syncs any more, so a teammate's later unshare would never reach these copies. Your own
    shared-items.json stays: without it a reinstall would push an empty set, and every item
    would leave the board with its pack kept and no local id left to unshare it."""
    from onthat.hubcli import SYNC_FILES
    from onthat.hubclient import ITEMS_FILE

    gone = [home / rel for rel in SYNC_FILES if rel != ITEMS_FILE and (home / rel).exists()]
    for path in gone:
        path.unlink()
    return bool(gone)


def apply(
    home: Path,
    onthat_bin: Path,
    claude_bin: Path | None,
    *,
    claude: bool,
    codex: bool,
    remove: bool = False,
) -> list[str]:
    """Install (or remove) everything in `plan`; returns what actually changed."""
    done = []
    if claude:
        if claude_bin and _claude_mcp(home, claude_bin, onthat_bin, remove=remove):
            done.append("claude: mcp server")
        if _skill(home / ".claude" / "skills", remove=remove):
            done.append("claude: skill")
        if merge_hooks(home / ".claude" / "settings.json", onthat_bin, remove=remove):
            done.append("claude: hooks")
    if codex:
        if merge_codex_mcp(home / ".codex" / "config.toml", onthat_bin, remove=remove):
            done.append("codex: mcp server")
        if _skill(home / ".codex" / "skills", remove=remove):
            done.append("codex: skill")
        if merge_hooks(home / ".codex" / "hooks.json", onthat_bin, codex=True, remove=remove):
            done.append("codex: hooks")
    if remove and claude and codex and _forget_synced(home):
        done.append("onthat: synced files")
    return done
