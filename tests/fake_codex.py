"""A stand-in `codex` for tests: `login status` and `exec --json`, by mode. It never touches the
network; `exec` answers with Codex's event stream shape (thread/item/turn events)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from fake_claude import install_fake, read_fake_config

DRAFT = {"goal": "Fix the upload retry for the last chunk", "approach": "retry loop in uploads",
         "kind": "fix", "sensitivity": "none"}  # fmt: skip
MODES = ("ok", "tool_used", "logged_out", "api_key")


def make_fake_codex(directory: Path, mode: str = "ok", record: Path | None = None) -> Path:
    assert mode in MODES, mode
    directory.mkdir(parents=True, exist_ok=True)
    config = {"mode": mode, "record": str(record or "")}
    return install_fake(directory / f"codex-{mode}", Path(__file__).resolve(), config)


def main(argv: list[str]) -> int:
    config = read_fake_config(argv[0])
    mode, record, args = config["mode"], config["record"], argv[1:]
    if args[:2] == ["login", "status"]:
        if mode == "logged_out":
            print("Not logged in")
            return 1
        print("Logged in using an API key" if mode == "api_key" else "Logged in using ChatGPT")
        return 0
    stdin = sys.stdin.read()
    schema = args[args.index("--output-schema") + 1] if "--output-schema" in args else ""
    project = "project" in Path(schema).name
    if record:
        target = Path(record + (".codex-project" if project else ".codex"))
        target.write_text(json.dumps({"argv": args, "stdin": stdin, "env": dict(os.environ)}))
    answer = {"project": "Synthetic uploader service for tests"} if project else DRAFT
    items = [{"id": "1", "type": "command_execution"}] if mode == "tool_used" else []
    items.append({"id": "2", "type": "agent_message", "text": json.dumps(answer)})
    events = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}]
    events += [{"type": "item.completed", "item": item} for item in items]
    events.append({"type": "turn.completed", "usage": {"input_tokens": 10000, "output_tokens": 50}})
    print("\n".join(json.dumps(e) for e in events))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
