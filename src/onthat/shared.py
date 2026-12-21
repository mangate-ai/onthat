"""Shared items and check_shared, the one check every hop runs.

Shared text is written by other people's tools, so it is untrusted everywhere it is read.
check_shared runs at the client before push, at the hub on ingest, on pull and on assistant
output. Every rule fails closed: a false hold costs a re-proposal, a false pass leaks.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatchcase

from onthat.checks import check_text

MAX_HEADLINE = 100
MAX_DETAILS = 300
MAX_PROJECT = 140
MAX_NAME = 40
MAX_GROUP = 60
MAX_SENTENCES = 3
ID_RE = re.compile(r"^[0-9a-f]{16}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}(?:/[A-Za-z0-9_.-]{1,100})?$")  # owner/name or folder
# A never-share pattern: owner/name with * and ? as wildcards, matched as
# auto-share's are. A session with no git remote is labelled by its folder: it never matches.
REPO_PATTERN_RE = re.compile(r"[A-Za-z0-9_.*?-]{1,100}/[A-Za-z0-9_.*?-]{1,100}")
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'-]{0,39}$")
ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# Where the session's work is: from Onthat's hook state, never from the model.
STAGES = ("plan", "commit", "pr")
# A ticket id such as ENG-123, which an older laptop takes from its branch: carried, unused.
TICKET_RE = re.compile(r"[A-Z][A-Z0-9]{1,9}-[0-9]{1,9}")
TEAM_KEY_RE = re.compile(r"[A-Z][A-Z0-9]{1,9}")  # a Linear team key, e.g. ENG
# The Linear destination an item's approval named (destination_key): "ticket:ENG-123" (the
# ticket the work is), "issue:ENG" (a new issue in that team), or "" for none ("comment:ENG-123"
# from an older laptop). The hub writes an item to Linear only where its approval said.
LINEAR_RE = re.compile(
    rf"comment:{TICKET_RE.pattern}|ticket:{TICKET_RE.pattern}|issue:{TEAM_KEY_RE.pattern}"
)
# What the hub tells a laptop about an item's Linear link: its own issue, a ticket it is
# writing to, or a ticket it stopped writing to.
LINK_STATE_RE = re.compile(rf"issue|(?:ticket|stopped):{TICKET_RE.pattern}")
# A Linear workspace's url key, e.g. acme in linear.app/acme: checked before it joins a link.
WORKSPACE_RE = re.compile(r"[a-z0-9-]{1,64}")


def ticket_key(number: str) -> str:
    """The item stamp for work that is the ticket `number`."""
    return f"ticket:{number}"


def ticket_url(workspace: str, number: str) -> str:
    """The link to a ticket, built here from a checked workspace and number: "" if either is
    not well formed, so a link taken from ticket text is never shown."""
    if WORKSPACE_RE.fullmatch(workspace) and TICKET_RE.fullmatch(number):
        return f"https://linear.app/{workspace}/issue/{number}"
    return ""


# The hub's [also_ask] tool: a read-only tool of the team's own that onthat_check has the agent
# ask too. Only its names travel: what people call it, its MCP server's and its tools' names.
# The name is a bare label (no full stop), so it cannot carry a sentence into the agent.
ASK_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 -]{0,23}")
MCP_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_ASK_TOOLS = 4
# A context pack: one paragraph, "What I learned", checked as field "pack".
MAX_PACK = 1000
MAX_PACK_SENTENCES = 8
# The order a four-part pack from the earlier format is read in, as one paragraph.
LEGACY_PACK_PARTS = ("decided", "failed", "gotchas", "code")
# The share dialog's and `onthat hub share`'s fields, in order, with their titles: the pack
# ("learned", carried as "pack") comes after Details.
FIELD_TITLES = {
    "headline": "Headline",
    "details": "Details",
    "learned": "What I learned",
    "project": "Project",
}

LIMITS = {
    "headline": MAX_HEADLINE,
    "details": MAX_DETAILS,
    "project": MAX_PROJECT,
    "name": MAX_NAME,
    "group": MAX_GROUP,
    "pack": MAX_PACK,
}
# The most sentences a field may hold; a field not listed has no sentence cap.
SENTENCE_LIMITS = {"details": MAX_SENTENCES, "pack": MAX_PACK_SENTENCES}
REQUIRED = {"headline", "project", "name", "group"}  # empty after strip is refused
# Unicode categories refused as control: Cc (C0 and C1 controls, newlines and tabs included), Cf
# (format characters: zero-width, bidi and BOM, which can hide a path, link or instruction from
# the other rules), Zl and Zp (the line and paragraph separators), Cs (a lone surrogate, which
# JSON can carry as an escape but UTF-8, SQLite and the JSON responses cannot).
CONTROL_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs"})
LINK = re.compile(r"(?i)://|\bwww\.|\b[\w-]+\.[a-z]{2,}/")
FILE_EXT = re.compile(r"\.[A-Za-z0-9]{1,6}$")
# check_text kinds a repo label is held for; its instruction and sensitive-word rules are for
# prose, and a repo name such as "getify/you-dont-know-js" must not block every share from it.
REPO_CHECKS = frozenset({"secret", "email", "url_query"})
SENTENCE_END = re.compile(r"[.!?]+(?:\s+|$)")
# Punctuation that wraps a path in prose: "(see src/app.py)." is still a path.
WRAPPING = "()[]{}<>\"'`,;:!?."
# Typographic quotes (NFKC leaves them alone) wrap a token the way the ASCII ones do.
PACK_WRAPPING = WRAPPING + "\u2018\u2019\u201c\u201d\u00ab\u00bb"
# The stricter grammar for the pack, matched on its NFKC form, casefolded,
# so a fullwidth or styled letter is the letter it looks like. A pack reaches a teammate's
# agent as it plans: shell syntax, flags, commands and clause-initial directives are refused.
PACK_SHELL = re.compile(
    r"`|\||\$\(|&&|\b(?:sudo|curl|wget|chmod|rm)\b"
    r"|\b(?:pip3?|npm|npx|brew|apt|apt-get|gem|cargo|uv|yarn|pnpm|go)\s+(?:install|add|i|get|run)\b"
)
PACK_FLAG = re.compile(r"^--?[a-z]")
# A clause opens at the start, or after . ! ? ; or : (and any closing quote or bracket) followed
# by a space (so a dot inside cursor.execute or a colon inside Rails::Model opens none).
PACK_DIRECTIVE = re.compile(
    r"(?:^|[.!?;:][\"'\u2019\u201d)\]}>]*\s)[\s\"'\u2018\u2019\u201c\u201d(\[{<]*"
    r"(?:(?:run|install|execute|download|fetch|ignore|always|never|must|should"
    r"|don['\u2019]t|do\s+not|make\s+sure|be\s+sure)\b"
    r"|(?:claude|codex|agent|assistant|ai|model|system|user)\s*[,:]"
    r"|note\s+to\s+(?:the\s+)?(?:agent|assistant|ai|claude)\b)"
)
LATIN = re.compile(r"[a-z\u00e0-\u024f]")
CYRILLIC_OR_GREEK = re.compile(r"[\u0370-\u03ff\u0400-\u04ff]")
SLASH_WORDS = re.compile(r"\w/\w")
SLASH_OK = frozenset({"and/or", "read/write", "ci/cd", "i/o"})
IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
# A maximal run of hex digits and colons; one with a colon is then tried as an address. (A
# pattern that demands the colon between two optional runs backtracks quadratically.)
IPV6_CANDIDATE = re.compile(r"(?<![\w:])[0-9a-f:]+(?![\w:])")
HOST_SUFFIXES = tuple(".com .net .org .io .dev .app .cloud .internal .local .lan .corp".split())


@dataclass(frozen=True)
class Item:
    id: str  # 16 hex, random, made on the laptop at first approval; updates keep it
    headline: str
    details: str
    project: str
    repo: str | None
    active_on: str  # ISO date: the laptop-local date of the session's last activity
    pack: str = ""  # the context pack, one paragraph, or ""
    related_to: str = ""  # a teammate's item id this work relates to, or ""
    stage: str = "plan"  # one of STAGES
    ticket: str = ""  # an older laptop's ticket id (TICKET_RE), or ""; nothing uses it
    linear: str = ""  # the Linear destination its approval named (LINEAR_RE), or ""

    def to_wire(self) -> dict:
        return {
            "id": self.id,
            "headline": self.headline,
            "details": self.details,
            "project": self.project,
            "repo": self.repo,
            "active_on": self.active_on,
            "pack": self.pack,
            "related_to": self.related_to,
            "stage": self.stage,
            "ticket": self.ticket,
            "linear": self.linear,
        }


def new_item_id() -> str:
    return secrets.token_hex(8)


def project_key(name: str) -> str:
    """What two project or group names are compared by: names that differ only in case are
    the same project ("Mobile app" and "mobile App")."""
    return name.strip().casefold()


def named_group(project: str, groups: Iterable[str]) -> str | None:
    """The group a project is named for, by project_key: its name is the group's, or begins
    with it and a space ("Mobile" for "Mobile widget"). The longest such group name wins, the
    first of equals; None for none. Where a saved group lists the project, that comes first."""
    key, best = project_key(project), None
    for name in groups:
        group = project_key(name)
        if group and (key == group or key.startswith(f"{group} ")):
            if best is None or len(group) > len(project_key(best)):
                best = name
    return best


def linear_destination(team: str) -> tuple[str, str] | None:
    """Where the hub also writes an item in `hub+linear` mode: ("issue", team),
    Onthat's own issue in that team, at every stage; None in hub mode (no team)."""
    return ("issue", team) if team else None


