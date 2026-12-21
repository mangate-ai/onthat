"""The Projects and Person pages: the board by project and team group, and one person's lines."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from urllib.parse import urlencode

from onthat.hub.html import Safe, avatar, concat, hue, icon, recency, tag
from onthat.hub.pages.parts import (
    ASK_HINT,
    FEW_ROWS,
    FLAG,
    MAX_FACES,
    MAX_QUESTION,
    NOTHING,
    OPEN,
    WORK,
    Sections,
    _count,
    _items,
    _more,
    _suggest,
    _when_chip,
    project_card,
    suggestions,
)
from onthat.hub.store import ACTIVE_DAYS, Member, TeamItem
from onthat.shared import project_key

# ---- Projects ------------------------------------------------------------------------------

_ART = Safe(
    '<svg class="art" viewBox="0 0 160 96" aria-hidden="true">'
    '<rect class="a0" x="1" y="1" width="158" height="94" rx="18"/>'
    '<path class="a1" d="M28 28h70M28 48h104M28 68h46"/><path class="a2 c3" d="M28 28h22"/>'
    '<path class="a2 c2" d="M28 48h40"/><path class="a3" d="M28 68h14"/>'
    '<circle class="a4" cx="132" cy="68" r="11"/><path class="a5" d="M132 63v10M127 68h10"/></svg>'
)
_STEPS = (
    (
        "Developers join with their laptop",
        "On the Join page they choose “Join with this laptop” and run the commands it shows.",
    ),
    (
        "They work as usual and approve what to share",
        "Their agent proposes a headline and up to three sentences. Nothing is shared until "
        "they approve it.",
    ),
    (
        "Everyone sees who is on what",
        "Items appear here by project. PMs and managers don't need to do anything.",
    ),
)


def empty_board(read_only: bool) -> Safe:
    """Before anyone shares: how the first item gets here."""
    steps = concat(
        tag("<li><div><strong>{}</strong><span>{}</span></div></li>", b, s) for b, s in _STEPS
    )
    links = [Safe('<a class="btn" href="/join#shared">What gets shared?</a>')]
    if not read_only:
        links.insert(0, tag('<a class="btn pri" href="/join">Open Join{}</a>', icon("arrow")))
    note = (
        tag(
            '<p class="quiet">{}</p>',
            "Reading only? There's nothing for you to set up. Check back once developers have "
            "joined.",
        )
        if read_only
        else NOTHING
    )
    return tag(
        '<div class="empty">{}<h2>Nothing shared yet</h2><p class="lede">{}</p>'
        '<ol class="steps">{}</ol><div class="row">{}</div>{}</div>',
        _ART,
        "This page fills in as developers share short notes about what their coding agents are "
        "building, grouped by project.",
        steps,
        concat(links),
        note,
    )


def _stage_filter(query: str, work: bool, who: int | None = None) -> Safe:
    """All / With a commit or PR: two links that keep the search and the
    person."""
    current = Safe(' aria-current="page"')
    kept = ({"q": query} if query else {}) | ({"who": str(who)} if who is not None else {})
    chips = [
        tag(
            '<li><a class="chip" href="{}"{}>{}</a></li>',
            "/?" + urlencode(kept | extra) if kept or extra else "/",
            current if on == work else NOTHING,
            label,
        )
        for label, extra, on in (("All", {}, False), ("With a commit or PR", WORK, True))
    ]
    return tag('<ul class="chips stage" aria-label="Stage">{}</ul>', concat(chips))


def _person_select(people: Sequence[tuple[int, str]], who: int | None) -> Safe:
    """Everyone, or one member with items on the board, by name; the form's button sends it."""
    chosen = Safe(" selected")
    options = [Safe('<option value="">Everyone</option>')]
    options += [
        tag('<option value="{}"{}>{}</option>', m, chosen if m == who else NOTHING, name)
        for m, name in people
    ]
    return tag(
        '<label class="vh" for="who">Person</label><select id="who" name="who">{}</select>',
        concat(options),
    )


