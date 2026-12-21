"""Pattern matching for `onthat_check`: the agent's search patterns (or, without them, the goal's
words) against lessons, work in flight and tickets.

Each pattern is a regular expression, run as `re.search(pattern, text, re.IGNORECASE)` the way a
coding agent greps code. The agent picks the patterns and judges the results by meaning. Python's
regex engine can backtrack without end, so only patterns without repeats are allowed (literals,
`.`, classes, anchors, groups, alternation, and `?`), judged on Python's own parse tree; a pattern
that is still slow is dropped once it passes PATTERN_SECONDS. The goal and the patterns are used
here, on the laptop, and never leave it.
"""

from __future__ import annotations

import functools
import math
import re
import time

try:
    from re import _constants, _parser
except ImportError:  # a Python without the parser module: only plain patterns run
    _constants = _parser = None

MAX_PATTERNS = 10  # patterns used; the rest are refused
MAX_PATTERN = 100  # characters in one pattern
MAX_ROUTES = 32  # ways a pattern may match, counting alternatives and optional parts
MAX_GOAL_WORDS = 30  # the goal's words kept when it stands in for the patterns
PATTERN_SECONDS = 0.25  # matching time one pattern gets in one call of `scores`
REPEATS = "repeats such as * + {n} are not allowed"
OTHER_NODES = "lookarounds, backreferences and conditionals are not allowed"
_TOKEN = re.compile(r"[a-z0-9]+")
_PLAIN = re.compile(r"[^.^$*+?{}\[\]\\|()]*")
STOPWORDS = frozenset(
    "the and for with from into that this these those was were are has have had not but its "
    "our their then than when what which who why how all any can could would should will "
    "add adds added fix fixes fixed use used uses make made new old via per out more less "
    "work works worked".split()
)


class _Refused(Exception):
    pass


def _routes(items) -> int:
    """How many ways the parsed pattern can match: routes multiply along a sequence, add across
    alternatives, and an optional part adds 1. Raises _Refused for a repeat above 1, a node
    other than a literal, class, anchor, group or branch, or more than MAX_ROUTES."""
    c, total = _constants, 1
    for op, arg in items:
        if op in (c.LITERAL, c.NOT_LITERAL, c.ANY, c.IN, c.AT):
            n = 1
        elif op is c.SUBPATTERN:
            n = _routes(arg[-1])
        elif op is c.BRANCH:
            n = sum(_routes(alt) for alt in arg[1])
        elif op in (c.MAX_REPEAT, c.MIN_REPEAT, c.POSSESSIVE_REPEAT):
            low, high, item = arg
            if high > 1:
                raise _Refused(REPEATS)
            inner = _routes(item)  # walked even when it never runs: the rule covers it
            n = 1 if high == 0 else inner if low == 1 else 1 + inner
        else:
            raise _Refused(OTHER_NODES)
        total *= n
        if total > MAX_ROUTES:
            raise _Refused("too many alternatives")
    return total


def _problem(pattern: str) -> str:
    """Why the pattern will not run, else "". Checked in order: length, validity, shape."""
    if len(pattern) > MAX_PATTERN:
        return f"longer than {MAX_PATTERN} characters"
    try:
        re.compile(pattern)
        tree = _parser.parse(pattern) if _parser else None
    except (re.error, OverflowError, RecursionError, ValueError):
        return "not a valid pattern"
    if tree is None:
        return "" if _PLAIN.fullmatch(pattern) else "not supported here"
    try:
        _routes(tree)
    except _Refused as why:
        return str(why)
    except Exception:  # a Python whose parse tree has another shape: degrade, never crash
        return "not supported here"
    return "matches every text" if re.search(pattern, "") else ""


def _plan(search: str | list[str] | None) -> tuple[list[str], list[dict]]:
    """The patterns to run (a str is one pattern; None is none) and those refused, each with
    its reason. Each stripped pattern counts once; the cap counts the usable ones."""
    given = [search] if isinstance(search, str) else search or []
    entries = tuple(dict.fromkeys(g.strip() for g in given if isinstance(g, str) and g.strip()))
    used, refusals = _plan_entries(entries)
    return list(used), [dict(r) for r in refusals]


@functools.lru_cache(maxsize=8)  # one call plans the same search a few times
def _plan_entries(entries: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[dict, ...]]:
    """Examines the first 2 * MAX_PATTERNS entries; the rest are counted, never compiled."""
    used, refusals = [], []
    for p in entries[: 2 * MAX_PATTERNS]:
        reason = _problem(p) or (
            f"more than {MAX_PATTERNS} patterns" if len(used) >= MAX_PATTERNS else ""
        )
        if reason:
            shown = p if len(p) <= MAX_PATTERN else p[:MAX_PATTERN] + "…"
            refusals.append({"pattern": shown, "reason": reason})
        else:
            used.append(p)
    if len(entries) > 2 * MAX_PATTERNS:
        left = len(entries) - 2 * MAX_PATTERNS
        refusals.append({"pattern": "…", "reason": f"{left} more patterns not checked"})
    return tuple(used), tuple(refusals)


def _goal_patterns(goal: str) -> list[str]:
    """The goal's first MAX_GOAL_WORDS words (3+ letters or digits, no common words), each as a
    pattern matching words that start with it."""
    found = dict.fromkeys(
        t for t in _TOKEN.findall(goal.lower()) if len(t) >= 3 and t not in STOPWORDS
    )
    return [r"\b" + re.escape(t) for t in list(found)[:MAX_GOAL_WORDS]]


def query_words(goal: str, search: str | list[str] | None) -> list[str]:
    """The patterns to look for: the usable ones of `search` (see `_plan`), else the goal's."""
    return _plan(search)[0] or _goal_patterns(goal)


def refused(search: str | list[str] | None) -> list[dict]:
    """The patterns of `search` that will not run, as {"pattern", "reason"}."""
    return _plan(search)[1]


def scores(texts: list[str], words: list[str], slow: list[str] | None = None) -> list[float]:
    """One score per text: the sum, over the patterns found in it, of
    idf = ln(1 + (N - n + 0.5) / (n + 0.5)), N the texts, n the texts the pattern is found in.
    0.0 when nothing matches. A pattern that takes over PATTERN_SECONDS across the texts is
    dropped from this call and added to `slow`; patterns already in `slow` are skipped."""
    result = [0.0] * len(texts)
    for word in dict.fromkeys(words):
        if slow is not None and word in slow:
            continue
        try:
            found = re.compile(word, re.IGNORECASE)
        except re.error:
            continue
        hits, start = [], time.monotonic()
        for i, text in enumerate(texts):
            if found.search(text):
                hits.append(i)
            if time.monotonic() - start > PATTERN_SECONDS:
                hits = None
                break
        if hits is None:
            if slow is not None:
                slow.append(word)
            continue
        idf = math.log(1 + (len(texts) - len(hits) + 0.5) / (len(hits) + 0.5))
        for i in hits:
            result[i] += idf
    return result
