"""The hub's web pages, served on the IAP listener.

Server-rendered and the same for every member: Projects, Person, Flow, Lessons, Join, Me,
Admin, and Ask and Overlaps when the assistant is on. Every page except Join and /healthz is
for members only; every POST must come from these pages; every value is escaped
(`onthat.hub.html`). Store calls are small SQLite reads and writes, made straight from the
handlers, which hand what they read to `onthat.hub.pages` for the markup.
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from onthat.hub import pages
from onthat.hub.api import Clock
from onthat.hub.config import HubConfig
from onthat.hub.html import SCRIPT_HASH, Safe, page, tag
from onthat.hub.iap import SignIn, request_email
from onthat.hub.linear import team_choices, team_for
from onthat.hub.store import Member, PastPack, Store, TeamItem
from onthat.shared import MAX_NAME, named_group, project_key

log = logging.getLogger("onthat.hub.web")

CSP = (
    f"default-src 'none'; script-src '{SCRIPT_HASH}'; style-src 'unsafe-inline'; "
    "form-action 'self'; frame-ancestors 'none'"
)
HEADERS = [
    (b"content-security-policy", CSP.encode()),
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
]
MAX_QUERY = 200
MAX_ROW_ID = 2**63 - 1  # SQLite's largest integer: a bigger id cannot be a member
MAX_LESSONS = 200  # packs the Lessons page shows, newest first


@dataclass(frozen=True)
class _Hub:
    store: Store
    cfg: HubConfig
    clock: Clock
    verifier: SignIn | None
    assistant: object | None


class _Hardening:
    """Adds the security headers to every response, and turns an unexpected error into a plain
    500 logged by type and route only: an error message could quote shared text."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_hardened(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message = {**message, "headers": [*message.get("headers", []), *HEADERS]}
            await send(message)

        try:
            await self.app(scope, receive, send_hardened)
        except Exception as exc:
            log.error("web error %s on %s", type(exc).__name__, scope.get("path", ""))
            if not started:
                error = PlainTextResponse("Something went wrong.", status_code=500)
                await error(scope, receive, send_hardened)


