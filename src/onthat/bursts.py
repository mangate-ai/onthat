"""Long sessions hold many efforts. A Desktop session can run for months: cut it into bursts
at long pauses, join the bursts that are the same work, and give each effort its own line.

Finished bursts never change, so their digests (and cached drafts) stay stable; only the
burst being worked in now gets redrafted.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from onthat.session import Prompt, Session
from onthat.summarize import CallResult

BURST_GAP = timedelta(hours=8)  # about a night: a pause this long starts a new burst
TINY_PROMPTS = 2  # a burst with fewer prompts and no writes is a "continue", not an effort
SAME_LINE = 0.6  # word overlap above which two neighbouring lines are the same effort
_END = datetime.max.replace(tzinfo=UTC)
_WORD = re.compile(r"[a-z0-9_]{3,}")


class _Burst:
    def __init__(self, prompts: list[Prompt]) -> None:
        self.prompts = prompts
        self.writes: list[tuple[datetime, str]] = []
        self.reads: list[tuple[datetime, str]] = []

    def absorb(self, other: _Burst) -> None:
        self.prompts += other.prompts
        self.writes += other.writes
        self.reads += other.reads


def _bursts(session: Session) -> list[_Burst]:
    prompts = sorted(session.prompts, key=lambda p: p.ts)
    bursts = [_Burst([prompts[0]])]
    for before, p in zip(prompts, prompts[1:], strict=False):
        if p.ts - before.ts > BURST_GAP:
            bursts.append(_Burst([p]))
        else:
            bursts[-1].prompts.append(p)
    # A file touch belongs to the burst whose prompts it follows (until the next burst starts).
    starts = [b.prompts[0].ts for b in bursts] + [_END]
    for b, start, end in zip(bursts, starts, starts[1:], strict=False):
        b.writes = [(t, p) for t, p in session.writes if start <= t < end]
        b.reads = [(t, p) for t, p in session.reads if start <= t < end]
    return bursts


def _join(bursts: list[_Burst]) -> list[_Burst]:
    joined: list[_Burst] = []
    for b in bursts:
        prev = joined[-1] if joined else None
        tiny = len(b.prompts) < TINY_PROMPTS and not b.writes
        same_files = prev is not None and {p for _, p in prev.writes} & {p for _, p in b.writes}
        if prev is not None and (tiny or same_files):
            prev.absorb(b)
        else:
            joined.append(b)
    return joined


def split_efforts(session: Session) -> list[Session]:
    """One Session per effort, in time order; the session itself when it is one effort."""
    efforts = _join(_bursts(session))
    if len(efforts) == 1:
        return [session]
    last = len(efforts) - 1
    return [
        replace(
            session,
            session_id=f"{session.session_id}#{n + 1}",
            prompts=e.prompts,
            writes=e.writes,
            reads=e.reads,
            written_paths=[p for _, p in e.writes],
            read_paths=[p for _, p in e.reads],
            seed=session.seed if n == 0 else None,  # the title describes how it started
            pr_url=session.pr_url if n == last else None,  # a PR link belongs to the end
        )
        for n, e in enumerate(efforts)
    ]


def _words(line: str) -> set[str]:
    return set(_WORD.findall(line.lower()))


def _same_line(a: CallResult | None, b: CallResult | None) -> bool:
    if not (a and b and a.draft and b.draft):
        return False
    wa, wb = _words(a.draft.goal), _words(b.draft.goal)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= SAME_LINE


def transcript_of(s: Session) -> str:
    return s.session_id.split("#", 1)[0]


Item = tuple[Session, CallResult | None, str | None]


def merge_same_line(items: list[Item]) -> list[Item]:
    """Join neighbouring efforts of one session whose drafted lines say the same thing: the
    merged effort keeps the later line, and the cost of both calls."""
    merged: list[Item] = []
    for s, r, why in items:
        if merged:
            ps, pr, _ = merged[-1]
            if transcript_of(ps) == transcript_of(s) and _same_line(pr, r):
                combined = replace(
                    ps,
                    prompts=ps.prompts + s.prompts,
                    writes=ps.writes + s.writes,
                    reads=ps.reads + s.reads,
                    written_paths=ps.written_paths + s.written_paths,
                    read_paths=ps.read_paths + s.read_paths,
                    pr_url=s.pr_url or ps.pr_url,
                )
                cost = (pr.cost_usd or 0) + (r.cost_usd or 0)
                merged[-1] = (combined, replace(r, cost_usd=round(cost, 6)), why)
                continue
        merged.append((s, r, why))
    return merged
