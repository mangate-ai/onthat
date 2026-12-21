"""The laptop API: `/v1/*` on 127.0.0.1, which Caddy fronts at onthat-api.

Every route but /v1/join needs a device's bearer token. A push carries the device's whole
shared set; items that fail the checks, or come from a repo the config's never_share names,
are dropped and listed as `rejected`. One push per device per 30 s, except a push that only
removes or unshares items, so unshare is always at once, also for an item that already left
the board (its kept pack goes with it).
The same app mounts the assistant's read server under /internal/, which refuses anything
that came through Caddy. Errors are logged by exception type and route, never values.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime, timedelta

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from onthat.hub.config import HubConfig
from onthat.hub.linear import team_for
from onthat.hub.store import MAX_ITEMS, MAX_LABEL, Device, DeviceGone, Store
from onthat.shared import ID_RE, Item, check_shared, item_from_wire, repo_matches

Clock = Callable[[], datetime]  # UTC-aware now

SCHEMA = "onthat.hub/v1"
MAX_BODY = 1024 * 1024  # 200 items with full context packs in a non-Latin script fit
PUSH_EVERY = timedelta(seconds=30)
MAX_WEEKS = 52
# What the store mints: a prefix and url-safe base64. Anything else is refused before the
# store hashes it, which would raise on text such as a lone surrogate.
CODE_RE = re.compile(r"ontj_[A-Za-z0-9_-]{1,100}")
TOKEN_RE = re.compile(r"ont_[A-Za-z0-9_-]{1,100}")

log = logging.getLogger("onthat.hub")


class _TooLarge(Exception):
    pass


def _error(status: int, error: str, **extra: object) -> JSONResponse:
    return JSONResponse({"error": error, **extra}, status_code=status)


class _RefuseProxiedInternal:
    """/internal/* is for the hub's own assistant on 127.0.0.1; Caddy stamps X-Via-Caddy."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["path"].startswith("/internal")
            and any(name == b"x-via-caddy" for name, _ in scope["headers"])
        ):
            await _error(403, "forbidden")(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _sans_day(item: Item) -> Item:
    """The item with active_on blanked, for comparing everything a day passing can't move."""
    return replace(item, active_on="")


class _Pushes:
    """Per device, in memory: when it last pushed, and the items it last had accepted.
    After a restart nothing is remembered, which only ever lets a push through."""

    def __init__(self) -> None:
        self._last: dict[str, tuple[datetime, dict[str, Item]]] = {}

    def only_removes(self, token_hash: str, items: list[Item], unshares: bool) -> bool:
        """Every item is one already accepted, unchanged but for active_on (a day passing is
        not a change), and at least one is gone, or the push unshares something of the
        member's (`unshares`, from Store.owns_any): an unshare may name an item that already
        left the board, so the set itself need not shrink. Unknown ids count for nothing."""
        if token_hash not in self._last:
            return False
        _, accepted = self._last[token_hash]

        def unchanged(it: Item) -> bool:
            before = accepted.get(it.id)
            return before is not None and _sans_day(before) == _sans_day(it)

        shrinks = len(items) < len(accepted) or unshares
        return shrinks and all(unchanged(it) for it in items)

    def wait_seconds(self, token_hash: str, now: datetime) -> int:
        """0 when the device may push now, else the whole seconds until it may."""
        if token_hash not in self._last:
            return 0
        left = (self._last[token_hash][0] + PUSH_EVERY - now).total_seconds()
        return math.ceil(left) if left > 0 else 0

    def record(
        self, token_hash: str, accepted: list[Item], now: datetime, *, removal: bool
    ) -> None:
        at = self._last[token_hash][0] if removal else now  # a removal does not use the slot
        self._last[token_hash] = (at, {it.id: it for it in accepted})

    def forget(self, token_hash: str) -> None:
        self._last.pop(token_hash, None)


async def _read_json(request: Request) -> object:
    """The parsed body. Raises _TooLarge past MAX_BODY, ValueError when it is not JSON."""
    size, chunks = 0, []
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            raise _TooLarge
        chunks.append(chunk)
    return json.loads(b"".join(chunks))


MAX_GROUPS = 200
MAX_GROUPED = 1000  # project names in all of a team's groups together


def _group_reasons(groups: object) -> list[str] | None:
    """Check reasons for a team-group set ([] when clean), or None when it is not a list of
    {"name": str, "projects": [str]}."""
    if not isinstance(groups, list):
        return None
    if len(groups) > MAX_GROUPS:
        return ["too_many:group"]
    reasons: list[str] = []
    grouped = 0
    for g in groups:
        if not (
            isinstance(g, dict)
            and isinstance(g.get("name"), str)
            and isinstance(g.get("projects"), list)
            and all(isinstance(p, str) for p in g["projects"])
        ):
            return None
        grouped += len(g["projects"])
        if grouped > MAX_GROUPED:
            return ["too_many:project"]
        reasons += check_shared("group", g["name"])
        for project in g["projects"]:
            reasons += check_shared("project", project)
    return sorted(set(reasons))


def build_api_app(
    store: Store,
    cfg: HubConfig,
    *,
    clock: Clock,
    extra_routes: list | None = None,
    on_put: Callable[[], None] | None = None,
    onthat_commit: Callable[[], str | None] | None = None,
) -> Starlette:
    """`on_put` runs after a push is stored: it wakes the maintenance loop's Linear pass.
    `onthat_commit` says which commit the hub last deployed healthy: laptops update to it."""
    pushes = _Pushes()
    linear = cfg.linear if cfg.record == "hub+linear" else None

    def record_for(member_id: int) -> dict:
        """What the laptop needs to name an item's Linear destination in its approval: this member's
        team (team_for). An older laptop also reads ticket_prefixes, and with none it sends no
        ticket. With tickets on, also this member's open tickets, the workspace to build their links
        from, where each of their items goes in Linear and the number of each one's own issue (never
        the Linear user id, team or ticket ids); an older laptop ignores these keys."""
        team = team_for(store.linear_teams(member_id), linear.team) if linear else ""
        record = {"mode": cfg.record, "team": team, "ticket_prefixes": []}
        if linear and linear.tickets:
            record["tickets"] = [t.to_wire() for t in store.linear_tickets(member_id).tickets]
            record["workspace"] = store.linear_workspace()
            record["links"] = store.linear_link_states(member_id)
            record["issues"] = store.linear_issue_numbers(member_id)  # links stay as they were
        return record

    # the names of the team's own tool onthat_check also asks, or None; an older laptop ignores it
    ask = cfg.also_ask
    also_ask = {"name": ask.name, "server": ask.server, "tools": list(ask.tools)} if ask else None
    # repos never sent to Onthat: a laptop takes back what it shared from them; an older laptop
    # ignores the key, and its pushes of them are refused
    never_share = list(cfg.never_share)

    def device(request: Request) -> Device | None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not TOKEN_RE.fullmatch(token):
            return None
        return store.device_for_token(token, cfg.today(clock()))

    async def body(request: Request) -> object | Response:
        try:
            return await _read_json(request)
        except _TooLarge:
            return _error(413, "too_large")
        except (ValueError, RecursionError):  # not JSON, not UTF-8, or nested too deep
            return _error(400, "bad_request")

    async def join(request: Request) -> Response:
        data = await body(request)
        if isinstance(data, Response):
            return data
        if not isinstance(data, dict):
            return _error(400, "bad_request")
        code, label = data.get("code"), data.get("label")
        label = label.strip() if isinstance(label, str) and label.strip() else "machine"
        if len(label) > MAX_LABEL or not label.isprintable():
            return _error(400, "bad_label")
        if not isinstance(code, str) or not CODE_RE.fullmatch(code):
            return _error(410, "code_invalid")
        redeemed = store.redeem_join_code(code, label, clock())
        if redeemed is None:
            return _error(410, "code_invalid")
        token, member = redeemed
        return JSONResponse({"token": token, "name": member.name})

    async def put_items(request: Request) -> Response:
        dev = device(request)
        if dev is None:
            return _error(401, "unauthorized")
        data = await body(request)
        if isinstance(data, Response):
            return data
        unshared = data.get("unshared", []) if isinstance(data, dict) else None
        if (
            not isinstance(data, dict)
            or data.get("schema") != SCHEMA
            or not isinstance(data.get("items"), list)
            or not isinstance(unshared, list)
            or not all(isinstance(i, str) for i in unshared)
        ):
            return _error(400, "bad_schema")
        if len(data["items"]) > MAX_ITEMS:
            return _error(413, "too_many_items")
        items: list[Item] = []
        rejected: list[dict] = []
        for raw in data["items"]:
            item, reasons = item_from_wire(raw)
            if item is None:
                raw_id = raw.get("id") if isinstance(raw, dict) else None
                shown = raw_id if isinstance(raw_id, str) and ID_RE.fullmatch(raw_id) else ""
                rejected.append({"id": shown, "reason": ",".join(reasons)})
            elif repo_matches(item.repo, cfg.never_share):  # never stored
                rejected.append({"id": item.id, "reason": "never_share"})
            elif any(it.id == item.id for it in items):
                rejected.append({"id": item.id, "reason": "duplicate"})
            else:
                items.append(item)
        now = clock()
        unshared_ids = [i for i in unshared if ID_RE.fullmatch(i)]
        unshares = bool(unshared_ids) and store.owns_any(dev.member_id, unshared_ids)
        removal = not rejected and pushes.only_removes(dev.token_hash, items, unshares)
        wait = 0 if removal else pushes.wait_seconds(dev.token_hash, now)
        if wait:
            headers = {"Retry-After": str(wait)}
            return JSONResponse({"error": "too_many_pushes"}, status_code=429, headers=headers)
        try:
            result = store.put_items(dev, items, unshared_ids, cfg.today(now))
        except DeviceGone:  # removed after this request signed in
            return _error(401, "unauthorized")
        dropped = {item_id for item_id, _ in result.rejected}
        rejected += [{"id": item_id, "reason": reason} for item_id, reason in result.rejected]
        kept = [it for it in items if it.id not in dropped]
        pushes.record(dev.token_hash, kept, now, removal=removal)
        if on_put is not None:
            on_put()
        return JSONResponse({"accepted": result.accepted, "rejected": rejected})

    async def get_items(request: Request) -> Response:
        dev = device(request)
        if dev is None:
            return _error(401, "unauthorized")
        now = clock()
        team = store.team_items(exclude_token_hash=dev.token_hash, mine_member_id=dev.member_id)
        kept = store.past_packs(mine_member_id=dev.member_id, today=cfg.today(now))
        version, groups = store.groups()
        # a teammate's Linear stamp goes to no laptop: none reads it, and an older laptop
        # drops a pulled item whose stamp it does not know (ticket:)
        items = [t.to_wire() | ({} if t.mine else {"linear": ""}) for t in team]
        return JSONResponse(
            {
                "as_of": now.isoformat(),
                "items": items,
                "packs": [k.to_wire() for k in kept],  # every member's, the caller's own too
                "groups_version": version,
                "groups": groups,
                "record": record_for(dev.member_id),
                "also_ask": also_ask,
                "never_share": never_share,
                # an older laptop ignores it; None when the hub does not know its version
                "onthat_commit": onthat_commit() if onthat_commit else None,
            }
        )

    async def get_groups(request: Request) -> Response:
        if device(request) is None:
            return _error(401, "unauthorized")
        version, groups = store.groups()
        return JSONResponse({"version": version, "groups": groups})

    async def put_groups(request: Request) -> Response:
        dev = device(request)
        if dev is None:
            return _error(401, "unauthorized")
        data = await body(request)
        if isinstance(data, Response):
            return data
        version = data.get("version") if isinstance(data, dict) else None
        groups = data.get("groups") if isinstance(data, dict) else None
        reasons = _group_reasons(groups)
        if reasons is None or not isinstance(version, int) or isinstance(version, bool):
            return _error(400, "bad_schema")
        if reasons:
            return _error(400, "rejected", reasons=reasons)
        clean = [{"name": g["name"].strip(), "projects": g["projects"]} for g in groups]
        try:
            new_version = store.put_groups(version, clean, by=dev)
        except DeviceGone:
            return _error(401, "unauthorized")
        if new_version is None:
            return _error(409, "version_conflict")
        return JSONResponse({"version": new_version})

    async def flow(request: Request) -> Response:
        dev = device(request)
        if dev is None:
            return _error(401, "unauthorized")
        project = request.query_params.get("project", "").strip() or None
        try:
            weeks = int(request.query_params.get("weeks", "8"))
        except ValueError:
            return _error(400, "bad_weeks")
        if cfg.history_weeks <= 0:  # the hub keeps no history
            return JSONResponse({"entries": []})
        weeks = max(1, min(weeks, MAX_WEEKS))
        entries = store.flow(project=project, weeks=weeks, today=cfg.today(clock()))
        return JSONResponse({"entries": [asdict(e) for e in entries]})

    async def leave(request: Request) -> Response:
        dev = device(request)
        if dev is None:
            return _error(401, "unauthorized")
        store.remove_device(dev.token_hash)
        pushes.forget(dev.token_hash)
        return Response(status_code=204)

    async def on_error(request: Request, exc: Exception) -> Response:
        path = request.url.path
        route = path if path.startswith("/v1/") else "/internal"  # internal paths hold tokens
        log.error("api: %s on %s", type(exc).__name__, route)
        return _error(500, "internal")

    routes = [
        Route("/v1/join", join, methods=["POST"]),
        Route("/v1/items", put_items, methods=["PUT"]),
        Route("/v1/items", get_items, methods=["GET"]),
        Route("/v1/groups", get_groups, methods=["GET"]),
        Route("/v1/groups", put_groups, methods=["PUT"]),
        Route("/v1/flow", flow, methods=["GET"]),
        Route("/v1/device", leave, methods=["DELETE"]),
        *(extra_routes or []),
    ]
    return Starlette(
        routes=routes,
        middleware=[Middleware(_RefuseProxiedInternal)],
        exception_handlers={Exception: on_error},
    )