def same_origin(request: Request, cfg: HubConfig) -> bool:
    """A POST must come from the hub's own pages."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    origin = request.headers.get("origin")
    if origin and origin == cfg.web_origin:
        return True
    return bool(cfg.dev and origin and urlsplit(origin).hostname in ("localhost", "127.0.0.1"))


def _is_admin(cfg: HubConfig, member: Member) -> bool:
    return member.email.casefold() in {a.casefold() for a in cfg.admins}


def _nav(hub: _Hub, member: Member | None) -> list[tuple[str, str]]:
    """The top bar's links; Me is the member's avatar, added by `page`."""
    if member is None:
        return []
    links = [("/", "Projects")]
    if hub.assistant is not None:
        links += [("/overlaps", "Overlaps"), ("/ask", "Ask")]
    if not member.read_only:
        links.append(("/join", "Setup"))  # update, or add a laptop
    if _is_admin(hub.cfg, member):
        links.append(("/admin", "Admin"))
    return links


def _render(
    hub: _Hub,
    member: Member | None,
    title: str,
    body: Safe,
    status: int = 200,
    *,
    here: str | None = None,
    signed: str | None = None,
) -> HTMLResponse:
    me = (member.id, member.name) if member is not None else None
    html = page(title, body, nav=_nav(hub, member), here=here, me=me, signed=signed)
    return HTMLResponse(html, status_code=status)


def _message(hub: _Hub, member: Member | None, title: str, text: str, status: int) -> Response:
    return _render(hub, member, title, pages.message(title, text), status)


async def _signed_in_email(request: Request, hub: _Hub) -> str | None:
    """Who is asking, or None. Fails closed: with no verifier, only dev mode can name anyone.
    The check may fetch Google's keys (a blocking call), so it runs off the event loop, and
    whatever goes wrong in it means nobody; only the exception type is logged."""
    if hub.verifier is None and not hub.cfg.dev:
        return None
    try:
        return await run_in_threadpool(request_email, request, hub.cfg, hub.verifier)
    except Exception as exc:
        log.warning("web identity check failed (%s)", type(exc).__name__)
        return None


def _identify(handler: Callable[..., Awaitable[Response]], *, members_only: bool):
    @functools.wraps(handler)
    async def endpoint(request: Request) -> Response:
        hub: _Hub = request.app.state.hub
        if request.method == "POST" and not same_origin(request, hub.cfg):
            return _message(hub, None, "Refused", "Send this form from the Onthat page.", 403)
        email = await _signed_in_email(request, hub)
        if email is None:
            return _message(hub, None, "Not signed in", "Sign in with your work account.", 403)
        member = hub.store.member_by_email(email)
        if members_only:
            if member is None:
                return RedirectResponse("/join", status_code=303)
            return await handler(request, hub, member)
        return await handler(request, hub, email, member)

    return endpoint


def members(handler: Callable[[Request, _Hub, Member], Awaitable[Response]]):
    """For members only: anyone else signed in is sent to Join. Calls handler(request, hub,
    member)."""
    return _identify(handler, members_only=True)


def signed_in(handler: Callable[[Request, _Hub, str, Member | None], Awaitable[Response]]):
    """For anyone signed in (Join). Calls handler(request, hub, email, member or None)."""
    return _identify(handler, members_only=False)


def _by_project[T](
    things: Iterable[T],
    project: Callable[[T], str] = lambda t: t.item.project,
    newest: Callable[[T], str] = lambda t: t.item.active_on,
) -> dict[str, list[T]]:
    """Things by project, in the order their projects first come, names compared by
    project_key: one project under the spelling of its newest thing (ties: the first)."""
    keyed: dict[str, list[T]] = {}
    for thing in things:
        keyed.setdefault(project_key(project(thing)), []).append(thing)
    shown: dict[str, list[T]] = {}
    for rows in keyed.values():
        latest = max(newest(t) for t in rows)
        shown[project(next(t for t in rows if newest(t) == latest))] = rows
    return shown


def _arrange(by_project: dict, groups: list[dict]) -> pages.Sections:
    """Team groups first, in their order, then the ungrouped projects by name (None). A
    project is in the first group that lists it; one no group lists is in the group it is
    named for (named_group: "Mobile widget" in Mobile), so new work joins its group
    without saving the groups again. Names compare by project_key; `by_project` has each
    project once (_by_project)."""
    shown = {project_key(p): p for p in by_project}
    names = [g["name"] for g in groups]
    owner: dict[str, int] = {}  # project key -> the index of its group
    for n, group in enumerate(groups):
        for project in group["projects"]:
            owner.setdefault(project_key(project), n)
    for key, project in shown.items():
        if key not in owner and (name := named_group(project, names)) is not None:
            owner[key] = names.index(name)
    sections: pages.Sections = []
    for n, group in enumerate(groups):
        listed = [project_key(p) for p in group["projects"]]
        keys = [k for k in shown if owner.get(k) == n and k not in listed]  # named for it
        keys += [k for k in listed if owner.get(k) == n]
        rows = [(shown[k], by_project[shown[k]]) for k in dict.fromkeys(keys) if k in shown]
        if rows:
            sections.append((group["name"], rows))
    rest = sorted((p for p in by_project if project_key(p) not in owner), key=str.casefold)
    if rest:
        sections.append((None, [(p, by_project[p]) for p in rest]))
    return sections


def _matches(t: TeamItem, words: list[str]) -> bool:
    """The Projects search: work fields only, never a pack."""
    item = t.item
    text = " ".join((item.headline, item.details, item.project, item.repo or "", t.who))
    return all(w in text.casefold() for w in words)


def _with_lessons(hub: _Hub, items: list[TeamItem], today: date) -> set[str]:
    """The projects with a pack, on an item on the board or a kept one: their cards link to
    Lessons."""
    kept = hub.store.past_packs(today=today)
    projects = {t.item.project for t in items if t.item.pack} | {p.item.project for p in kept}
    return {project_key(p) for p in projects}


def _overlaps(
    hub: _Hub, items: list[TeamItem]
) -> tuple[str | None, list[tuple[TeamItem, TeamItem]]]:
    """Pairs the assistant found, re-read from the store: a pair whose items are no longer
    shared is hidden, and so is a pair from one member."""
    computed, pairs = hub.assistant.overlaps()
    current = {t.item.id: t for t in items}
    shown = [
        (current[a.item.id], current[b.item.id])
        for a, b in pairs
        if a.item.id in current
        and b.item.id in current
        and current[a.item.id].member_id != current[b.item.id].member_id
    ]
    return computed, shown


def _overlapping(hub: _Hub, items: list[TeamItem]) -> set[str]:
    """The ids of items in a current overlap, for the cards' flag; none with no assistant."""
    if hub.assistant is None:
        return set()
    return {t.item.id for pair in _overlaps(hub, items)[1] for t in pair}


