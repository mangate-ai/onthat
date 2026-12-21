"""The same-account guard and binary identity.

Conservative: a call goes out only when the CLI is an OAuth login on the first-party route,
on a commercial plan, with no API key or route override in play, and the session's recorded
account matches the login. A session with no recorded account is seed-only unless the owner
asserts otherwise; a consumer plan is seed-only unless the owner allows it.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from onthat.digest import repo_root
from onthat.session import Session
from onthat.summarize import child_env, prepare_workdir

CLAUDE_TEAM_ID = "Q6L2SF6YDW"  # Anthropic PBC, as codesign shows it
KNOWN_CLAUDE_PATHS = ("~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude")
# Settings-file env keys that can change the account or route the CLI uses,
# matched by prefix or suffix so a key missing from a fixed list cannot slip through.
ROUTE_KEY_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_USE_", "AWS_", "CLOUD_ML_", "VERTEX_")
ROUTE_KEY_SUFFIXES = ("_PROXY",)
ROUTE_KEYS_EXACT = ("CLAUDE_CODE_OAUTH_TOKEN",)
FIXED_SWITCHES = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
SETTINGS_FILES = ("settings.json", "settings.local.json")
AUTH_STATUS_TIMEOUT_S = 30.0  # `claude auth status`: the login check before every call
# oauthAccount.organizationType values the 2.1.274 binary maps to a Team or Enterprise
# subscription (PROVEN (local), binary strings: claude_max, claude_pro, claude_team,
# claude_enterprise). Anything else, or no value, is treated as consumer terms.
COMMERCIAL_ORG_TYPES = frozenset({"claude_team", "claude_enterprise"})


def resolve_claude_binary(explicit: Path | None) -> Path | None:
    """An absolute, resolved path from a known location (or --claude-bin). Never a PATH lookup."""
    candidates = [explicit] if explicit else [Path(p).expanduser() for p in KNOWN_CLAUDE_PATHS]
    for candidate in candidates:
        real = candidate.expanduser().resolve()
        if real.is_file() and os.access(real, os.X_OK):
            return real
    return None


def team_id_from_codesign(output: str) -> str | None:
    match = re.search(r"^TeamIdentifier=(\S+)$", output, re.M)
    return match.group(1) if match else None


def signature_problem(binary: Path) -> str | None:
    if sys.platform == "darwin":
        verify = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--strict", str(binary)], capture_output=True
        )
        if verify.returncode != 0:
            return "signature_invalid"
        info = subprocess.run(
            ["/usr/bin/codesign", "-dv", "--verbose=2", str(binary)], capture_output=True, text=True
        )
        if team_id_from_codesign(info.stderr) != CLAUDE_TEAM_ID:
            return "signature_team_mismatch"
        return None
    if binary.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "binary_group_or_world_writable"
    return None


@dataclass(frozen=True)
class HeadlessAccount:
    logged_in: bool
    auth_method: str | None = None
    api_provider: str | None = None
    api_key_source: bool = False
    org_id: str | None = None  # `claude auth status` orgId (= oauthAccount.organizationUuid)
    status_email: str | None = None  # `claude auth status` email (= oauthAccount.emailAddress)
    account_uuid: str | None = None  # <config>/.claude.json oauthAccount
    org_uuid: str | None = None
    email: str | None = None
    organization_type: str | None = None
    billing_type: str | None = None
    settings_problem: str | None = None


def _read_json(path: Path) -> dict:
    try:
        obj = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _env(settings: dict) -> dict:
    return settings["env"] if isinstance(settings.get("env"), dict) else {}


def is_route_key(key: str) -> bool:
    k = key.upper()
    return (
        k.startswith(ROUTE_KEY_PREFIXES) or k.endswith(ROUTE_KEY_SUFFIXES) or k in ROUTE_KEYS_EXACT
    )


def route_problem(settings_dir: Path) -> str | None:
    """A settings directory that sets a credential helper or a route or credential key."""
    for name in SETTINGS_FILES:
        settings = _read_json(settings_dir / name)
        if "apiKeyHelper" in settings:
            return "settings_api_key_helper"
        if any(is_route_key(key) for key in _env(settings)):
            return "settings_env_route"
    return None


def settings_problem(settings_dir: Path) -> str | None:
    """The CLI's own settings: a route problem, or a fixed switch set to another value."""
    if problem := route_problem(settings_dir):
        return problem
    for name in SETTINGS_FILES:
        env = _env(_read_json(settings_dir / name))
        if any(key in env and str(env[key]) != value for key, value in FIXED_SWITCHES.items()):
            return "settings_env_switch"
    return None


