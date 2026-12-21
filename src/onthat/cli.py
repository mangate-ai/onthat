"""The `onthat` command: `replay sessions`, plus `mcp`, `hook`, `install-agent` and `reload`
for the developer's own agents, `hub` for sharing with a team and `settings` for how."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

from onthat import __version__
from onthat.hubcli import add_hub_parser, run_hub
from onthat.output import unignored_in_git
from onthat.replay import Options, run_replay
from onthat.settings import add_settings_parser, run_settings

EXIT_REFUSED_OUT = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="onthat")
    parser.add_argument("--version", action="version", version=f"onthat {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    replay = commands.add_parser("replay", help="replay past agent sessions, locally")
    what = replay.add_subparsers(dest="what", required=True)
    s = what.add_parser(
        "sessions",
        help="draft one intent line per recent Claude Code / Codex session",
        description="Reads transcripts read-only, drafts a line per session (Claude: one "
        "`claude -p` call on the same account; Codex: seed title only), and writes "
        "records.jsonl, review.md and labels.csv to a new mode-700 run directory.",
    )
    s.add_argument("--days", type=int, default=30, help="lookback window (default 30)")
    s.add_argument("--out", type=Path, help="output root (default ~/.onthat/out)")
    s.add_argument("--limit", type=int, help="at most N vendor calls (most recent sessions first)")
    s.add_argument("--yes", action="store_true", help="allow more than 20 vendor calls")
    s.add_argument("--seed-only", action="store_true", help="make no vendor calls at all")
    s.add_argument(
        "--assert-same-account",
        action="store_true",
        help="treat Claude sessions that record no account as this CLI login's",
    )
    s.add_argument(
        "--allow-consumer-plan",
        action="store_true",
        help="allow calls on a consumer (Free, Pro, Max) login; default: seed lines only",
    )
    s.add_argument("--claude-dir", type=Path, help="default: $CLAUDE_CONFIG_DIR or ~/.claude")
    s.add_argument("--codex-home", type=Path, help="default: $CODEX_HOME or ~/.codex")
    s.add_argument("--claude-bin", type=Path, help="absolute path to the claude binary")
    s.add_argument("--codex-bin", type=Path, help="absolute path to the codex binary")

    commands.add_parser("mcp", help="run the onthat MCP server (stdio), for your agent")
    hook = commands.add_parser("hook", help="agent hook: nudge the agent to check Onthat")
    hook.add_argument("event", choices=["prompt", "plan", "check", "pr", "shared"])
    for name, verb in (("install-agent", "connect"), ("uninstall-agent", "disconnect")):
        a = commands.add_parser(name, help=f"{verb} Claude Code and Codex (MCP, skill, hooks)")
        a.add_argument("--claude", action="store_true", help="only Claude Code")
        a.add_argument("--codex", action="store_true", help="only Codex")
        a.add_argument("--yes", action="store_true", help="apply (without it: show the plan)")
    commands.add_parser(
        "reload",
        help="stop Claude Code's Onthat MCP servers running older code (its sessions restart "
        "them); report Codex chats that need a new chat",
    )
    add_hub_parser(commands)
    add_settings_parser(commands)
    return parser


def _agents(args: argparse.Namespace) -> int:
    from onthat.install import apply, plan

    home = Path.home()
    onthat_bin = Path(sys.executable).with_name("onthat")
    claude_bin = shutil.which("claude") or str(home / ".local" / "bin" / "claude")
    only = (args.claude, args.codex)
    claude, codex = (True, True) if only == (False, False) else only
    remove = args.command == "uninstall-agent"
    if not args.yes:
        verb = "remove" if remove else "make"
        print(f"onthat {args.command} would {verb} these changes (re-run with --yes):")
        for line in plan(home, onthat_bin, claude=claude, codex=codex, remove=remove):
            print(f"- {line}")
        return 0
    done = apply(home, onthat_bin, Path(claude_bin), claude=claude, codex=codex, remove=remove)
    print(f"onthat {args.command}: {', '.join(done) or 'nothing to change'}")
    if not remove:
        from onthat import reload

        try:  # best effort: open sessions can always be restarted by hand
            reload.run_reload()
        except Exception as exc:
            print(f"reload skipped ({type(exc).__name__}): restart open agent sessions")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "mcp":
        from onthat.mcp_server import main as mcp_main

        return mcp_main()
    if args.command == "hook":
        from onthat.hook import main as hook_main

        return hook_main(args.event)
    if args.command in ("install-agent", "uninstall-agent"):
        return _agents(args)
    if args.command == "reload":
        from onthat.reload import run_reload

        return run_reload()
    if args.command == "hub":
        return run_hub(args)
    if args.command == "settings":
        return run_settings(args)
    home = Path.home()
    default_claude = home / ".claude"
    claude_dir = args.claude_dir or Path(os.environ.get("CLAUDE_CONFIG_DIR") or default_claude)
    claude_dir = claude_dir.expanduser()
    codex_home = args.codex_home or Path(os.environ.get("CODEX_HOME") or home / ".codex")
    out_root = (args.out or home / ".onthat" / "out").expanduser()
    if unignored_in_git(out_root):
        print(
            f"onthat: refusing {out_root}: in a git work tree and not git-ignored", file=sys.stderr
        )
        return EXIT_REFUSED_OUT
    opts = Options(
        claude_dir=claude_dir,
        codex_home=codex_home.expanduser(),
        out_root=out_root,
        workdir=home / ".onthat" / "summarizer",
        home=home,
        config_dir=None if claude_dir.resolve() == default_claude.resolve() else claude_dir,
        days=args.days,
        limit=args.limit,
        yes=args.yes,
        seed_only=args.seed_only,
        assert_same_account=args.assert_same_account,
        allow_consumer_plan=args.allow_consumer_plan,
        claude_bin=args.claude_bin,
        codex_bin=args.codex_bin,
        cache_path=home / ".onthat" / "cache" / "drafts.json",
    )
    try:
        return run_replay(opts, now=datetime.now(UTC))
    except Exception as exc:  # the type only: a message or traceback could quote content
        print(f"onthat: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