async def healthz(request: Request) -> Response:
    return PlainTextResponse("ok")


@members
async def projects_page(request: Request, hub: _Hub, member: Member) -> Response:
    query = request.query_params.get("q", "").strip()[:MAX_QUERY]
    words = query.casefold().split()
    work = request.query_params.get("stage") == pages.WORK["stage"]  # anything else is All
    today = hub.cfg.today(hub.clock())
    items = hub.store.team_items()
    # the person filter: a member with items on the board, by id; anything else is Everyone
    people = sorted({(t.member_id, t.who) for t in items}, key=lambda p: p[1].casefold())
    raw = request.query_params.get("who", "")
    who = int(raw) if re.fullmatch(r"[0-9]{1,19}", raw) else None
    who = who if who in dict(people) else None
    by_project = _by_project(
        t
        for t in items
        if _matches(t, words)
        and (not work or t.item.stage in ("commit", "pr"))
        and (who is None or t.member_id == who)
    )
    body = pages.home(
        today=today,
        query=query,
        sections=_arrange(by_project, hub.store.groups()[1]),
        lessons=_with_lessons(hub, items, today),
        people=people,
        ask=hub.assistant is not None,
        overlapping=_overlapping(hub, items),
        read_only=member.read_only,
        work=work,
        who=who,
    )
    return _render(hub, member, "Projects", body, here="/")


@members
async def person_page(request: Request, hub: _Hub, member: Member) -> Response:
    member_id = request.path_params["member_id"]
    person = hub.store.member(member_id) if member_id <= MAX_ROW_ID else None
    if person is None:
        return _message(hub, member, "Not found", "No such member.", 404)
    by_project = _by_project(hub.store.items_of(person.id))
    team = hub.store.team_items()
    today = hub.cfg.today(hub.clock())
    also: dict[str, list[tuple[int, str]]] = {}
    for project in by_project:  # who else shares in it: whom else to talk to, no counts
        others = {
            (t.member_id, t.who)
            for t in team
            if project_key(t.item.project) == project_key(project) and t.member_id != person.id
        }
        also[project] = sorted(others, key=lambda o: o[1].casefold())
    body = pages.person_page(
        person,
        by_project,
        today=today,
        also=also,
        overlapping=_overlapping(hub, team),
        ask=hub.assistant is not None,
        lessons=_with_lessons(hub, team, today),
    )
    return _render(hub, member, person.name, body)


@members
async def lessons_page(request: Request, hub: _Hub, member: Member) -> Response:
    """Every pack the hub holds, on items on the board and kept ones, by project, newest
    first, at most MAX_LESSONS; `?project=` keeps one project's."""
    chosen = request.query_params.get("project", "").strip()[:MAX_QUERY] or None
    today = hub.cfg.today(hub.clock())
    found: list[TeamItem | PastPack] = [t for t in hub.store.team_items() if t.item.pack]
    found += hub.store.past_packs(today=today)
    if chosen is not None:
        found = [t for t in found if project_key(t.item.project) == project_key(chosen)]
    found.sort(key=lambda t: t.item.headline.casefold())
    found.sort(key=lambda t: t.item.active_on, reverse=True)  # stable: ties by headline
    by_project = _by_project(found[:MAX_LESSONS])  # a project comes in at its newest pack
    body = pages.lessons_page(today=today, by_project=list(by_project.items()), chosen=chosen)
    return _render(hub, member, "Lessons", body)


async def flow_moved(request: Request) -> Response:
    """The Flow page is gone; its old links (bookmarks, chat messages) land on Projects."""
    return RedirectResponse("/", status_code=303)


def default_name(email: str) -> str:
    """The email's local part, made into a name Onthat accepts (letters, spaces, . ' -)."""
    name = re.sub(r"[^A-Za-z .'-]+", " ", email.split("@", 1)[0])
    name = " ".join(re.sub(r"^[^A-Za-z]+", "", name).split())[:MAX_NAME].strip()
    return name or "Member"


