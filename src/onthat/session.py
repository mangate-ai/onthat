"""The normalized session: what replay keeps from one transcript."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

SURFACE = re.compile(r"[A-Za-z0-9 ._-]{1,40}")


@dataclass(frozen=True)
class Prompt:
    ts: datetime  # timezone-aware
    text: str  # one human-typed prompt; never assistant text, tool output or injected context


@dataclass(frozen=True)
class Seed:
    text: str
    source: str  # "agent-name" | "custom-title" | "ai-title" | "thread_name"


@dataclass
class Session:
    vendor: str  # "claude" | "codex"
    session_id: str
    path: Path
    cwd: str | None = None
    branch: str | None = None
    prompts: list[Prompt] = field(default_factory=list)
    seed: Seed | None = None
    written_paths: list[str] = field(default_factory=list)  # one entry per touch
    read_paths: list[str] = field(default_factory=list)
    writes: list[tuple[datetime, str]] = field(default_factory=list)  # timestamped touches,
    reads: list[tuple[datetime, str]] = field(default_factory=list)  # for splitting into efforts
    pr_url: str | None = None
    account_uuid: str | None = None  # Claude bridge-session.ownerAccountUuid
    org_uuid: str | None = None  # Claude bridge-session.ownerOrganizationUuid
    surface: str | None = None  # Claude user-record entrypoint; Codex session_meta originator
    parse_warnings: int = 0  # lines or records whose shape was not as expected

    @property
    def first_ts(self) -> datetime:
        return self.prompts[0].ts

    @property
    def last_ts(self) -> datetime:
        return self.prompts[-1].ts


def surface_name(value: object) -> str | None:
    """A client name such as "claude-desktop" or "Codex Desktop"; any other shape is "other",
    so the printed summary can never carry free text from a transcript."""
    if not isinstance(value, str) or not value:
        return None
    return value if SURFACE.fullmatch(value) else "other"


def parse_ts(value: object) -> datetime | None:
    """ISO-8601 timestamp -> aware datetime (naive values are taken as UTC)."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