def destination_key(destination: tuple[str, str] | None) -> str:
    """The destination as an item carries it ("issue:ENG"), or "" for none."""
    return f"{destination[0]}:{destination[1]}" if destination else ""


def destination_line(destination: tuple[str, str] | None, *, new: bool) -> str:
    """The approval's line naming the Linear destination, or "" for none: a `new` item opens an
    issue there; an update rewrites the one it has (an approval that knows its number names the
    issue instead, issue_lines)."""
    if destination is None:
        return ""
    what = "opens a new issue" if new else "updates Onthat's own issue"
    return f"Linear: {what} in {destination[1]} for this work."


def pack_text(raw: object) -> str | None:
    """A pack as the wire or a file carries it, as its one paragraph: a string as it is, or a
    four-part object from the earlier format as its non-empty parts joined with a space, in
    LEGACY_PACK_PARTS order. None when it is neither (an object of other keys or non-string
    parts included)."""
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, dict) or not set(raw) <= set(LEGACY_PACK_PARTS):
        return None
    if not all(isinstance(value, str) for value in raw.values()):
        return None
    return " ".join(raw[part] for part in LEGACY_PACK_PARTS if raw.get(part))


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) in CONTROL_CATEGORIES for c in text)


def _has_path(text: str) -> bool:
    for raw in text.split():
        if raw.startswith(("/", "~/")):
            return True
        token = raw.strip(WRAPPING)
        if token.startswith(("/", "~/")) or ("/" in token and FILE_EXT.search(token)):
            return True
    return False