def _join(hub: _Hub, email: str, member: Member | None, status: int = 200) -> Response:
    """Join for someone not yet a member; Setup for a member. A laptop member's page carries a
    fresh single-use join command, folded until they open it: one page, nothing to reload.
    The code is only ever in the body (the error log writes request paths), and the page is
    never cached (no-store)."""
    command = None
    if member is not None and not member.read_only and status == 200:
        command = (hub.cfg.api_url, hub.store.create_join_code(member.id, hub.clock()))
    linear = None  # the viewer's Linear team, "" when not known
    if (choice := _team_choice(hub, member)) is not None:
        linear = choice.team
    elif hub.cfg.record == "hub+linear" and hub.cfg.linear:
        linear = ""
    ask = hub.cfg.also_ask
    connect = (ask.name, ask.install_url) if ask and ask.install_url else None
    tickets = linear is not None and hub.cfg.linear is not None and hub.cfg.linear.tickets
    body = pages.join_page(
        member, command, hub.cfg.install_source, linear, connect, hub.cfg.team_repos, tickets
    )
    if member is None:
        return _render(hub, member, "Join", body, status, signed=email)
    return _render(hub, member, "Setup", body, status, here="/join")


@signed_in
async def join_page(request: Request, hub: _Hub, email: str, member: Member | None) -> Response:
    return _join(hub, email, member)


@signed_in
async def join_laptop(request: Request, hub: _Hub, email: str, member: Member | None) -> Response:
    """ "Join with this laptop": makes a laptop member, then back to the one Setup page, where
    the join command is. The API's /v1/join does not look at read_only, so the refusal for a
    read-only member, who has no laptop, is made here, before any code exists."""
    if member is None:
        today = hub.cfg.today(hub.clock())
        # add_member returns the existing member for this email, so a read-only member that a
        # concurrent request just created is caught by the check below as well.
        member = hub.store.add_member(email, default_name(email), read_only=False, today=today)
    if member.read_only:
        return _join(hub, email, member, status=409)
    return RedirectResponse("/join#join", status_code=303)


async def to_join(request: Request) -> Response:
    return RedirectResponse("/join", status_code=303)


@signed_in
async def join_readonly(request: Request, hub: _Hub, email: str, member: Member | None) -> Response:
    if member is None:
        today = hub.cfg.today(hub.clock())
        hub.store.add_member(email, default_name(email), read_only=True, today=today)
    return RedirectResponse("/", status_code=303)


def _team_choice(hub: _Hub, member: Member | None) -> pages.TeamChoice | None:
    """A sharing member's Linear team and choices in hub+linear mode; None otherwise."""
    linear = hub.cfg.linear if hub.cfg.record == "hub+linear" else None
    if linear is None or member is None or member.read_only:
        return None
    found = hub.store.linear_teams(member.id)
    choices = tuple(team_choices(found, linear.team))
    return pages.TeamChoice(team_for(found, linear.team), choices, bool(found.checked))


def _me(hub: _Hub, member: Member, *, error: str | None = None, status: int = 200) -> Response:
    team = _team_choice(hub, member)
    body = pages.me_page(member, hub.store.devices(member.id), error, team)
    return _render(hub, member, "Me", body, status, here="/me")


@members
async def me_page(request: Request, hub: _Hub, member: Member) -> Response:
    return _me(hub, member)


@members
async def me_rename(request: Request, hub: _Hub, member: Member) -> Response:
    name = str((await request.form()).get("name", "")).strip()
    reasons = hub.store.rename_member(member.id, name)
    if "taken" in reasons:
        return _me(hub, member, error="That name is taken.", status=400)
    if reasons:
        error = f"A name is up to {MAX_NAME} letters, spaces and . ' - and starts with a letter."
        return _me(hub, member, error=error, status=400)
    return RedirectResponse("/me", status_code=303)


@members
async def me_linear_team(request: Request, hub: _Hub, member: Member) -> Response:
    """The member's pick of the team their Linear issues go to: one of team_choices."""
    choice = _team_choice(hub, member)
    if choice is None:
        return _message(hub, member, "Not found", "This hub keeps no Linear issues for you.", 404)
    team = str((await request.form()).get("team", ""))
    if team not in choice.choices:
        return _me(hub, member, error="Pick one of the teams listed.", status=400)
    hub.store.choose_linear_team(member.id, team)
    return RedirectResponse("/me", status_code=303)


@members
async def me_remove_device(request: Request, hub: _Hub, member: Member) -> Response:
    token_hash = str((await request.form()).get("device", ""))
    if token_hash not in {d.token_hash for d in hub.store.devices(member.id)}:
        return _message(hub, member, "Not found", "No such laptop.", 404)
    hub.store.remove_device(token_hash)
    return RedirectResponse("/me", status_code=303)


