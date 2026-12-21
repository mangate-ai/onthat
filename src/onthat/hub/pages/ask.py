"""The Ask and Overlaps pages."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any

from onthat.hub.html import Safe, concat, icon, tag
from onthat.hub.pages.parts import (
    ASK_HINT,
    MAX_QUESTION,
    NOTHING,
    _details,
    _meta,
    _pack,
    _suggest,
    project_name,
    quoted,
)
from onthat.hub.store import PastPack, TeamItem

# ---- Ask and Overlaps ----------------------------------------------------------------------


def ask_page(question: str, result: Safe, *, try_asking: list[str]) -> Safe:
    """The question box (POST only: a question never rides in a URL), then the answer."""
    parts = [
        tag(
            '<h1 class="ptitle">Ask</h1><p class="lede">{}</p>'
            '<form class="ask" method="post" action="/ask"><label class="vh" for="question">'
            'Your question</label><textarea id="question" name="question" rows="2" '
            'maxlength="{}" required placeholder="Ask about what the team is working on">{}'
            '</textarea><span class="go"><span class="hint">{}</span><button class="btn pri" '
            'type="submit">Ask{}</button></span></form>',
            "Answers come only from what people chose to share, and every sentence cites the "
            "items it rests on.",
            MAX_QUESTION,
            question,
            ASK_HINT,
            icon("arrow"),
        )
    ]
    if try_asking:
        parts.append(_suggest("Try asking", try_asking))
    parts.append(result)
    return concat(parts)


def _card(
    t: TeamItem | PastPack,
    today: date,
    *,
    level: int = 2,
    element: str = "div",
    top: Safe = NOTHING,
    ident: str = "",
    pack: bool = False,
) -> Safe:
    """An item as a card: what it is, whose it is, which project, how recent. `level` is its
    heading's, one below the heading the card sits under; `pack` adds its context pack (an
    Ask source: Ask may cite packs)."""
    return tag(
        '<{} class="card"{}>{}<h{} class="hl">{}</h{}>{}{}{}</{}>',
        element,
        tag(' id="{}"', ident) if ident else NOTHING,
        top or tag('<p class="top">{}</p>', project_name(t.item.project)),
        level,
        t.item.headline,
        level,
        _details(t),
        _meta(t, today),
        _pack(t.item) if pack else NOTHING,
        element,
    )


def _refuse(text: str) -> Safe:
    return tag(
        '<div class="refuse"><span class="ic">{}</span><div><p class="fixed">{}</p>'
        '<p class="hint">{}</p></div></div>',
        icon("shield"),
        text,
        "You can ask what a project is doing, or who to talk to about something.",
    )


def answer(result: Any, question: str, today: date) -> Safe:
    """The assistant's answer (onthat.hub.assistant.Answer) as one paragraph whose numbered
    citations link to the items' cards. The text was already filtered; it is still
    escaped like everything else."""
    if result.error == "busy":
        return Safe('<p class="err" role="alert">The assistant is busy. Try again in a minute.</p>')
    if result.error:
        return Safe(
            '<p class="err" role="alert">The assistant could not answer this time. Try again.</p>'
        )
    heading = tag('<h2 class="q">{}</h2>', question)
    if result.reply or not result.sentences:
        return concat([heading, _refuse(result.reply or "Nothing shared answers that.")])
    numbers: dict[str, int] = {}
    sources: list[TeamItem | PastPack] = []  # a kept pack's card says when it left the board
    for s in result.sentences:
        for t in s.cites:
            if t.item.id not in numbers:
                numbers[t.item.id] = len(numbers) + 1
                sources.append(t)
    ref = '<a class="ref" href="#src-{}" aria-label="Source {}">{}</a>'
    text = concat(
        (
            tag(
                "{}{}",
                s.text,
                concat(tag(ref, n, n, n) for n in sorted({numbers[t.item.id] for t in s.cites})),
            )
            for s in result.sentences
        ),
        " ",
    )
    cards = concat(
        _card(
            t,
            today,
            level=3,  # under the question, an h2
            element="li",
            top=tag(
                '<p class="top"><span class="ref" aria-hidden="true">{}</span>{}</p>',
                n,
                project_name(t.item.project),
            ),
            ident=f"src-{n}",
            pack=True,
        )
        for n, t in enumerate(sources, 1)
    )
    provenance = [
        tag("<span>{}Only from shared items; every sentence cites one</span>", icon("shield")),
        tag("<span>{}This question isn't saved</span>", icon("lock")),
    ]
    follow = [
        f"What left the board in {quoted(sources[0].item.project)} recently?",
        f"Who should I talk to about {quoted(sources[0].item.project)}?",
    ]
    return concat(
        [
            heading,
            tag(
                '<article class="answer" aria-label="Answer"><p class="lab">{}Answer from shared '
                'items</p><p class="txt">{}</p><ol class="srcs" aria-label="Sources">{}</ol>'
                '<div class="prov">{}</div></article>',
                icon("spark"),
                text,
                cards,
                concat(provenance),
            ),
            _suggest("Ask next", follow),
        ]
    )


def _groups(pairs: Iterable[tuple[TeamItem, TeamItem]]) -> list[list[TeamItem]]:
    """The pairs' items in groups, so each item is drawn once: items that pair, directly or
    through a shared item, are one group. Groups keep the place of their first pair."""
    groups: list[dict[str, TeamItem]] = []
    for a, b in pairs:
        linked = [i for i, g in enumerate(groups) if a.item.id in g or b.item.id in g]
        group = {t.item.id: t for i in linked for t in groups[i].values()}
        group |= {a.item.id: a, b.item.id: b}
        if linked:
            groups[linked[0]] = group
            for i in reversed(linked[1:]):  # a pair links at most two groups
                del groups[i]
        else:
            groups.append(group)
    return [list(g.values()) for g in groups]


def _listed(names: list[str]) -> str:
    """Names as a sentence lists them: "Ada and Dana", "Ada, Dana and Ben"."""
    *most, last = names
    return f"{', '.join(most)} and {last}" if most else last


EQ = tag('<span class="eq" role="img" aria-label="may be the same work as">≈</span>')


def overlaps_page(
    computed: str | None, pairs: list[tuple[TeamItem, TeamItem]], today: date
) -> Safe:
    """The overlaps, a card per group of linked items, each person's items in one column."""
    parts = [
        tag(
            '<h1 class="ptitle">Overlaps</h1><p class="lede">{}</p><p class="stamp">{}{}</p>',
            "May be the same work — worth a conversation. Items from different people that "
            "look alike: a hint from the assistant, not a verdict.",
            icon("clock"),
            f"Computed {computed}." if computed else "Not computed yet.",
        )
    ]
    if computed and not pairs:
        parts.append(tag('<p class="quiet">{}</p>', "No overlaps right now."))
    for group in _groups(pairs):
        people: dict[int, list[TeamItem]] = {}  # in the order they first appear
        for t in group:
            people.setdefault(t.member_id, []).append(t)
        columns = concat(
            (
                tag('<div class="col">{}</div>', concat(_card(t, today) for t in items))
                for items in people.values()
            ),
            EQ,
        )
        parts.append(
            tag(
                '<article class="pair"><div class="{}">{}</div><footer>{}'
                "<span><strong>Worth a conversation</strong> between {}.</span></footer>"
                "</article>",
                "twin" if len(people) == 2 else "twin stack",
                columns,
                icon("chat"),
                _listed([items[0].who for items in people.values()]),
            )
        )
    parts.append(
        tag(
            '<p class="soft">{}<span>{}</span></p>',
            icon("clock"),
            "Checked at most every 6 hours, and only when something shared changed. A match "
            "disappears as soon as either of its items is no longer shared.",
        )
    )
    return concat(parts)
