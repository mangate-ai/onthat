"""Drafts already made for an unchanged digest, so finished work keeps a stable line.

The cache holds prompt-derived lines, so it lives beside the outputs under ~/.onthat, mode 600.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from onthat.summarize import PROMPT_VERSION, Draft, validate_draft


def draft_key(digest: str) -> str:
    """Same digest and same prompt version: same draft. A new prompt redrafts everything."""
    return hashlib.sha256(f"{PROMPT_VERSION}\n{digest}".encode()).hexdigest()


class DraftCache:
    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            entries = json.loads(path.read_text())
        except (OSError, ValueError):
            entries = {}
        self.entries: dict = entries if isinstance(entries, dict) else {}

    def get(self, key: str) -> tuple[Draft, str | None] | None:
        entry = self.entries.get(key)
        if not isinstance(entry, dict):
            return None
        draft = validate_draft(entry.get("draft"))  # a corrupt or stale entry fails closed
        return (draft, entry.get("model")) if draft else None

    def get_text(self, key: str) -> str | None:
        entry = self.entries.get(key)
        text = entry.get("text") if isinstance(entry, dict) else None
        return text if isinstance(text, str) and text else None

    def put_text(self, key: str, text: str) -> None:
        self.entries[key] = {"text": text}

    def put(self, key: str, draft: Draft, model: str | None) -> None:
        self.entries[key] = {"draft": draft.__dict__.copy(), "model": model}

    def save(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.entries, f)
        os.replace(tmp, self.path)
