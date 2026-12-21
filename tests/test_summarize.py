import json
import os
import time

import pytest
from fake_claude import (
    GOOD_DRAFT,
    ctrl_c_once_recorded,
    kill_recorded_group,
    make_fake_claude,
    recorded_group_alive,
)

from onthat.cache import DraftCache, draft_key
from onthat.codex_call import parse_codex_events, run_codex
from onthat.summarize import (
    GOAL_SCHEMA_JSON,
    SYSTEM_PROMPT,
    Draft,
    build_child_env,
    parse_claude_output,
    prepare_workdir,
    run_claude_summary,
    validate_draft,
    workdir_problem,
)

DIGEST = 'Session digest.\nvendor: "claude"\nfirst prompt: "SYNTHETIC-DIGEST-TEXT"\n'


def _run(tmp_path, mode, binary=None, **kw):
    record = tmp_path / "call.json"
    binary = binary or make_fake_claude(tmp_path / "bin", mode, record)
    try:
        result = run_claude_summary(
            DIGEST, claude_bin=binary, workdir=tmp_path / "summarizer", config_dir=None, **kw
        )
    finally:
        kill_recorded_group(record)
    return result, record


def test_exact_invocation_stdin_cwd_and_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-reach-the-child")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.test")
    result, record = _run(tmp_path, "ok")
    seen, workdir = json.loads(record.read_text()), tmp_path / "summarizer"

    assert (result.status, result.draft) == ("ok", Draft(**GOOD_DRAFT))
    assert seen["argv"] == [
        "-p", "--settings", '{"disableAllHooks":true}', "--safe-mode",
        "--model", "haiku", "--tools", "", "--disallowedTools", "mcp__*",
        "--strict-mcp-config", "--disable-slash-commands",
        "--no-session-persistence", "--max-turns", "1", "--max-budget-usd", "0.05",
        "--permission-prompts", "none",
        "--system-prompt-file", str(workdir / "prompt.txt"),
        "--json-schema", GOAL_SCHEMA_JSON, "--output-format", "json",
    ]  # fmt: skip
    assert (seen["stdin"], seen["cwd"]) == (DIGEST, str(workdir.resolve()))
    assert (workdir / "prompt.txt").read_text() == SYSTEM_PROMPT
    assert "ANTHROPIC_API_KEY" not in seen["env"] and "ANTHROPIC_BASE_URL" not in seen["env"]


def test_child_env_is_exactly_the_allowlist(tmp_path):
    kw = dict(home="/h", user="me", tmpdir=tmp_path, nonce="n" * 32)
    assert build_child_env(lang="en_US.UTF-8", config_dir=None, **kw) == {
        "HOME": "/h",
        "USER": "me",
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(tmp_path),
        "ONTHAT_RUN": "n" * 32,
        "API_TIMEOUT_MS": "30000",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_CODE_DISABLE_THINKING": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


def test_workdir_must_be_private_and_hold_only_the_prompt(tmp_path):
    workdir = tmp_path / "summarizer"
    prepare_workdir(workdir)
    assert workdir_problem(workdir) is None
    (workdir / "CLAUDE.md").write_text("x")
    assert workdir_problem(workdir) == "workdir_not_empty"
    (workdir / "CLAUDE.md").unlink()
    workdir.chmod(0o755)
    assert workdir_problem(workdir) == "workdir_not_private"


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("crash", "exit_nonzero"),
        ("is_error", "is_error"),
        ("bad_json", "bad_json"),
        ("bad_schema", "schema"),
        ("refusal", "schema"),
        ("slow", "timeout"),
        ("missing", "start_failed:FileNotFoundError"),
        ("not_executable", "start_failed:PermissionError"),
    ],
)
def test_failures_are_never_drafts_and_leave_no_process(tmp_path, mode, reason):
    binary = None
    if mode == "missing":
        binary = tmp_path / "claude-gone"
    elif mode == "not_executable":
        binary = make_fake_claude(tmp_path / "bin", "ok", private=True)
        binary.chmod(0o644)
    started = time.monotonic()
    # only the slow call should hit the timeout (4 s: room for its stub to start on a loaded
    # machine, so the kill is what ends it); the others get room too
    timeout_s = 4.0 if mode == "slow" else 30.0
    result, record = _run(tmp_path, mode, binary, timeout_s=timeout_s, grace_s=0.5)
    assert (result.status, result.reason, result.draft) == ("failed", reason, None)
    if mode == "slow":
        assert not recorded_group_alive(record) and time.monotonic() - started < 30  # not 60 s
        with pytest.raises(ProcessLookupError):  # the child itself, not only its group
            os.kill(json.loads(record.read_text())["pid"], 0)