def read_headless_account(
    claude_bin: Path,
    *,
    workdir: Path,
    config_dir: Path | None,
    home: Path,
    timeout_s: float = AUTH_STATUS_TIMEOUT_S,
    api_key: str = "",
) -> HeadlessAccount:
    """`claude auth status` run with the call's own environment and directory (HOME is `home`,
    the same one the cached account is read from), plus that login's cached account. With an
    `api_key`, the CLI is given it as the call will be. Reads key names listed here only; never
    prints values."""
    prepare_workdir(workdir)
    try:
        proc = subprocess.run(
            [str(claude_bin), "auth", "status"],
            cwd=workdir,
            env=child_env(workdir, config_dir, home)
            | ({"ANTHROPIC_API_KEY": api_key} if api_key else {}),
            capture_output=True,
            timeout=timeout_s,
        )
        status = json.loads(proc.stdout)  # printed on exit 0 and exit 1 alike
    except (OSError, subprocess.TimeoutExpired, ValueError):
        status = {}
    if not isinstance(status, dict):
        status = {}
    oauth = _read_json((config_dir or home) / ".claude.json").get("oauthAccount")
    oauth = oauth if isinstance(oauth, dict) else {}
    return HeadlessAccount(
        logged_in=status.get("loggedIn") is True,
        auth_method=status.get("authMethod"),
        api_provider=status.get("apiProvider"),
        api_key_source="apiKeySource" in status,
        org_id=status.get("orgId"),
        status_email=status.get("email"),
        account_uuid=oauth.get("accountUuid"),
        org_uuid=oauth.get("organizationUuid"),
        email=oauth.get("emailAddress"),
        organization_type=oauth.get("organizationType"),
        billing_type=oauth.get("billingType"),
        settings_problem=settings_problem(config_dir or home / ".claude"),
    )


def headless_problem(h: HeadlessAccount) -> str | None:
    if not h.logged_in:
        return "cli_not_logged_in"
    if h.auth_method != "claude.ai":
        return "cli_not_oauth"
    if h.api_provider != "firstParty":
        return "cli_not_first_party"
    if h.api_key_source:
        return "cli_api_key_present"
    if h.settings_problem:
        return h.settings_problem
    if not h.account_uuid or not h.org_uuid:
        return "cli_account_unknown"
    # The status must name the same org and email as the cached login Onthat compares against;
    # a missing value means the CLI may be reading another login, so it fails too.
    if h.org_id != h.org_uuid:
        return "cli_org_inconsistent"
    if not h.status_email or h.status_email != h.email:
        return "cli_email_inconsistent"
    return None


def api_key_problem(h: HeadlessAccount) -> str | None:
    """The hub's assistant answers a whole team, so it calls Claude with the hub's own API key and
    never through a person's Claude plan: the CLI must be using the key it was given."""
    if not h.logged_in:
        return "cli_not_logged_in"
    if h.auth_method != "api_key":
        return "cli_not_api_key"
    if h.api_provider != "firstParty":
        return "cli_not_first_party"
    return h.settings_problem


def terms_problem(h: HeadlessAccount, *, allow_consumer: bool) -> str | None:
    """Commercial terms: consumer or unknown plans get no call unless allowed."""
    if allow_consumer or h.organization_type in COMMERCIAL_ORG_TYPES:
        return None
    return "cli_not_commercial_plan"


def session_problem(session: Session, h: HeadlessAccount, *, assert_same: bool) -> str | None:
    if session.account_uuid is None and session.org_uuid is None:
        return None if assert_same else "session_account_unknown"
    if session.account_uuid != h.account_uuid:
        return "account_mismatch"
    if session.org_uuid != h.org_uuid:
        return "org_mismatch"
    return None


def session_route_problem(session: Session) -> str | None:
    """A route or credential set in the session's own project settings: the session ran on
    a route this replay cannot reproduce, so it gets no call."""
    dirs = {repo_root(session.cwd), Path(session.cwd) if session.cwd else None} - {None}
    for d in sorted(dirs):
        if problem := route_problem(d / ".claude"):
            return "session_" + problem
    return None


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return "(none)"
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"