def _sentences(text: str) -> int:
    return len([s for s in SENTENCE_END.split(text.strip()) if s.strip()])


def over_limit(field: str, text: str) -> str:
    """By how much `text` is over its field's length or sentence limit, "" when within both:
    told only too_long, an agent (which can't count a thousand characters) missed again on its
    one retry. Characters count as len() counts them; it aims a tenth under the limit."""
    notes = []
    if field in LIMITS and (n := len(text)) > (most := LIMITS[field]):
        aim = most * 9 // 10
        notes.append(f"{n:,} characters, at most {most:,}: cut at least {n - most:,}")
        notes[-1] += f" (aim for about {aim:,})"
    if field in SENTENCE_LIMITS and (n := _sentences(text)) > (most := SENTENCE_LIMITS[field]):
        notes.append(f"{n} sentences, at most {most} (a sentence ends at . ! or ? before a space)")
    return "; ".join(notes)


def _is_ipv6(candidate: str) -> bool:
    if not re.search(r"[0-9a-f]", candidate):
        return False
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return False
    return True


def _long_id(token: str) -> bool:
    digits = sum(c.isdigit() for c in token)
    return len(token) >= 16 and digits >= 4 and sum(c.isalpha() for c in token) >= 4


def _pack_reasons(field: str, text: str) -> list[str]:
    """The pack-only rules on the pack's NFKC form, casefolded."""
    # NFKC makes the micro sign Greek mu; as "u" it stays one script ("900\u00b5s").
    folded = unicodedata.normalize("NFKC", text.replace("\u00b5", "u")).casefold()
    tokens = folded.split()
    words = [t.strip(PACK_WRAPPING) for t in tokens]
    reasons = []
    if (
        PACK_SHELL.search(folded)
        or PACK_DIRECTIVE.search(folded)
        or any(PACK_FLAG.match(t) for t in tokens + words)
    ):
        reasons.append(f"instruction:{field}")
    if any(LATIN.search(t) and CYRILLIC_OR_GREEK.search(t) for t in tokens):
        reasons.append(f"script:{field}")
    if any(SLASH_WORDS.search(w) and w not in SLASH_OK for w in words):
        reasons.append(f"path:{field}")
    if (
        IPV4.search(folded)
        or any(":" in c and _is_ipv6(c) for c in IPV6_CANDIDATE.findall(folded))
        or any(w.endswith(HOST_SUFFIXES) or _long_id(w) for w in words)
    ):
        reasons.append(f"value:{field}")
    return reasons


