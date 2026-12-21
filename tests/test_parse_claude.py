import pytest
from builders import (
    NOW,
    c_user,
    claude_session,
    codex_thread,
    write_jsonl,
    x_meta,
    x_rec,
    x_user_item,
)

from onthat.parse_claude import parse_claude
from onthat.parse_codex import parse_codex

# Literal on purpose: iterating the module's own tuple would pass after a tag is deleted.
CLAUDE_TAGS = ("system-reminder task-notification command-name command-message command-args "
               "local-command-stdout local-command-stderr local-command-caveat bash-input "
               "bash-stdout bash-stderr user-prompt-submit-hook").split()  # fmt: skip
CODEX_TAGS = ("environment_context user_instructions recommended_plugins task-notification "
              "turn_aborted subagent_notification send_user_message_question_reply "
              "image").split()  # fmt: skip
CODEX_INJECTED = (
    [f"<{t}>INJECTED</{t}>" for t in CODEX_TAGS]
    + [f"</{t}>" for t in CODEX_TAGS]
    + [
        "# AGENTS.md instructions for /work/demo-app\n\nINJECTED",
        "# Files mentioned by the user:\n\n## notes.md: /work/demo-app/notes.md\nINJECTED",
    ]
)
NEVER_KEPT = ("ASSISTANT-TEXT TOOL-OUTPUT INJECTED-NOTIFICATION META-TEXT SIDECHAIN-TEXT "
              "COMPACT-SUMMARY SYSTEM-SOURCED REMINDER QUEUED LAST-PROMPT FILE-CONTENT "
              "BASH-COMMAND /rename VIEW-STATE AGENTS-BODY <cwd> BROWSER-STATE INJECTED "
              "BASE-INSTRUCTIONS").split() + ["Request interrupted"]  # fmt: skip


def _claude(tmp_path, records):
    return parse_claude(write_jsonl(tmp_path / "s.jsonl", records))


def _codex(tmp_path, records):
    return parse_codex(write_jsonl(tmp_path / "rollout.jsonl", records), {})


def test_only_human_prompts_are_kept_in_order(tmp_path):
    claude, codex = _claude(tmp_path, claude_session()), _codex(tmp_path, codex_thread())
    assert [p.text for p in claude.prompts] == [
        "Round replay times down to the hour",
        "Also cover the review file",
        "Now make the tests pass",
        "Ship the review page",
    ]
    assert [p.text for p in codex.prompts] == [
        "Fix the upload retry dropping the last chunk",
        "Now check the page again",
    ]
    kept = " ".join(p.text for s in (claude, codex) for p in s.prompts) + claude.seed.text
    for marker in NEVER_KEPT:
        assert marker not in kept, marker
    assert _claude(tmp_path, [c_user("x", NOW, isMeta=True)]) is None


@pytest.mark.parametrize("tag", CLAUDE_TAGS)
def test_every_injected_claude_tag_is_dropped(tmp_path, tag):
    records = [c_user("Keep this prompt", NOW), c_user(f"<{tag}>INJECTED</{tag}>", NOW)]
    assert [p.text for p in _claude(tmp_path, records).prompts] == ["Keep this prompt"]


@pytest.mark.parametrize("text", CODEX_INJECTED)
@pytest.mark.parametrize("as_event", [False, True])  # response items, or user_message events
def test_every_injected_codex_item_is_dropped(tmp_path, text, as_event):
    def turn(t: str) -> dict:
        if as_event:
            return x_rec("event_msg", NOW, {"type": "user_message", "message": t})
        return x_user_item(NOW, t)

    records = [x_meta(NOW), turn("Keep this prompt"), turn(text)]
    assert [p.text for p in _codex(tmp_path, records).prompts] == ["Keep this prompt"]


@pytest.mark.parametrize(
    "meta",
    [
        x_meta(NOW, thread_source="guardian_review"),
        x_meta(NOW, thread_source="subagent"),
        x_meta(NOW, thread_source=None, source={"subagent": {"parent": "p"}}),
    ],
)
def test_guardian_and_subagent_threads_are_skipped(tmp_path, meta):
    assert _codex(tmp_path, [meta] + codex_thread()[1:]) is None
