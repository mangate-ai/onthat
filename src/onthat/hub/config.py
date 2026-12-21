"""Hub config: one flat TOML file whose keys are HubConfig's field names.

`record = "hub+linear"` also keeps every shared item as an Onthat issue in Linear;
its `[linear]` table holds how the hub signs in to Linear (the Onthat app's client id and secret, or
an API key), never shown, logged or put in an error message.
An `[also_ask]` table names a read-only tool of the team's own that onthat_check also has each
laptop's agent ask; Onthat passes only its names, never calls it and holds no credential for it.
`never_share` lists repo patterns (owner/name, * and ? as wildcards) never sent to Onthat: the hub
refuses their items, deletes those it holds at startup, and tells laptops.

`dev` never comes from the file: dev mode accepts a fake identity header, so only the
`--dev` command-line flag turns it on. Unknown keys and wrong types are refused, so a typo
cannot silently fall back to a default.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from onthat.shared import TEAM_KEY_RE, also_ask_bad_key, repo_pattern_ok

RECORD_MODES = ("hub", "hub+linear")


@dataclass(frozen=True)
class LinearConfig:
    api_key: str = field(repr=False)  # a Linear API key with write access, or "" with the app
    team: str  # the team Onthat keeps its issues in, e.g. ENG
    # Onthat's own Linear OAuth app (client credentials), so its writes show as Onthat and not as
    # the key's owner. Both or neither; with them, api_key is "" (a fallback would bring that back).
    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    # Approved work also updates the ticket it is (a comment and a status move): needs the app,
    # whose token can comment as Onthat.
    tickets: bool = False


@dataclass(frozen=True)
class AlsoAsk:
    name: str  # what people call it, e.g. Atlas
    server: str  # its MCP server's name in the agent, e.g. atlas
    tools: tuple[str, ...]  # 1 to 4 of its read-only tools
    install_url: str = ""  # its own install page, linked from the Join page


@dataclass(frozen=True)
class HubConfig:
    db_path: Path
    api_host: str = "127.0.0.1"
    api_port: int = 8787
    web_host: str = "0.0.0.0"
    web_port: int = 8788
    iap_audience: str | None = None
    # The site's own values have no default: the config file must name them (SITE_KEYS).
    # Left empty, as a HubConfig built in code may leave them, they match nothing.
    domain: str = ""  # the team's email domain: only its addresses may sign in
    extra_domains: tuple[str, ...] = ()  # more domains the same team signs in with
    admins: tuple[str, ...] = ()
    timezone: str = "UTC"
    history_weeks: int = 8
    assistant: bool = False
    claude_bin: Path | None = None
    anthropic_api_key: str = field(default="", repr=False)  # the assistant's own Claude API key
    api_url: str = ""  # shown in join commands
    web_origin: str = ""  # POST origin check
    install_source: str = "git+https://github.com/mangate-ai/onthat.git"  # Join page's install
    assistant_workdir: Path = Path("/var/lib/onthat/assistant")
    record: str = "hub"  # or "hub+linear"
    linear: LinearConfig | None = None
    also_ask: AlsoAsk | None = None
    never_share: tuple[str, ...] = ()  # repo patterns never sent to Onthat
    team_repos: tuple[str, ...] = ()  # the team's repo patterns, for Setup's auto-share command
    dev: bool = False

    @property
    def domains(self) -> tuple[str, ...]:
        """Every email domain whose addresses may sign in, lower-cased; empty ones dropped."""
        return tuple(d.lower() for d in (self.domain, *self.extra_domains) if d)

    def today(self, now: datetime) -> date:
        """The team's date for a UTC-aware instant: days are counted in the hub's timezone."""
        return now.astimezone(ZoneInfo(self.timezone)).date()


# File key -> accepted TOML type. Paths are strings in the file.
FILE_KEYS: dict[str, type] = {
    "db_path": str,
    "api_host": str,
    "api_port": int,
    "web_host": str,
    "web_port": int,
    "iap_audience": str,
    "domain": str,
    "extra_domains": list,
    "admins": list,
    "timezone": str,
    "history_weeks": int,
    "assistant": bool,
    "claude_bin": str,
    "anthropic_api_key": str,
    "api_url": str,
    "web_origin": str,
    "install_source": str,
    "assistant_workdir": str,
    "record": str,
    "linear": dict,
    "also_ask": dict,
    "never_share": list,
    "team_repos": list,
}
PATH_KEYS = {"db_path", "claude_bin", "assistant_workdir"}
# Required: a hub cannot guess its own address. The web pages (on with `iap_audience`, or `--dev`)
# also need their address and whose email domain may sign in.
REQUIRED_KEYS = ("db_path", "api_url")
WEB_KEYS = ("domain", "web_origin")
# A DNS name with at least one dot, e.g. example.com.
DOMAIN_RE = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
# An https link the Join page puts in an href: printable ASCII, but no space, quote or bracket.
INSTALL_URL_RE = re.compile(r"https://[!#-&(-;=?-~]{1,300}")
# The API listener also serves /internal/mcp/<token>; only Caddy, on loopback, may front it.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def load_config(path: Path, *, dev: bool = False) -> HubConfig:
    """Raises ValueError naming the bad key (never its value) for a config that won't do."""
    with path.open("rb") as f:
        raw = tomllib.load(f)
    values: dict[str, object] = {}
    for key, value in raw.items():
        expected = FILE_KEYS.get(key)
        if expected is None:
            raise ValueError(f"unknown hub config key: {key}")
        # bool is an int subclass: a port of `true` is still the wrong type.
        if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
            raise ValueError(f"wrong type for hub config key: {key}")
        values[key] = Path(value) if key in PATH_KEYS else value
    for key in REQUIRED_KEYS + (WEB_KEYS if dev or "iap_audience" in values else ()):
        if key not in values:
            raise ValueError(f"missing hub config key: {key}")
    key = values.get("anthropic_api_key", "")
    if key and (not key.isprintable() or key != key.strip()):
        raise ValueError("wrong value for hub config key: anthropic_api_key")
    if values.get("assistant") and not key:
        raise ValueError("missing hub config key: anthropic_api_key")
    if "domain" in values and not DOMAIN_RE.fullmatch(values["domain"]):
        raise ValueError("wrong value for hub config key: domain")
    if "extra_domains" in values:
        extra = values["extra_domains"]
        if not all(isinstance(d, str) and DOMAIN_RE.fullmatch(d) for d in extra):
            raise ValueError("wrong value for hub config key: extra_domains")
        values["extra_domains"] = tuple(extra)
    if "admins" in values:
        admins = values["admins"]
        if not all(isinstance(a, str) and "@" in a for a in admins):
            raise ValueError("wrong type for hub config key: admins")
        values["admins"] = tuple(a.strip().lower() for a in admins)
    # --dev binds both listeners to 127.0.0.1 whatever the file says.
    if not dev and values.get("api_host", HubConfig.api_host) not in LOOPBACK_HOSTS:
        raise ValueError("wrong value for hub config key: api_host")
    # Shown inside a shell command on the Join page: one word, printable, not overlong.
    # pasted into a shell: only what a git URL or package name needs, no shell metacharacters
    if not re.fullmatch(
        r"[A-Za-z0-9@:/._+=~%-]{1,200}", values.get("install_source", HubConfig.install_source)
    ):
        raise ValueError("wrong value for hub config key: install_source")
    if values.get("history_weeks", 0) < 0:
        raise ValueError("wrong value for hub config key: history_weeks")
    try:
        ZoneInfo(values.get("timezone", HubConfig.timezone))
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError("wrong value for hub config key: timezone") from e
    if values.get("record", "hub") not in RECORD_MODES:
        raise ValueError("wrong value for hub config key: record")
    if "linear" in values:
        values["linear"] = _linear(values["linear"])
    elif values.get("record") == "hub+linear":
        raise ValueError("missing hub config key: linear")
    if "also_ask" in values:
        values["also_ask"] = _also_ask(values["also_ask"])
    if not all(repo_pattern_ok(p) for p in values.get("never_share", [])):
        raise ValueError("wrong value for hub config key: never_share")
    values["never_share"] = tuple(values.get("never_share", []))
    if not all(repo_pattern_ok(p) for p in values.get("team_repos", [])):
        raise ValueError("wrong value for hub config key: team_repos")
    values["team_repos"] = tuple(values.get("team_repos", []))
    return HubConfig(**values, dev=dev)