def test_ctrl_c_during_a_codex_call_kills_its_child_group(tmp_path):
    record = tmp_path / "call.json"
    hangs = make_fake_claude(tmp_path / "bin", "slow", record)  # any child that never answers
    pressed = ctrl_c_once_recorded(record)
    try:
        with pytest.raises(KeyboardInterrupt):
            run_codex(DIGEST, codex_bin=hangs, workdir=tmp_path / "w", instructions="",
                      schema_name="codex-schema.json", schema_json="{}")  # fmt: skip
        assert not recorded_group_alive(record)
    finally:
        pressed.join()
        kill_recorded_group(record)


RESULT = {"type": "result", "subtype": "success", "is_error": False}


def _events(*items: dict) -> bytes:
    lines = [{"type": "thread.started"}] + [{"type": "item.completed", "item": i} for i in items]
    return "\n".join(json.dumps(x) for x in lines).encode()


def _msg(obj) -> dict:
    return {"type": "agent_message", "text": obj if isinstance(obj, str) else json.dumps(obj)}


@pytest.mark.parametrize(
    ("parse", "code", "out", "reason"),
    [
        (parse_claude_output, 0, RESULT | {"is_error": True, "result": json.dumps(GOOD_DRAFT)},
         "is_error"),
        (parse_claude_output, 0, RESULT | {"subtype": "error_max_turns",
                                           "structured_output": GOOD_DRAFT}, "not_success"),
        (parse_claude_output, 1, RESULT | {"structured_output": GOOD_DRAFT}, "exit_nonzero"),
        (parse_codex_events, 0, _events({"type": "command_execution"}, _msg(GOOD_DRAFT)),
         "tool_used"),
        (parse_codex_events, 0, b"garbage", "no_result"),
        (parse_codex_events, 0, _events(_msg("no")), "bad_json"),
        (parse_codex_events, 0, _events(_msg({"goal": "x"})), "schema"),
        (parse_codex_events, 0, _events({"type": "reasoning"}, _msg(GOOD_DRAFT)), None),
    ],
)  # fmt: skip
def test_output_is_used_only_when_it_passes_the_checks(parse, code, out, reason):
    result = parse(code, out if isinstance(out, bytes) else json.dumps(out).encode())
    assert result.reason == reason
    assert result.draft == (Draft(**GOOD_DRAFT) if reason is None else None)


@pytest.mark.parametrize(
    "obj",
    [
        None,
        GOOD_DRAFT | {"kind": "chore"},
        GOOD_DRAFT | {"sensitivity": "low"},
        GOOD_DRAFT | {"goal": "  "},
        GOOD_DRAFT | {"extra": "x"},
        GOOD_DRAFT | {"goal": 3},
    ],
)
def test_schema_is_enforced_locally(obj):
    assert validate_draft(obj) is None


def test_a_draft_is_cached_by_digest_and_prompt_version(tmp_path, monkeypatch):
    path, key = tmp_path / "drafts.json", draft_key("digest A")
    cache = DraftCache(path)
    cache.put(key, Draft(**GOOD_DRAFT), "m")
    cache.save()
    assert DraftCache(path).get(key) == (Draft(**GOOD_DRAFT), "m")
    assert DraftCache(path).get(draft_key("digest B")) is None
    path.write_text(json.dumps({key: {"draft": GOOD_DRAFT | {"kind": "nope"}}}))
    assert DraftCache(path).get(key) is None
    path.write_text("not json")
    assert DraftCache(path).get(key) is None
    monkeypatch.setattr("onthat.cache.PROMPT_VERSION", "p-next")
    assert draft_key("digest A") != key
