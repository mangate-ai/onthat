"""The body of each hub page, made from what the handlers read from the store.

Nothing here reads the store or the request: `onthat.hub.web` gathers the data and checks who
may see it, and these functions only lay it out. Every value is joined through
`onthat.hub.html`, so text people shared stays text, and a link built from it is URL-encoded
before it is escaped. No page shows a number about a person: the only counts are a project's
or a team group's, on the unfiltered Projects page.
"""

from onthat.hub.pages.account import TeamChoice, admin_page, me_page
from onthat.hub.pages.ask import answer, ask_page, overlaps_page
from onthat.hub.pages.board import home, person_page
from onthat.hub.pages.join import join_page
from onthat.hub.pages.lessons import lessons_page
from onthat.hub.pages.parts import MAX_QUESTION, WORK, Sections, message, suggestions

__all__ = [
    "MAX_QUESTION",
    "Sections",
    "TeamChoice",
    "WORK",
    "admin_page",
    "answer",
    "ask_page",
    "home",
    "join_page",
    "lessons_page",
    "me_page",
    "message",
    "overlaps_page",
    "person_page",
    "suggestions",
]
