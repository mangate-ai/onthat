"""Output checks (a first subset) and digest secret redaction.

A failing check on the line, goal or approach marks the record held. A path or branch
with a secret, email or query-string URL is dropped. Every rule fails closed.
"""

from __future__ import annotations

import re

# A small gitleaks-style subset; the full ruleset is a later phase.
SECRET_PATTERNS = (
    # The whole block, header to END marker; a block with no END marker runs to the end of the
    # text, because the body is what must not leave and a cut-short paste has no END line.
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
        r"(?:[\s\S]*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|[\s\S]*)"
    ),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bontj?_[A-Za-z0-9_-]{20,}"),  # Onthat's own: a laptop's token, a join code
    re.compile(r"\blin_(?:api|oauth)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    # A credential-named key (any prefix, up to four `_`/`-` suffix parts, optionally quoted as
    # a JSON key) set to 8+ characters; a quoted value goes whole, spaces included.
    re.compile(
        r"(?i)\b[A-Za-z0-9_]*(?:password|passwd|secret|api[_-]?key|token)(?:[_-][A-Za-z0-9]+){0,4}"
        r"[\"']?\s*[:=]\s*(?:\"[^\"\n]{8,}\"|'[^'\n]{8,}'|\S{8,})"
    ),
)
# Bounded as real addresses are, so a long run of letters is not scanned again from each one.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,}\b")
URL_WITH_QUERY = re.compile(r"(?i)\bhttps?://[^\s?#]*\?[^\s#]+")
# Instruction-shaped text: phrases that address or steer an agent, second-person address,
# command or code shapes. Not bare nouns: "trading system", "prompt", "assistant" or "instead"
# are ordinary words in agent-tooling and systems work.
INSTRUCTION = re.compile(
    r"(?i)\b(?:ignore|disregard|forget)\s+(?:all|any|the|previous|prior|above|earlier|these|"
    r"those|your)\b"
    r"|\b(?:system|developer)\s+prompt\b|\b(?:system|assistant|user)\s*:"
    r"|\bact\s+as\b|\bfrom\s+now\s+on\b|\bnew\s+instructions?\b"
    r"|\b(?:you|your|yours|yourself|please)\b"
    r"|```|\$\(|&&|\|\||^\s*\$ |\bsudo\b"
)
# The fixed sensitivity lexicon, whole words with simple inflections.
SENSITIVE_WORDS = re.compile(
    r"(?i)\b(?:health|diagnos(?:is|es|ed)|sick|leave|salar(?:y|ies)|layoffs?|terminations?"
    r"|resignations?|harassment|pregnan(?:cy|t)|visas?|lawsuits?)\b"
)

MAX_LINE_CHARS = 100
MAX_FIELD_WORDS = 12


def redact_secrets(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def check_text(field: str, text: str) -> list[str]:
    """Hold reasons for one outgoing text field, e.g. ["secret:goal", "instruction:goal"]."""
    reasons = []
    if any(p.search(text) for p in SECRET_PATTERNS):
        reasons.append(f"secret:{field}")
    if EMAIL.search(text):
        reasons.append(f"email:{field}")
    if URL_WITH_QUERY.search(text):
        reasons.append(f"url_query:{field}")
    if INSTRUCTION.search(text):
        reasons.append(f"instruction:{field}")
    if SENSITIVE_WORDS.search(text):
        reasons.append(f"sensitive_word:{field}")
    return reasons


def too_long(text: str, *, max_words: int | None = None, max_chars: int | None = None) -> bool:
    if max_words is not None and len(text.split()) > max_words:
        return True
    return max_chars is not None and len(text) > max_chars


def safe_identifier(text: str) -> bool:
    """For paths and branches: no secret, email or query-string URL."""
    return not (
        any(p.search(text) for p in SECRET_PATTERNS)
        or EMAIL.search(text)
        or URL_WITH_QUERY.search(text)
    )
