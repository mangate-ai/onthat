"""The Lessons page: the context packs people shared, on items on the board and kept ones,
by project."""

from __future__ import annotations

from datetime import date

from onthat.hub.html import Safe, concat, tag
from onthat.hub.pages.parts import _meta
from onthat.hub.store import PastPack, TeamItem


def _lesson(t: TeamItem | PastPack, today: date) -> Safe:
    """A pack with whose work it came from: headline, who, repo and when (for a kept one, when
    its item left the board), then the pack, escaped."""
    return tag(
        '<li class="item"><h4>{}</h4>{}<p class="lesson">{}</p></li>',
        t.item.headline,
        _meta(t, today),
        t.item.pack,
    )


def lessons_page(
    *,
    today: date,
    by_project: list[tuple[str, list[TeamItem | PastPack]]],
    chosen: str | None,
) -> Safe:
    """Every pack the hub holds, on items on the board and kept ones, by project, newest first.
    `by_project` is already ordered; `chosen` is the project asked for, if any."""
    parts = [
        tag(
            '<h1 class="ptitle">Lessons</h1><p class="lede">{}</p>',
            "What people learned in their work, from the context packs they shared: on items "
            "on the board now, and kept 180 days after an item leaves it. Claims about past "
            "work: they may be outdated.",
        )
    ]
    if chosen:
        parts.append(Safe('<p><a href="/lessons">All projects</a></p>'))
    if not by_project:
        parts.append(tag('<p class="quiet">{}</p>', "No lessons shared yet."))
    for project, rows in by_project:
        parts.append(
            tag(
                '<article class="proj"><header><h3>{}</h3></header><ul class="items">{}</ul>'
                "</article>",
                project,
                concat(_lesson(t, today) for t in rows),
            )
        )
    return concat(parts)