def _search_form(
    query: str,
    ask: bool,
    work: bool = False,
    people: Sequence[tuple[int, str]] = (),
    who: int | None = None,
) -> Safe:
    """A plain search, with the person filter; with the assistant on, a second button asks
    the same words instead. Enter runs the first button, Search."""
    buttons = [tag('<button class="btn" type="submit">{}Search</button>', icon("search"))]
    if ask:
        buttons.append(
            tag(
                '<button class="btn pri" type="submit" formmethod="post" formaction="/ask">'
                "Ask{}</button>",
                icon("arrow"),
            )
        )
    if people:
        buttons.insert(0, _person_select(people, who))
    kept = Safe('<input type="hidden" name="stage" value="work">') if work else NOTHING
    return tag(
        '<form class="ask" method="get" action="/" role="search">{}{}<label class="vh" for="q">'
        '{}</label><input id="q" type="search" name="q" value="{}" maxlength="{}" '
        'placeholder="Search work, projects, repos or names"><span class="go">{}</span></form>',
        kept,
        icon("search"),
        "Search or ask" if ask else "Search",
        query,
        MAX_QUESTION,
        concat(buttons),
    )


def _faces(items: list[TeamItem]) -> Safe:
    """Who is on it, by name: at most MAX_FACES avatars, then +N. The names are there for
    screen readers and on hover."""
    people = sorted({(t.member_id, t.who) for t in items}, key=lambda p: p[1].casefold())
    faces = [avatar(member_id, name) for member_id, name in people[:MAX_FACES]]
    if len(people) > MAX_FACES:
        more = len(people) - MAX_FACES
        faces.append(tag('<span class="av plus" aria-hidden="true">+{}</span>', more))
    names = ", ".join(name for _, name in people)
    return tag(
        '<span class="avs" title="{}">{}<span class="vh">{}</span></span>',
        names,
        concat(faces),
        names,
    )


def _summary(heading: Safe, count: str, items: list[TeamItem], today: date, flagged: bool) -> Safe:
    """A row: name, its count (none on a filtered page), the overlap flag, who and when."""
    parts = [icon("chev"), heading]
    if count:
        parts.append(tag('<span class="count">{}</span>', count))
    if flagged:
        parts.append(tag('<span class="flag">{}May be the same work</span>', icon("pair")))
    newest = max(t.item.active_on for t in items)
    side = concat([_faces(items), _when_chip(recency(newest, today))])
    parts.append(tag('<span class="side">{}</span>', side))
    return tag("<summary>{}</summary>", concat(parts))


def _project_row(
    project: str,
    items: list[TeamItem],
    today: date,
    counts: bool,
    opened: bool,
    overlapping: set[str],
    lessons: set[str],
) -> Safe:
    """A project as one row; opened, its items and its Lessons and Flow links."""
    flagged = any(t.item.id in overlapping for t in items)
    heading = tag('<h3><span class="dot {}"></span>{}</h3>', hue(project), project)
    count = _count(len(items), "item") if counts else ""
    foot = [FLAG] if flagged else []
    return tag(
        '<details class="proj"{}>{}{}<footer>{}</footer></details>',
        OPEN if opened else NOTHING,
        _summary(heading, count, items, today, flagged),
        _items(items, today),
        concat([*foot, *_more(project, project_key(project) in lessons)]),
    )


def _recent_first(rows: list) -> list:
    """Rows of (name, items, ...) by their newest item, newest first; ties by name."""
    ordered = sorted(rows, key=lambda r: r[0].casefold())
    ordered.sort(key=lambda r: max(t.item.active_on for t in r[1]), reverse=True)
    return ordered


def _rows(sections: Sections) -> list[tuple[str, list[TeamItem], list | None]]:
    """The page's rows, (name, items, projects): a team group with two or more projects here
    is one row with its projects, newest first; any other project is a row (projects None)."""
    rows: list[tuple[str, list[TeamItem], list | None]] = []
    for group, projects in sections:
        if group is None or len(projects) == 1:
            rows += [(project, items, None) for project, items in projects]
        else:
            every = [t for _, items in projects for t in items]
            rows.append((group, every, _recent_first(projects)))
    return _recent_first(rows)


