"""A stand-in `claude` binary for tests: `claude auth status` and
`claude -p --output-format json`, by mode. It never replaces the opt-in live tests."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

GOOD_DRAFT = {
    "goal": "floor replay timestamps to the hour",
    "approach": "round in the record builder",
    "kind": "feature",
    "sensitivity": "none",
}
ACCOUNT = {
    "accountUuid": "acct-1111",
    "organizationUuid": "org-2222",
    "emailAddress": "dev@example.test",
    "organizationType": "claude_team",
    "billingType": "stripe_subscription",
}
PROJECT_LINE = "Synthetic tool that shows test work across a team"
MODES = ("ok crash slow is_error bad_json bad_schema logged_out api_key refusal per_digest hub "
         "hub_compares").split()  # fmt: skip

LAUNCHERS: Path | None = None  # set once per session by conftest (one dir per xdist worker)


def install_fake(wrapper: Path, script: Path, config: dict, *, private: bool = False) -> Path:
    """Make `wrapper` an executable that runs `script` with `config` (a sidecar JSON keyed by
    the path the child was started as, $0). macOS scans every new executable inode on its first
    exec (0.2-1.3 s each); a hard link to one launcher per session is not a new inode. A test
    that chmods or rewrites its wrapper asks for a `private` file of its own."""
    body = f'#!/bin/sh\nexec "{sys.executable}" "{script}" --fake-wrapper="$0" "$@"\n'
    Path(f"{wrapper}.fake.json").write_text(json.dumps(config))
    wrapper.unlink(missing_ok=True)
    if LAUNCHERS is not None and not private:
        launcher = LAUNCHERS / script.stem
        if not launcher.exists():
            launcher.write_text(body)
            launcher.chmod(0o555)
        with contextlib.suppress(OSError):  # another filesystem: a file of its own below
            os.link(launcher, wrapper)
            return wrapper.resolve()
    wrapper.write_text(body)
    wrapper.chmod(0o755)
    return wrapper.resolve()


def read_fake_config(arg: str) -> dict:
    return json.loads(Path(arg.split("=", 1)[1] + ".fake.json").read_text())


def make_fake_claude(
    directory: Path, mode: str = "ok", record: Path | None = None, *, private: bool = False
) -> Path:
    """The mode lives beside the wrapper: the child gets an allowlisted environment, so an env
    var could not reach the stub. Hub modes count their calls in `claude-<mode>.calls`."""
    assert mode in MODES, mode
    directory.mkdir(parents=True, exist_ok=True)
    wrapper = directory / f"claude-{mode}"
    config = {"mode": mode, "record": str(record or ""), "state": f"{wrapper}.calls"}
    return install_fake(wrapper, Path(__file__).resolve(), config, private=private)


def ctrl_c_once_recorded(record: Path, timeout_s: float = 10.0) -> threading.Thread:
    """Press Ctrl-C (SIGINT to the main thread) as soon as the stub has written `record`,
    i.e. while its `-p` call is in flight. Never fires if no record appears in time."""
    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:  # a shell's background job (pytest &)
        signal.signal(signal.SIGINT, signal.default_int_handler)
    main = threading.main_thread().ident

    def wait_then_interrupt() -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError, ValueError):
                json.loads(record.read_text())  # written in full, so the pid is readable
                signal.pthread_kill(main, signal.SIGINT)
                return
            time.sleep(0.02)

    thread = threading.Thread(target=wait_then_interrupt, daemon=True)
    thread.start()
    return thread


def recorded_group_alive(record: Path) -> bool:
    """Whether anything is left in the process group of the stub that wrote `record`."""
    try:
        os.killpg(json.loads(record.read_text())["pid"], 0)
    except ProcessLookupError:
        return False
    return True


def kill_recorded_group(record: Path) -> None:
    """Test cleanup: never leave a stub sleeping after a failed assertion."""
    with contextlib.suppress(FileNotFoundError, ProcessLookupError):
        os.killpg(json.loads(record.read_text())["pid"], signal.SIGKILL)


def _auth_status(mode: str) -> int:
    if mode == "logged_out":
        print(json.dumps({"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}))
        return 1
    status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
              "email": ACCOUNT["emailAddress"], "orgId": ACCOUNT["organizationUuid"],
              "orgName": "Example", "subscriptionType": "team"}  # fmt: skip
    if mode != "api_key" and "ANTHROPIC_API_KEY" in os.environ:  # as the CLI says with only a key
        status = {"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty",
                  "apiKeySource": "ANTHROPIC_API_KEY"}  # fmt: skip
    if mode == "api_key":
        status["apiKeySource"] = "ANTHROPIC_API_KEY"
    print(json.dumps(status))
    return 0


def _hub_answer(args: list[str], *, compares_people: bool) -> dict:
    """What the hub's assistant gets back: the stub reads the hub's items through the
    --mcp-config server, as the real CLI would, then cites what it was handed (each kept pack
    in a sentence of its own), plus sentences the hub must drop (a link, no cites, a ref never
    handed out)."""
    import http.client
    from urllib.parse import urlsplit

    config = json.loads(Path(args[args.index("--mcp-config") + 1]).read_text())
    url = urlsplit(config["mcpServers"]["hub"]["url"])
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "items", "arguments": {}}}  # fmt: skip
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
    conn.request("POST", url.path, json.dumps(call), {
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
    })  # fmt: skip
    reply = json.loads(conn.getresponse().read())
    every = json.loads(reply["result"]["content"][0]["text"])["items"]
    items = [i for i in every if i.get("on_board", True)]
    kept = [{"text": f"{i['who']} kept a context pack on {i['headline']}.", "cites": [i["ref"]]}
            for i in every if not i.get("on_board", True)]  # fmt: skip
    if not items:
        return {"compares_people": compares_people, "sentences": kept}
    first = items[0]
    other = next((i for i in items if i["who"] != first["who"]), None)
    same = next((i for i in items[1:] if i["who"] == first["who"]), None)
    sentences = [{"text": f"{first['who']} is on {first['headline']}.", "cites": [first["ref"]]}]
    if other is not None:
        pair = [first["ref"], other["ref"]]
        sentences.append({"text": "These two may be the same work.", "cites": pair})
    if same is not None:
        sentences.append({"text": "Both are by one person.", "cites": [first["ref"], same["ref"]]})
    sentences += [
        {"text": "See https://example.test/board for more.", "cites": [first["ref"]]},
        {"text": "A sentence that cites nothing.", "cites": []},
        {"text": "A sentence citing a ref never handed out.", "cites": ["r99"]},
    ]
    return {"compares_people": compares_people, "sentences": sentences + kept}


def main(argv: list[str]) -> int:
    config = read_fake_config(argv[0])
    mode, record, state = config["mode"], config["record"], Path(config["state"])
    args = argv[1:]
    if args[:2] == ["auth", "status"]:
        if record:  # what the login check ran with, for a test of its HOME
            Path(record + ".auth").write_text(json.dumps({"env": dict(os.environ)}))
        return _auth_status(mode)
    stdin = sys.stdin.read()
    schema = args[args.index("--json-schema") + 1] if "--json-schema" in args else ""
    project_call = '"project"' in schema
    if record:  # effort calls in `record`, project-line calls beside it
        seen = {"argv": args, "env": dict(os.environ), "cwd": os.getcwd(), "stdin": stdin}
        if "--mcp-config" in args:  # a file that is gone after the call
            config = Path(args[args.index("--mcp-config") + 1])
            seen |= {"mcp_config": config.read_text(), "mcp_mode": config.stat().st_mode & 0o777}
        Path(record + (".project" if project_call else "")).write_text(
            json.dumps(seen | {"pid": os.getpid()})
        )
    sys.stderr.write(stdin)  # a child whose stderr reached the terminal would leak the digest
    if mode == "slow":
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # the caller must escalate to SIGTERM
        time.sleep(60)
        return 0
    if mode in ("crash", "bad_json"):
        print('{"type":"result","subtype":"succ' if mode == "crash" else "not json")
        return 1 if mode == "crash" else 0
    draft = {"project": PROJECT_LINE} if project_call else dict(GOOD_DRAFT)
    if mode in ("hub", "hub_compares"):  # every call counted, so a test can see it was made
        state.write_text(str((int(state.read_text()) if state.exists() else 0) + 1))
        draft = _hub_answer(args, compares_people=mode == "hub_compares")
    if mode == "bad_schema":
        draft = {"goal": "only a goal"}
    if mode == "per_digest":  # a different line per digest, so efforts don't look the same
        draft["goal"] = f"Work item {hashlib.sha256(stdin.encode()).hexdigest()[:6]}"
    is_error = mode == "is_error"
    result = "I can't help with that." if mode == "refusal" else json.dumps(draft)
    out = {"type": "result", "subtype": "success", "is_error": is_error, "num_turns": 1,
           "result": "API Error: 429 rate_limit_error" if is_error else result,
           "total_cost_usd": 0.0021, "modelUsage": {"claude-haiku-4-5-20251001": {
               "inputTokens": 1700, "outputTokens": 60, "costUSD": 0.0021}}}  # fmt: skip
    if mode not in ("is_error", "refusal"):
        out["structured_output"] = draft
    print(json.dumps(out))
    return 1 if is_error else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
