import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fake_claude import ACCOUNT, make_fake_claude

from onthat.guard import (
    HeadlessAccount,
    api_key_problem,
    headless_problem,
    read_headless_account,
    resolve_claude_binary,
    route_problem,
    session_problem,
    session_route_problem,
    settings_problem,
    signature_problem,
    terms_problem,
)
from onthat.session import Session

EMAIL = "dev@example.test"
GOOD = HeadlessAccount(True, "claude.ai", "firstParty", org_id="org-2222", status_email=EMAIL,
                       account_uuid="acct-1111", org_uuid="org-2222", email=EMAIL,
                       organization_type="claude_team")  # fmt: skip


def _config(tmp_path: Path, settings: dict | None = None) -> Path:
    config = tmp_path / "claude-config"
    config.mkdir(exist_ok=True)
    (config / ".claude.json").write_text(json.dumps({"oauthAccount": ACCOUNT}))
    if settings is not None:
        (config / "settings.json").write_text(json.dumps(settings))
    return config


@pytest.mark.parametrize(
    ("mode", "settings", "problem"),
    [
        ("logged_out", None, "cli_not_logged_in"),
        ("api_key", None, "cli_api_key_present"),
        ("ok", {"apiKeyHelper": "/bin/echo"}, "settings_api_key_helper"),
    ],
)
def test_the_login_is_read_from_the_cli_and_its_settings(tmp_path, mode, settings, problem):
    config = _config(tmp_path, settings)
    fake = make_fake_claude(tmp_path / "bin", mode)
    h = read_headless_account(fake, workdir=tmp_path / "w", config_dir=config, home=tmp_path)
    assert headless_problem(h) == problem


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ({"env": {"ALL_PROXY": "socks5://127.0.0.1:1080"}}, "settings_env_route"),
        ({"env": {"AWS_PROFILE": "other"}}, "settings_env_route"),
        ({"env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "true"}}, "settings_env_switch"),
    ],
)
def test_settings_problem_rules(tmp_path, settings, problem):
    assert settings_problem(_config(tmp_path, settings)) == problem


@pytest.mark.parametrize(
    ("change", "allow_consumer", "problem"),
    [
        ({"auth_method": "console"}, False, "cli_not_oauth"),
        ({"api_provider": "bedrock"}, False, "cli_not_first_party"),
        ({"account_uuid": None}, False, "cli_account_unknown"),
        ({"org_id": "other"}, False, "cli_org_inconsistent"),
        ({"status_email": "x@y.test"}, False, "cli_email_inconsistent"),
        ({"organization_type": "claude_max"}, False, "cli_not_commercial_plan"),
        ({"organization_type": "claude_pro"}, True, None),
    ],
)
def test_the_login_must_be_first_party_oauth_on_a_commercial_plan(change, allow_consumer, problem):
    h = replace(GOOD, **change)
    assert (headless_problem(h) or terms_problem(h, allow_consumer=allow_consumer)) == problem


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({}, None),
        ({"logged_in": False}, "cli_not_logged_in"),
        ({"auth_method": "claude.ai"}, "cli_not_api_key"),  # a person's own Claude login
        ({"api_provider": "bedrock"}, "cli_not_first_party"),
        ({"settings_problem": "settings_env_route"}, "settings_env_route"),
    ],
)
def test_the_hubs_assistant_must_be_using_its_api_key(change, problem):
    by_key = HeadlessAccount(True, "api_key", "firstParty", api_key_source=True)
    assert api_key_problem(replace(by_key, **change)) == problem


@pytest.mark.parametrize(
    ("account", "org", "assert_same", "problem"),
    [
        ("acct-1111", "org-2222", False, None),
        ("acct-1111", "org-9999", False, "org_mismatch"),
    ],
)
def test_session_side_rules(account, org, assert_same, problem):
    s = Session("claude", "s", Path("s.jsonl"), account_uuid=account, org_uuid=org)
    assert session_problem(s, GOOD, assert_same=assert_same) == problem


def test_a_project_route_blocks_the_session_but_its_switches_do_not(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".git").mkdir()
    session = Session(vendor="claude", session_id="s", path=Path("s"), cwd=str(repo / "app"))
    switched = _config(tmp_path, {"env": {"ENABLE_CLAUDEAI_MCP_SERVERS": "true"}})
    assert session_route_problem(session) is None and route_problem(switched) is None

    (repo / ".claude" / "settings.local.json").write_text(json.dumps({"apiKeyHelper": "x"}))
    assert session_route_problem(session) == "session_settings_api_key_helper"


def test_binary_resolution(tmp_path):
    assert resolve_claude_binary(make_fake_claude(tmp_path / "bin", "ok")) is not None
    assert resolve_claude_binary(tmp_path / "missing") is None


@pytest.mark.skipif(sys.platform != "darwin", reason="codesign is macOS only")
def test_only_anthropic_signed_binaries_pass_on_macos(tmp_path):
    assert signature_problem(make_fake_claude(tmp_path, "ok")) == "signature_invalid"  # unsigned
    assert signature_problem(Path("/bin/ls")) == "signature_team_mismatch"  # Apple, not Anthropic


@pytest.mark.skipif(sys.platform == "darwin", reason="the Linux rule")
def test_writable_binary_is_refused_on_linux(tmp_path):
    fake = make_fake_claude(tmp_path, "ok", private=True)
    assert signature_problem(fake) is None
    fake.chmod(0o775)
    assert signature_problem(fake) == "binary_group_or_world_writable"