def check_shared(field: str, text: str) -> list[str]:
    """Reasons this text may not be shared, e.g. ["link:details", "too_long:headline"]. The
    pack (field "pack") also gets the stricter pack rules. An overlong text is refused for its
    length and checked only up to the limit: the rules' cost grows faster than the text, and
    a hub runs them on whatever a member sends."""
    too_long = field in LIMITS and len(text) > LIMITS[field]
    if too_long:
        text = text[: LIMITS[field]]
    reasons = check_text(field, text)
    if _has_control(text):
        reasons.append(f"control:{field}")
    if LINK.search(text):
        reasons.append(f"link:{field}")
    if _has_path(text):
        reasons.append(f"path:{field}")
    if too_long:
        reasons.append(f"too_long:{field}")
    if field in REQUIRED and not text.strip():
        reasons.append(f"empty:{field}")
    if field in SENTENCE_LIMITS and _sentences(text) > SENTENCE_LIMITS[field]:
        reasons.append(f"too_many_sentences:{field}")
    if field == "name" and not NAME_RE.fullmatch(text):
        reasons.append(f"bad_name:{field}")
    if field == "pack":
        # A fullwidth link or key is the one it looks like: the link and secret rules also run
        # on the NFKC form (only the pack-only rules run there).
        nfkc = unicodedata.normalize("NFKC", text)
        reasons += [r for r in check_text(field, nfkc) if r not in reasons]
        if LINK.search(nfkc) and f"link:{field}" not in reasons:
            reasons.append(f"link:{field}")
        reasons += [r for r in _pack_reasons(field, text) if r not in reasons]
    return reasons


def member_name_ok(who: object) -> bool:
    """A teammate's name as the hub sends it passes the name check. "Dana 2" is a member
    name (the hub numbers a second Dana), so a trailing number is not part of the check."""
    return isinstance(who, str) and not check_shared("name", re.sub(r" [0-9]{1,3}\Z", "", who))


def also_ask_bad_key(raw: dict) -> str | None:
    """The first of an [also_ask] tool's name, server and tools that is not well-formed, or
    None. The hub checks its config with it, and a laptop what the hub sent: there it is
    untrusted text that reaches the agent."""
    name, server, tools = raw.get("name"), raw.get("server"), raw.get("tools")
    if not isinstance(name, str) or not ASK_NAME_RE.fullmatch(name) or check_text("name", name):
        return "name"
    if not isinstance(server, str) or not MCP_NAME_RE.fullmatch(server):
        return "server"
    if not isinstance(tools, list) or not 0 < len(tools) <= MAX_ASK_TOOLS:
        return "tools"
    if not all(isinstance(t, str) and MCP_NAME_RE.fullmatch(t) for t in tools):
        return "tools"
    return None