@members
async def me_leave(request: Request, hub: _Hub, member: Member) -> Response:
    if (await request.form()).get("confirm") != "yes":
        return _me(hub, member, error="Tick the box to leave.", status=400)
    hub.store.remove_member(member.id)
    return RedirectResponse("/join", status_code=303)


def _admin(hub: _Hub, member: Member, *, error: str | None = None, status: int = 200) -> Response:
    body = pages.admin_page(hub.store.members(), member, error)
    return _render(hub, member, "Admin", body, status, here="/admin")


@members
async def admin_page(request: Request, hub: _Hub, member: Member) -> Response:
    if not _is_admin(hub.cfg, member):
        return _message(hub, member, "Admins only", "This page is for the hub's admins.", 403)
    return _admin(hub, member)


@members
async def admin_remove(request: Request, hub: _Hub, member: Member) -> Response:
    """Permanent, so it needs the ticked box like Leave: without it nothing is deleted."""
    if not _is_admin(hub.cfg, member):
        return _message(hub, member, "Admins only", "This page is for the hub's admins.", 403)
    form = await request.form()
    try:
        target = int(str(form.get("member_id", "")))
    except ValueError:
        target = 0
    if not 0 < target <= MAX_ROW_ID:  # also keeps an id SQLite cannot hold out of the store
        return _message(hub, member, "Bad request", "No such member.", 400)
    if form.get("confirm") != "yes":
        error = "Tick the box to remove a member. Nothing was removed."
        return _admin(hub, member, error=error, status=400)
    hub.store.remove_member(target)
    return RedirectResponse("/admin", status_code=303)


@members
async def ask_page(request: Request, hub: _Hub, member: Member) -> Response:
    """The question comes in a POST body: from this page's box and chips as `question`, from
    the Projects search box's Ask button as `q`. Never from a URL."""
    question, result, status, try_asking = "", Safe(""), 200, []
    if request.method == "POST":
        form = await request.form()
        question = str(form.get("question") or form.get("q") or "").strip()
        if not question or len(question) > pages.MAX_QUESTION:
            message = f"Ask a question of up to {pages.MAX_QUESTION} characters."
            result, status = tag('<p class="err" role="alert">{}</p>', message), 400
        else:
            today = hub.cfg.today(hub.clock())
            result = pages.answer(await hub.assistant.ask(question), question, today)
    else:
        try_asking = pages.suggestions(hub.store.team_items())
    body = pages.ask_page(question, result, try_asking=try_asking)
    return _render(hub, member, "Ask", body, status, here="/ask")


@members
async def overlaps_page(request: Request, hub: _Hub, member: Member) -> Response:
    computed, shown = _overlaps(hub, hub.store.team_items())
    body = pages.overlaps_page(computed, shown, hub.cfg.today(hub.clock()))
    return _render(hub, member, "Overlaps", body, here="/overlaps")


def build_web_app(
    store: Store,
    cfg: HubConfig,
    *,
    clock: Clock,
    verifier: SignIn | None,
    assistant: object | None = None,
) -> Starlette:
    """The web listener's app. `assistant` None hides Ask and Overlaps (their routes 404)."""
    routes = [
        Route("/healthz", healthz),
        Route("/", projects_page),
        Route("/people/{member_id:int}", person_page),
        Route("/flow", flow_moved),
        Route("/lessons", lessons_page),
        Route("/join", join_page),
        Route("/join/laptop", join_laptop, methods=["POST"]),
        Route("/join/readonly", join_readonly, methods=["POST"]),
        # Opened rather than submitted (a shared link, the back button, a sign-in redirect):
        # back to Join, where the button makes the code.
        Route("/join/laptop", to_join, methods=["GET"]),
        Route("/join/readonly", to_join, methods=["GET"]),
        Route("/me", me_page),
        Route("/me/name", me_rename, methods=["POST"]),
        Route("/me/linear-team", me_linear_team, methods=["POST"]),
        Route("/me/devices/remove", me_remove_device, methods=["POST"]),
        Route("/me/leave", me_leave, methods=["POST"]),
        Route("/admin", admin_page),
        Route("/admin/remove", admin_remove, methods=["POST"]),
    ]
    if assistant is not None:
        routes += [
            Route("/ask", ask_page, methods=["GET", "POST"]),
            Route("/overlaps", overlaps_page),
        ]
    app = Starlette(routes=routes, middleware=[Middleware(_Hardening)])
    app.state.hub = _Hub(store, cfg, clock, verifier, assistant)
    return app
