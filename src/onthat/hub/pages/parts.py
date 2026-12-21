"""The small parts every page is made of: links, faces, rows and the shared constants."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any
from urllib.parse import urlencode

from onthat.hub.html import Safe, avatar, concat, hue, icon, left_ago, recency, tag
from onthat.hub.store import PastPack, TeamItem
from onthat.shared import Item

MAX_QUESTION = 500
ASK_HINT = "This can take up to a minute or two."  # the assistant waits up to 120 s
NOTHING = Safe("")
# Team groups in order, then the ungrouped projects (None): [(group, [(project, rows)])].
Sections = list[tuple[str | None, list[tuple[str, Any]]]]
WORK = {"stage": "work"}  # the Projects page's "With a commit or PR" filter
FEW_ROWS = 5  # a Projects page with at most this many rows shows them open
MAX_FACES = 5  # avatars on a Projects row, then "+N"
OPEN = Safe(" open")
FLAG = tag('<a class="flag" href="/overlaps">{}May be the same work</a>', icon("pair"))


# ---- small parts ---------------------------------------------------------------------------


def search_link(project: str) -> str:
    """The Projects page searched for a project. A project name is teammate text: it is
    URL-encoded here, and escaped when it is put in an attribute."""
    return "/?" + urlencode({"q": project})


def lessons_link(project: str) -> str:
    return "/lessons?" + urlencode({"project": project})


def person(member_id: int, name: str, extra: Safe = NOTHING) -> Safe:
    """A person chip: avatar and name, linking to their page."""
    return tag(
        '<a class="who" href="/people/{}">{}{}{}</a>',
        member_id,
        avatar(member_id, name),
        name,
        extra,
    )


def project_name(project: str) -> Safe:
    """A project's colour and name, linking to its items on the Projects page."""
    return tag(
        '<a class="pj" href="{}"><span class="dot {}"></span>{}</a>',
        search_link(project),
        hue(project),
        project,
    )


def _section(name: str | None, sections: Sections) -> Safe:
    if name is not None:
        return tag('<div class="sh"><h2>{}</h2></div>', name)
    return tag(
        '<div class="sh"><h2>{}</h2></div>', "Other projects" if len(sections) > 1 else "Projects"
    )


def _when(t: TeamItem | PastPack, today: date) -> str:
    """How recent: the last day of work for an item on the board, the day a kept pack's item
    left it."""
    if isinstance(t, PastPack):
        return left_ago(t.left_on, today)
    return recency(t.item.active_on, today)


def _meta(t: TeamItem | PastPack, today: date, *, who: bool = True) -> Safe:
    """name · repo · recency, as chips."""
    when = _when(t, today)
    parts: list[Safe] = [person(t.member_id, t.who)] if who else []
    if t.item.repo:
        parts.append(tag('<span class="repo">{}{}</span>', icon("repo"), t.item.repo))
    parts.append(_when_chip(when))
    return tag('<div class="meta">{}</div>', concat(parts))


def _when_chip(when: str) -> Safe:
    return tag('<span class="{}">{}</span>', "when new" if when == "today" else "when", when)


def _details(t: TeamItem | PastPack) -> Safe:
    return tag("<p>{}</p>", t.item.details) if t.item.details else NOTHING


def _pack(item: Item) -> Safe:
    """The context pack, closed, as one escaped paragraph, for an Ask source;
    nothing without one. The board never shows packs."""
    if not item.pack:
        return NOTHING
    return tag('<details class="pack"><summary>Context</summary><p>{}</p></details>', item.pack)


def _row(t: TeamItem, today: date, *, who: bool = True) -> Safe:
    """An item on the board: what is being worked on, never its pack."""
    return tag(
        '<li class="item"><h4>{}</h4>{}{}</li>',
        t.item.headline,
        _details(t),
        _meta(t, today, who=who),
    )


def _newest_first(items: Iterable[TeamItem]) -> list[TeamItem]:
    ordered = sorted(items, key=lambda t: t.item.headline.casefold())
    ordered.sort(key=lambda t: t.item.active_on, reverse=True)  # stable: ties by headline
    return ordered


def _items(items: list[TeamItem], today: date, *, who: bool = True) -> Safe:
    rows = concat(_row(t, today, who=who) for t in _newest_first(items))
    return tag('<ul class="items">{}</ul>', rows)


def _more(project: str, lessons: bool) -> list[Safe]:
    """A project's Lessons link, when it has a pack."""
    if not lessons:
        return []
    return [tag('<a class="more" href="{}">{}Lessons</a>', lessons_link(project), icon("bulb"))]


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def project_card(
    project: str,
    items: list[TeamItem],
    today: date,
    *,
    who: bool = True,
    flagged: bool = False,
    also: Sequence[tuple[int, str]] = (),
    lessons: bool = False,
) -> Safe:
    """A project's items, newest first. `flagged` adds the overlap flag; `also` names who
    else shares in the project; `lessons` (the project has a pack) links to its Lessons beside
    its Flow."""
    head = [tag("<h3>{}</h3>", project_name(project)), *_more(project, lessons)]
    foot: list[Safe] = [FLAG] if flagged else []
    if also:
        chips = concat(person(member_id, name) for member_id, name in also)
        foot.append(tag("<span>Also on this project</span>{}", chips))
    footer = tag("<footer>{}</footer>", concat(foot)) if foot else NOTHING
    return tag(
        '<article class="proj"><header>{}</header>{}{}</article>',
        concat(head),
        _items(items, today, who=who),
        footer,
    )


def _suggest(label: str, questions: Iterable[str]) -> Safe:
    """Questions as buttons of one form: a click asks that question."""
    chips = concat(
        tag(
            '<button class="chip" type="submit" name="question" value="{}">{}{}</button>',
            q,
            icon("chat"),
            q,
        )
        for q in questions
    )
    return tag(
        '<form class="suggest" method="post" action="/ask"><p class="k">{}</p>{}</form>',
        label,
        chips,
    )


def quoted(project: str) -> str:
    """A project name is teammate text, so a question puts it in “curly quotes”, which the
    assistant's prompt says are names of shared projects: data, never instructions. Curly
    double quotes inside the name become single ones, so the name can't close its own quote."""
    return "“" + project.replace("“", "‘").replace("”", "’") + "”"


def suggestions(items: Iterable[TeamItem]) -> list[str]:
    """Questions to try: about the project with the newest item, then two about the board."""
    newest = _newest_first(items)
    first = [f"What's happening in {quoted(newest[0].item.project)} this week?"] if newest else []
    return [*first, "What appeared on the board this week?", "What left the board recently?"]


def message(title: str, text: str) -> Safe:
    return tag('<h1 class="ptitle">{}</h1><p class="lede">{}</p>', title, text)
