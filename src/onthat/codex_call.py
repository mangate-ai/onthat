"""Drafting through Codex's own CLI (`codex exec`) on the developer's ChatGPT login, so a Codex
session's prompts go back only to OpenAI, which already received them.

Codex has no switch for its shell tool, so every call is checked from its own event stream:
if the model ran any tool, the answer is discarded (fail closed). The digest goes over stdin,
never argv (other local processes can read argv); stdin is closed after it, or `codex exec`
waits for more input forever.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from onthat.summarize import (
    CALL_TIMEOUT_S,
    KILL_GRACE_S,
    CallResult,
    _stop,
    prepare_workdir,
    validate_draft,
)

KNOWN_CODEX_PATHS = (
    "/Applications/ChatGPT.app/Contents/Resources/codex",  # bundled with Codex Desktop
    "~/.local/bin/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
)
CODEX_MODEL = "gpt-5.6-luna"
NO_TOOLS = (
    "Do not run any commands or use any tools: answer only from the session text that follows "
    "on stdin."
)
MESSAGE_ITEMS = {"agent_message", "reasoning"}  # anything else is a tool the model used


def resolve_codex_binary(explicit: Path | None) -> Path | None:
    """An absolute, resolved path from a known location (or --codex-bin). Never a PATH lookup."""
    candidates = [explicit] if explicit else [Path(p).expanduser() for p in KNOWN_CODEX_PATHS]
    for c in candidates:
        if c is not None and c.is_absolute() and c.is_file() and os.access(c, os.X_OK):
            return c.resolve()
    return None


def codex_env(workdir: Path) -> dict[str, str]:
    """An allowlist, never the parent's environment (no API keys or routes can leak in)."""
    env = {
        "HOME": os.environ.get("HOME", str(Path.home())),
        "USER": os.environ.get("USER", ""),
        "PATH": "/usr/bin:/bin",
        "TMPDIR": str(workdir / "tmp"),
        "ONTHAT_RUN": secrets.token_hex(16),
    }
    if lang := os.environ.get("LANG"):
        env["LANG"] = lang
    return env


def codex_login_problem(binary: Path, workdir: Path) -> str | None:
    """Calls go out only on a ChatGPT login (an API-key login would bill a key instead)."""
    prepare_workdir(workdir)
    try:
        out = subprocess.run(
            [str(binary), "login", "status"],
            cwd=workdir,
            env=codex_env(workdir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "codex_cli_unchecked"
    text = (out.stdout + out.stderr).lower()
    if "chatgpt" in text and out.returncode == 0:
        return None
    if "api key" in text:
        return "codex_api_key_login"
    return "codex_not_logged_in"


def build_codex_argv(binary: Path, schema_file: Path, instructions: str) -> list[str]:
    return [
        str(binary), "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
        "--skip-git-repo-check", "-s", "read-only",
        "-c", 'approval_policy="never"', "-c", 'model_reasoning_effort="low"',
        "-m", CODEX_MODEL,
        "--disable", "browser_use", "--disable", "computer_use", "--disable", "apps",
        "--output-schema", str(schema_file), "--json",
        f"{instructions}\n{NO_TOOLS}",
    ]  # fmt: skip


def parse_codex_events(
    returncode: int, stdout: bytes, validate: Callable[[object], object | None] = validate_draft
) -> CallResult:
    final: str | None = None
    for line in stdout.decode("utf-8", "replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or not item.get("type"):
            continue
        if item["type"] not in MESSAGE_ITEMS:
            return CallResult("failed", "tool_used", model=CODEX_MODEL, detail=item["type"][:40])
        if item["type"] == "agent_message" and isinstance(item.get("text"), str):
            final = item["text"]
    if final is None:
        return CallResult(
            "failed", "exit_nonzero" if returncode else "no_result", model=CODEX_MODEL
        )
    try:
        payload = json.loads(final)
    except ValueError:
        return CallResult("failed", "bad_json", model=CODEX_MODEL)
    draft = validate(payload)
    if draft is None:
        return CallResult("failed", "schema", model=CODEX_MODEL)
    return CallResult("ok", None, draft, None, CODEX_MODEL)  # ChatGPT plan usage, no $ cost


def run_codex(
    text: str,
    *,
    codex_bin: Path,
    workdir: Path,
    instructions: str,
    schema_name: str,
    schema_json: str,
    validate: Callable[[object], object | None] = validate_draft,
    timeout_s: float = CALL_TIMEOUT_S,
    grace_s: float = KILL_GRACE_S,
) -> CallResult:
    prepare_workdir(workdir)
    schema_file = workdir / schema_name
    if not schema_file.is_file() or schema_file.read_text() != schema_json:
        schema_file.write_text(schema_json)
        schema_file.chmod(0o600)
    started = time.monotonic()
    try:
        proc = subprocess.Popen(
            build_codex_argv(codex_bin, schema_file, instructions),
            cwd=workdir,
            env=codex_env(workdir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return CallResult("failed", f"start_failed:{type(exc).__name__}")
    try:
        out, _ = proc.communicate(text.encode("utf-8", "replace"), timeout=timeout_s)
    except KeyboardInterrupt:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise
    except subprocess.TimeoutExpired:
        _stop(proc, grace_s)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=grace_s)
        return CallResult("failed", "timeout", seconds=round(time.monotonic() - started, 1))
    result = parse_codex_events(proc.returncode, out, validate)
    seconds = round(time.monotonic() - started, 1)
    return CallResult(
        result.status, result.reason, result.draft, None, result.model, seconds, result.detail
    )
