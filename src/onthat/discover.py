"""Find transcripts modified inside the lookback window. Read-only: stat and glob."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path


def discover(
    claude_dir: Path | None, codex_home: Path | None, now: datetime, days: int
) -> list[tuple[str, Path]]:
    """(vendor, path) pairs. Claude: top-level sessions only (projects/<slug>/<id>.jsonl);
    subagent transcripts live deeper and are never listed. Codex: sessions/**/rollout-*.jsonl."""
    cutoff = now.timestamp() - days * 86400
    found: list[tuple[str, Path]] = []
    if claude_dir is not None and (claude_dir / "projects").is_dir():
        for path in sorted((claude_dir / "projects").glob("*/*.jsonl")):
            if path.is_file() and path.stat().st_mtime >= cutoff:
                found.append(("claude", path))
    if codex_home is not None and (codex_home / "sessions").is_dir():
        for path in sorted((codex_home / "sessions").rglob("rollout-*.jsonl")):
            if path.is_file() and path.stat().st_mtime >= cutoff:
                found.append(("codex", path))
    return found