def home(
    *,
    today: date,
    query: str,
    sections: Sections,
    lessons: set[str],
    people: list[tuple[int, str]],
    ask: bool,
    overlapping: set[str],
    read_only: bool,
    work: bool = False,
    who: int | None = None,
) -> Safe:
    """The Projects page: the search and filters, then one row per team group or project,
    most recently active first. `people` are the members with items on the board, for the
    person filter; with `who`, only that member's items were passed in, and with `work`, only
    items with a commit or pull request. Rows are closed unless the page is
    filtered or short; counts are only on the unfiltered page."""
    parts = [
        tag(
            '<p class="kicker">{}</p><h1 class="ptitle">In flight on the team</h1>'
            '<p class="lede">{}</p>',
            f"{today:%A} {today.day} {today:%B}",
            f"Everything worked on in the last {ACTIVE_DAYS} days.",
        )
    ]
    filtered = bool(query or work or who is not None)
    if not sections and not filtered:
        parts.append(empty_board(read_only))
        return concat(parts)
    parts.append(_search_form(query, ask, work, people, who))
    if ask:
        parts.append(
            tag('<p class="hint">Ask answers in plain words from shared items. {}</p>', ASK_HINT)
        )
        if not query:
            items = (t for _, rows in sections for _, project_items in rows for t in project_items)
            parts.append(_suggest("Try asking", suggestions(items)))
    said = [f"matching “{query}”"] if query else []
    said += [f"shared by {name}" for member_id, name in people if member_id == who]
    if said:
        parts.append(
            tag('<p class="quiet">Items {} · <a href="/">Show everything</a></p>', " ".join(said))
        )
    parts.append(_stage_filter(query, work, who))
    if not sections:
        parts.append(tag('<p class="quiet">{}</p>', "No shared items match."))
        if ask and query:
            parts.append(
                tag(
                    '<form class="suggest" method="post" action="/ask">'
                    '<input type="hidden" name="question" value="{}">'
                    '<button class="chip" type="submit">{}Ask this as a question instead</button>'
                    "</form>",
                    query,
                    icon("chat"),
                )
            )
        return concat(parts)

    def project_row(project: str, items: list[TeamItem], opened: bool) -> Safe:
        counts = not filtered
        return _project_row(project, items, today, counts, opened, overlapping, lessons)

    rows = _rows(sections)
    opened = filtered or len(rows) <= FEW_ROWS
    parts.append(Safe('<h2 class="vh">Projects</h2>'))
    for name, items, projects in rows:
        if projects is None:
            parts.append(project_row(name, items, opened))
            continue
        flagged = any(t.item.id in overlapping for t in items)
        count = f"{_count(len(projects), 'project')} · {_count(len(items), 'item')}"
        heading = tag("<h3>{}{}</h3>", icon("stack"), name)
        parts.append(
            tag(
                '<details class="proj grp"{}>{}<div class="sub">{}</div></details>',
                OPEN if opened else NOTHING,
                _summary(heading, "" if filtered else count, items, today, flagged),
                concat(project_row(p, its, filtered) for p, its in projects),
            )
        )
    return concat(parts)


# ---- Person --------------------------------------------------------------------------------


def person_page(
    who: Member,
    by_project: dict[str, list[TeamItem]],
    *,
    today: date,
    also: dict[str, list[tuple[int, str]]],
    overlapping: set[str],
    ask: bool,
    lessons: set[str],
) -> Safe:
    """A member's shared items by project, and who else shares in each: whom to talk to."""
    asking = (
        tag(
            '<form method="post" action="/ask"><button class="chip" type="submit" '
            'name="question" value="What is {} working on?">{}Ask: what is {} working on?'
            "</button></form>",
            who.name,
            icon("chat"),
            who.name,
        )
        if ask and not who.read_only  # a read-only member shares nothing to ask about
        else NOTHING
    )
    if who.read_only:
        about = tag("<p>{} joined read only: they see every page and share nothing.</p>", who.name)
    else:
        about = tag(
            "<p>What {} chose to share, by project. Talk to {} about any of these.</p>",
            who.name,
            who.name,
        )
    parts = [
        tag(
            '<div class="phead">{}<div><h1 class="ptitle">{}</h1>{}</div>{}</div>',
            avatar(who.id, who.name, "lg"),
            who.name,
            about,
            asking,
        )
    ]
    if not by_project:
        parts.append(tag('<p class="quiet">{}</p>', "Nothing shared right now."))
    else:
        parts.append(Safe('<h2 class="vh">Shared items by project</h2>'))
    for project in sorted(by_project, key=str.casefold):
        items = by_project[project]
        flagged = any(t.item.id in overlapping for t in items)
        others = also.get(project, [])
        parts.append(
            project_card(
                project,
                items,
                today,
                who=False,
                flagged=flagged,
                also=others,
                lessons=project_key(project) in lessons,
            )
        )
    parts.append(
        tag(
            '<p class="soft">{}<span>{}</span></p>',
            icon("eye"),
            "Shared items are what people chose to share — not a record of everything they do.",
        )
    )
    return concat(parts)