LINEAR_KEYS = ("api_key", "client_id", "client_secret", "team", "ticket_prefixes", "tickets")


def _linear(raw: dict) -> LinearConfig:
    """The [linear] table: every key named, each checked, no secret's value ever quoted. It signs
    in as Onthat's own app (client_id and client_secret) or with api_key, never both: half an app
    or an app beside a key is refused. `ticket_prefixes`, from before Onthat kept its own issues,
    is accepted and ignored. `tickets` needs the app."""
    for key in raw:
        if key not in LINEAR_KEYS:
            raise ValueError(f"unknown hub config key: linear.{key}")
    app = "client_id" in raw or "client_secret" in raw
    for key in ("client_id", "client_secret", "team") if app else ("api_key", "team"):
        if key not in raw:
            raise ValueError(f"missing hub config key: linear.{key}")
    if app and "api_key" in raw:
        raise ValueError("hub config key linear.api_key goes with no client_id or client_secret")
    for key in ("client_id", "client_secret") if app else ("api_key",):
        value = raw[key]
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"wrong value for hub config key: linear.{key}")
    team = raw["team"]
    if not isinstance(team, str) or not TEAM_KEY_RE.fullmatch(team):
        raise ValueError("wrong value for hub config key: linear.team")
    tickets = raw.get("tickets", False)
    if not isinstance(tickets, bool):
        raise ValueError("wrong value for hub config key: linear.tickets")
    if tickets and not app:
        raise ValueError("hub config key linear.tickets needs client_id and client_secret")
    if app:
        client = raw["client_id"].strip(), raw["client_secret"].strip()
        return LinearConfig("", team, *client, tickets)
    return LinearConfig(raw["api_key"].strip(), team)


def _also_ask(raw: dict) -> AlsoAsk:
    """The [also_ask] table: name, server and tools, and optionally install_url."""
    for key in raw:
        if key not in ("name", "server", "tools", "install_url"):
            raise ValueError(f"unknown hub config key: also_ask.{key}")
    for key in ("name", "server", "tools"):
        if key not in raw:
            raise ValueError(f"missing hub config key: also_ask.{key}")
    if (bad := also_ask_bad_key(raw)) is not None:
        raise ValueError(f"wrong value for hub config key: also_ask.{bad}")
    url = raw.get("install_url", "")
    if not isinstance(url, str) or (url and not INSTALL_URL_RE.fullmatch(url)):
        raise ValueError("wrong value for hub config key: also_ask.install_url")
    return AlsoAsk(raw["name"], raw["server"], tuple(raw["tools"]), url)