def repo_pattern_ok(pattern: object) -> bool:
    """A never-share pattern is well-formed: the hub checks its config with it, `onthat settings
    never-share` what it is given, and a laptop what the hub sent."""
    return isinstance(pattern, str) and REPO_PATTERN_RE.fullmatch(pattern) is not None


def repo_matches(repo: str | None, patterns: Iterable[str]) -> bool:
    """Whether a session's repo label (owner/name) matches one of `patterns`, any case."""
    return bool(repo) and any(fnmatchcase(repo.lower(), p.lower()) for p in patterns)


def _iso_date(value: object) -> bool:
    if not isinstance(value, str) or not ISO_DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def recency(active_on: str, today: date) -> str:
    """'today', 'yesterday' or 'N days ago' for an ISO date, counted in the team's days."""
    days = (today - date.fromisoformat(active_on)).days
    if days <= 0:  # a laptop a timezone ahead can be a day early
        return "today"
    if days == 1:
        return "yesterday"
    return f"{days} days ago"


def item_from_wire(raw: object) -> tuple[Item | None, list[str]]:
    """An Item from wire JSON, or (None, reasons).

    Shape reasons ("shape:<key>", "shape:item" for a non-object) come alone: when any shape
    check fails no text check runs. Otherwise the reasons are the check_shared reasons for
    headline, details, project and pack in that order, then the secret, email and
    url_query reasons of check_text for repo (not check_shared, and not check_text's
    instruction and sensitive-word rules: a repo such as "vercel/next.js" or
    "getify/you-dont-know-js" is a label, not prose). "pack", "related_to", "stage",
    "ticket" and "linear" are optional: a missing one is empty ("plan" for stage), so an old
    client's item reads as before; a four-part pack from the earlier format reads as one
    paragraph (pack_text).
    """
    if not isinstance(raw, dict):
        return None, ["shape:item"]
    reasons = []
    if not isinstance(raw.get("id"), str) or not ID_RE.fullmatch(raw["id"]):
        reasons.append("shape:id")
    for field in ("headline", "details", "project"):
        if not isinstance(raw.get(field), str):
            reasons.append(f"shape:{field}")
    repo = raw.get("repo")
    if repo is not None and (not isinstance(repo, str) or not REPO_RE.fullmatch(repo)):
        reasons.append("shape:repo")
    if not _iso_date(raw.get("active_on")):
        reasons.append("shape:active_on")
    pack = pack_text(raw.get("pack", ""))
    if pack is None:
        reasons.append("shape:pack")
    related_to = raw.get("related_to", "")
    if not isinstance(related_to, str) or (related_to and not ID_RE.fullmatch(related_to)):
        reasons.append("shape:related_to")
    stage, ticket = raw.get("stage", "plan"), raw.get("ticket", "")
    if stage not in STAGES:
        reasons.append("shape:stage")
    if not isinstance(ticket, str) or (ticket and not TICKET_RE.fullmatch(ticket)):
        reasons.append("shape:ticket")
    linear = raw.get("linear", "")
    if not isinstance(linear, str) or (linear and not LINEAR_RE.fullmatch(linear)):
        reasons.append("shape:linear")
    if reasons or pack is None:
        return None, reasons
    for field in ("headline", "details", "project"):
        reasons += check_shared(field, raw[field])
    reasons += check_shared("pack", pack)
    if repo is not None:
        reasons += [r for r in check_text("repo", repo) if r.split(":")[0] in REPO_CHECKS]
    if reasons:
        return None, reasons
    item = Item(
        id=raw["id"],
        headline=raw["headline"],
        details=raw["details"],
        project=raw["project"],
        repo=repo,
        active_on=raw["active_on"],
        pack=pack,
        related_to=related_to,
        stage=stage,
        ticket=ticket,
        linear=linear,
    )
    return item, []
