"""The hub's Linear writer: in `record = "hub+linear"` mode every shared item is
also one issue Onthat keeps in its sharer's Linear team, labelled `onthat` and left unassigned:
the description names the sharer, and an assignment by the app would push every share to them.
Its state follows the item's stage (plan: Todo, commit: In Progress, pr: In Review); Onthat
closes it when the item leaves the board (Done after a pull request, else Canceled) or is
unshared (Canceled).

A member's team (team_for) is the one they picked on the Me page, else their only Linear team
Onthat can write to, else the hub's `team`. The writer looks their teams up by email once a day.
The hub opens an item's issue in the team its approval named, if that is one of the member's
teams or the hub's. The issue is then updated where it is (moved by hand or not) until the
item is approved for another of those teams, when it moves there.

With `[linear] tickets` on, work approved for the ticket it is (item.linear
"ticket:ENG-123") goes to that ticket instead: one comment for each stage its item reaches and
a move forward to that stage's state, never back and never to a completed or canceled one. Each
write comes only after the ticket, read again, is open and assigned to its sharer, or unassigned
in one of their teams (it is then assigned to them). Onthat never writes a ticket's title or
description, never closes it, and leaves it as it is, comments and all, when its item is
unshared or leaves the board. For their laptops to offer, the writer keeps each member's open
tickets, read again every ten minutes.

A small client over Linear's GraphQL API. It signs in as Onthat's own Linear app (client
credentials), so issues show as made by Onthat and not by a person, or, without the app, with an
API key, whose owner Linear shows as their author. It checks the HTTP status before reading a reply,
creates no label but `onthat`, and moves only the issues Onthat opened and, forward, the tickets
approved work names. The writer runs from the hub's maintenance loop: one pass over pending
items, each failure logged by exception type only and retried on the next pass. Linear text is
never read back: only ids, the team's state names and types and, with tickets on, the titles
and state names of members' open tickets, control characters dropped, for their own laptops,
as untrusted data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from onthat.hub.config import HubConfig, LinearConfig
from onthat.hub.store import LinearLink, LinearRow, LinearTeams, Member, OpenTicket, Store
from onthat.shared import CONTROL_CATEGORIES, STAGES, TEAM_KEY_RE, TICKET_RE, WORKSPACE_RE, Item

API_URL = "https://api.linear.app/graphql"
TOKEN_URL = "https://api.linear.app/oauth/token"
# The app's scope: it reads, and creates, updates and moves issues. Linear itself then refuses
# a label or a comment, so a workspace `onthat` label must exist, and an earlier comment stays.
SCOPE = "read,issues:create"
TICKET_SCOPE = "read,issues:create,comments:create"  # with tickets on, it also comments
SIGN_IN_PAUSE = timedelta(minutes=1)  # a failed sign-in is not tried again sooner
LABEL = "onthat"
CLOSED = "closed"  # a link's stage once Onthat closed its issue
STOPPED = "stopped"  # a ticket link's stage once its ticket refused a later write
TIMEOUT_S = 10
LOOK_UP_EVERY = timedelta(days=1)  # how often a member's Linear teams are looked up again
MAX_TEAMS = 50  # a member's teams one lookup reads
TICKETS_EVERY = timedelta(minutes=10)  # how often a member's open tickets are read again
MAX_ASSIGNED = 50  # a member's assigned open issues one refresh reads
MAX_UNASSIGNED = 30  # the open unassigned issues in their teams one refresh reads
NUMBERS_PER_PASS = 25  # numbers of Onthat's issues from before it kept them, looked up a pass
TITLE_MAX = 100  # a ticket's title as the hub keeps it, clipped to the headline limit
MAX_ERROR_BODY = 65_536  # bytes of a refusal read, for Linear's error codes
_OPERATION = re.compile(r"(?:query|mutation) (\w+)")
_CODE = re.compile(r"[A-Z][A-Z_]{1,39}")  # Linear's error codes, like FORBIDDEN
RATE_LIMITED = "RATELIMITED"  # Linear's code for too many calls, whatever the HTTP status
_OAUTH_CODE = re.compile(r"[a-z_]{1,40}")  # OAuth's error codes, like invalid_client

# (request body, headers) -> (HTTP status, response body)
Transport = Callable[[bytes, dict[str, str]], tuple[int, bytes]]
# (form-encoded token request) -> (HTTP status, response body)
SignIn = Callable[[bytes], tuple[int, bytes]]

log = logging.getLogger("onthat.hub")


class LinearError(Exception):
    """A failed call. The message names the call, the failure and Linear's error codes (a
    fixed vocabulary), never the reply's text or the key: the hub logs it."""


class Refused(LinearError):
    """Linear answered and said no (a 4xx other than 401 and 429, or a GraphQL error), and not
    for a rate limit (RATE_LIMITED): sending the same call again would get the same answer."""


class UnusableTeam(LinearError):
    """A team Onthat can't keep issues in: Onthat can't see it (a private team the app was not
    given), or its workflow lacks a state."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def urllib_transport(body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    return _post(API_URL, body, headers)


def urllib_sign_in(body: bytes) -> tuple[int, bytes]:
    return _post(TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"})


def _post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read(MAX_ERROR_BODY)
        except OSError:
            return err.code, b""


def _codes(reply: object) -> list[str]:
    """The error codes in a GraphQL reply that look like codes ("FORBIDDEN"), each once."""
    errors = reply.get("errors") if isinstance(reply, dict) else None
    codes: list[str] = []
    for error in errors if isinstance(errors, list) else []:
        extensions = error.get("extensions") if isinstance(error, dict) else None
        code = extensions.get("code") if isinstance(extensions, dict) else None
        if isinstance(code, str) and _CODE.fullmatch(code) and code not in codes:
            codes.append(code)
    return codes


class LinearClient:
    """With `app` (client id, secret) it signs in as that app, keeps the token for every call
    and signs in again once when Linear answers 401, which it does before running anything;
    `api_key` is then never used."""

    def __init__(
        self,
        api_key: str,
        transport: Transport | None = None,
        *,
        app: tuple[str, str] | None = None,
        sign_in: SignIn | None = None,
        clock: Callable[[], datetime] = _utcnow,
        scope: str = SCOPE,
    ) -> None:
        self._key, self._app, self._scope = api_key, app, scope
        self._send = transport or urllib_transport
        self._sign_in, self._clock = sign_in or urllib_sign_in, clock
        self._token: str | None = None
        self._failed_at: datetime | None = None

    def _authorization(self) -> str:
        if self._app is None:
            return self._key
        if self._token is None:
            self._token = self._new_token()
        return f"Bearer {self._token}"

    def _new_token(self) -> str:
        now = self._clock()
        if self._failed_at is not None and now - self._failed_at < SIGN_IN_PAUSE:
            raise LinearError("SignIn: paused after a failed sign-in")
        client_id, secret = self._app
        form = {"grant_type": "client_credentials", "client_id": client_id}
        form |= {"client_secret": secret, "scope": self._scope}
        try:
            status, raw = self._sign_in(urllib.parse.urlencode(form).encode())
        except OSError as exc:  # unreachable or timed out: paused like a refusal
            self._failed_at = now
            raise LinearError("SignIn: unreachable") from exc
        try:
            reply = json.loads(raw)
        except ValueError:
            reply = None
        token = reply.get("access_token") if isinstance(reply, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            self._failed_at = now
            code = reply.get("error") if isinstance(reply, dict) else None
            code = code if isinstance(code, str) and _OAUTH_CODE.fullmatch(code) else ""
            raise LinearError(f"SignIn: http {status} {code}".strip())
        self._failed_at = None
        return token

    def _call(self, query: str, variables: dict, result: str | None = None) -> dict:
        body = json.dumps({"query": query, "variables": variables}).encode()
        headers = {"Authorization": self._authorization(), "Content-Type": "application/json"}
        status, raw = self._send(body, headers)
        if status == 401 and self._app is not None:  # the token expired or was revoked
            self._token = None
            headers["Authorization"] = self._authorization()
            status, raw = self._send(body, headers)
            if status == 401:  # a new token refused too: no sign-in per call until the pause
                self._token, self._failed_at = None, self._clock()
        operation = _OPERATION.search(query).group(1)  # Onthat's own names, like LabelCreate
        try:
            reply = json.loads(raw)
        except ValueError:
            reply = None
        codes = _codes(reply)
        named = " ".join(codes[:3])
        limited = RATE_LIMITED in codes  # never a refusal: the same call goes through later
        if status != 200:
            refused = 400 <= status < 500 and status not in (401, 429) and not limited
            error = Refused if refused else LinearError
            raise error(f"{operation}: http {status} {named}".strip())
        if reply is None:
            raise LinearError(f"{operation}: not json")
        if (
            not isinstance(reply, dict)
            or reply.get("errors")
            or not isinstance(reply.get("data"), dict)
        ):
            error = LinearError if limited else Refused
            raise error(f"{operation}: graphql error {named}".strip())
        data = reply["data"]
        if result is not None and not (data.get(result) or {}).get("success"):
            raise Refused(f"{operation}: {result} failed")
        return data

    def team_nodes(self, key: str) -> tuple[str, list[dict]]:
        """(team id, its workflow state nodes: id, name, type, position)."""
        data = self._call(
            "query Team($key: String!) { teams(filter: {key: {eq: $key}})"
            " { nodes { id states { nodes { id name type position } } } } }",
            {"key": key},
        )
        if not data["teams"]["nodes"]:
            raise UnusableTeam(f"no such team {key}")  # a key Onthat checked (TEAM_KEY_RE)
        team = data["teams"]["nodes"][0]
        return team["id"], team["states"]["nodes"]

    def team(self, key: str) -> tuple[str, dict[str, str]]:
        """(team id, the state id Onthat moves its issues to for each stage, "done" and
        "canceled"), from the team's workflow states (_states)."""
        team_id, nodes = self.team_nodes(key)
        return team_id, _states(nodes)

    def workspace(self) -> str:
        """The workspace's url key, as in linear.app/{key}/issue/ENG-1."""
        data = self._call("query Organization { organization { urlKey } }", {})
        return data["organization"]["urlKey"]

    def open_tickets(self, email: str, teams: list[str]) -> tuple[str, list[dict]]:
        """(the user's Linear id, "" if none; their open issues, then the open unassigned
        ones in `teams`), most recently updated first, in one call. Onthat's own issues (labelled
        `onthat`) are left out of both in the query itself: nobody's, and rewritten at every
        update, they would otherwise crowd the member's tickets out of what is read. With no
        teams the unassigned ones are not asked at all: what an empty `in` filter matches in
        Linear is not known, and it could be every team's."""
        fields = (
            "id identifier title state { name type position } team { key }"
            " labels { nodes { name } }"
        )
        # open, and no label is `onthat` (`every`: true of an issue without labels too). A state's
        # type is matched as text (a StringComparator): unquoted, Linear refuses the query.
        open_ = (
            'state: {type: {nin: ["completed", "canceled"]}},'
            f' labels: {{every: {{name: {{neq: "{LABEL}"}}}}}}'
        )
        params, variables = "$email: String!", {"email": email}
        asked = (
            " users(filter: {email: {eq: $email}}, first: 1) { nodes { id"
            f" assignedIssues(first: {MAX_ASSIGNED}, orderBy: updatedAt, filter: {{{open_}}})"
            f" {{ nodes {{ {fields} }} }} }} }}"
        )
        if teams:
            params, variables = f"{params}, $teams: [String!]", variables | {"teams": teams}
            asked += (
                f" unassigned: issues(first: {MAX_UNASSIGNED}, orderBy: updatedAt, filter:"
                f" {{assignee: {{null: true}}, team: {{key: {{in: $teams}}}}, {open_}}})"
                f" {{ nodes {{ {fields} }} }}"
            )
        data = self._call(f"query OpenTickets({params}) {{{asked} }}", variables)
        users = data["users"]["nodes"]
        assigned = users[0]["assignedIssues"]["nodes"] if users else []
        unassigned = data["unassigned"]["nodes"] if teams else []
        return (users[0]["id"] if users else ""), assigned + unassigned

    def ticket(self, number: str) -> dict | None:
        """The issue with this number, or None when Linear refuses it (not found, or not
        visible to the app), logged with Linear's error codes only. Any other failure, a rate
        limit included, raises, so the caller retries."""
        try:
            data = self._call(
                "query Ticket($id: String!) { issue(id: $id) { id identifier"
                " state { id name type position } team { key } assignee { id email }"
                " labels { nodes { name } } } }",
                {"id": number},
            )
        except Refused as exc:  # its message is safe to log (LinearError)
            log.warning("linear ticket not read (%s)", exc)
            return None
        return data["issue"]

    def comment(self, issue_id: str, body: str) -> None:
        self._call(
            "mutation CommentCreate($issueId: String!, $body: String!) {"
            " commentCreate(input: {issueId: $issueId, body: $body}) { success } }",
            {"issueId": issue_id, "body": body},
            "commentCreate",
        )

    def mark_duplicate(self, issue_id: str, of_id: str) -> None:
        """Marks issue_id a duplicate of of_id."""
        self._call(
            "mutation RelationCreate($issueId: String!, $relatedIssueId: String!) {"
            " issueRelationCreate(input: {issueId: $issueId, relatedIssueId: $relatedIssueId,"
            " type: duplicate}) { success } }",
            {"issueId": issue_id, "relatedIssueId": of_id},
            "issueRelationCreate",
        )

    def onthat_label(self, team_id: str) -> str:
        """The `onthat` label's id for this team (a workspace label or the team's own), made
        for the team if missing. The only label Onthat ever creates."""
        data = self._call(
            "query Labels($name: String!) { issueLabels(filter: {name: {eq: $name}})"
            " { nodes { id team { id } } } }",
            {"name": LABEL},
        )
        for label in data["issueLabels"]["nodes"]:
            if label["team"] is None or label["team"]["id"] == team_id:
                return label["id"]
        data = self._call(
            'mutation LabelCreate($teamId: String!) { issueLabelCreate(input: {name: "onthat",'
            " teamId: $teamId}) { success issueLabel { id } } }",
            {"teamId": team_id},
            "issueLabelCreate",
        )
        return data["issueLabelCreate"]["issueLabel"]["id"]

    def issue_states(self, issue_id: str) -> dict[str, str]:
        """The state ids (_states) of the team the issue is in now, wherever it was moved or
        whatever its team's key became."""
        data = self._call(
            "query IssueTeam($id: String!) { issue(id: $id)"
            " { team { states { nodes { id name type position } } } } }",
            {"id": issue_id},
        )
        return _states(data["issue"]["team"]["states"]["nodes"])

    def issue_team(self, issue_id: str) -> str:
        """The key of the team the issue is in now."""
        data = self._call(
            "query IssueTeamKey($id: String!) { issue(id: $id) { team { key } } }", {"id": issue_id}
        )
        return data["issue"]["team"]["key"]

    def user_teams(self, email: str) -> list[str]:
        """The keys of the Linear teams the user with this email is in; [] if there is none."""
        data = self._call(
            "query UserTeams($email: String!, $first: Int!) { users(filter: {email: {eq: $email}},"
            " first: 1) { nodes { teams(first: $first) { nodes { key } } } } }",
            {"email": email, "first": MAX_TEAMS},
        )
        nodes = data["users"]["nodes"]
        return [team["key"] for team in nodes[0]["teams"]["nodes"]] if nodes else []

    def create_issue(
        self, team_id: str, state_id: str, label_id: str, title: str, description: str
    ) -> tuple[str, str]:
        """(the new issue's id, its number: _number)."""
        new = {"teamId": team_id, "stateId": state_id, "labelIds": [label_id], "title": title}
        new |= {"description": description}
        data = self._call(
            "mutation IssueCreate($input: IssueCreateInput!) { issueCreate(input: $input)"
            " { success issue { id identifier } } }",
            {"input": new},
            "issueCreate",
        )
        issue = data["issueCreate"]["issue"]
        return issue["id"], _number(issue)

    def update_issue(self, issue_id: str, **change: object) -> str:
        """Sets what `change` names (stateId; title and description on an update; teamId and
        addedLabelIds when it moves to another team), and returns the issue's number after it
        (_number): a move to another team gives it a new one."""
        data = self._call(
            "mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id,"
            " input: $input) { success issue { identifier } } }",
            {"id": issue_id, "input": change},
            "issueUpdate",
        )
        return _number(data["issueUpdate"].get("issue"))

    def issue_number(self, issue_id: str) -> str:
        """The issue's number now (_number)."""
        data = self._call(
            "query IssueNumber($id: String!) { issue(id: $id) { identifier } }", {"id": issue_id}
        )
        return _number(data["issue"])

    def delete_comment(self, comment_id: str) -> None:
        """Deletes a comment Onthat made under the earlier rule. Linear refusing it (already
        gone, or written by a key whose comments the app may not delete) leaves the comment and
        is logged, not raised: retrying would be refused forever."""
        try:
            self._call(
                "mutation CommentDelete($id: String!) { commentDelete(id: $id) { success } }",
                {"id": comment_id},
                "commentDelete",
            )
        except Refused as exc:
            log.warning("linear comment left in place (%s)", exc)


def _number(issue: object) -> str:
    """An issue's number as Linear gave it (ENG-12), or "" when there is none a laptop would
    take (TICKET_RE)."""
    number = issue.get("identifier") if isinstance(issue, dict) else None
    return number if isinstance(number, str) and TICKET_RE.fullmatch(number) else ""


def _targets(nodes: list[dict]) -> dict[str, dict]:
    """The state node Onthat moves an issue to for each stage it finds: plan: the first
    unstarted state (Todo); commit: the started one named In Progress, else the first
    started; pr: In Review, else commit's. First is the lowest position."""
    ordered = sorted(nodes, key=lambda s: s["position"])

    def first(kind: str, name: str | None = None) -> dict | None:
        named = (s for s in ordered if s["type"] == kind and name in (None, s["name"].casefold()))
        return next(named, None)

    commit = first("started", "in progress") or first("started")
    found = {"plan": first("unstarted"), "commit": commit}
    found |= {"pr": first("started", "in review") or commit}
    return {stage: node for stage, node in found.items() if node is not None}


def _states(nodes: list[dict]) -> dict[str, str]:
    """The state id for each stage (_targets), plus done and canceled: the first completed
    and the first canceled."""
    ordered = sorted(nodes, key=lambda s: s["position"])

    def first(kind: str) -> str | None:
        return next((s["id"] for s in ordered if s["type"] == kind), None)

    found = _targets(nodes)
    states = {stage: found[stage]["id"] for stage in found}
    states |= {"done": first("completed"), "canceled": first("canceled")}
    if len(states) < 5 or None in states.values():
        raise UnusableTeam("team lacks a workflow state")
    return states


_RANK = {"triage": 0, "backlog": 0, "unstarted": 1, "started": 2}


def _ahead(target: dict, current: dict) -> bool:
    """Whether the target state is further along than the current one: by type (triage and
    backlog, unstarted, started), then position. Never when either is completed or canceled."""
    if target["type"] not in _RANK or current["type"] not in _RANK:
        return False
    return (_RANK[target["type"]], target["position"]) > (
        _RANK[current["type"]],
        current["position"],
    )


def ticket_moves(current: dict, nodes: list[dict]) -> dict[str, str]:
    """For each stage, the name of the state a ticket in `current` moves to (_clean), or ""
    when that would not be forward."""
    found = _targets(nodes)
    return {
        stage: _clean(found[stage]["name"])
        if stage in found and _ahead(found[stage], current)
        else ""
        for stage in ("plan", "commit", "pr")
    }


def _clean(text: str) -> str:
    """Linear text as the hub keeps it for laptops: control characters (a line break, a bidi
    override) dropped."""
    return "".join(c for c in text if unicodedata.category(c) not in CONTROL_CATEGORIES)


def _clean_title(title: str) -> str:
    """A ticket's title as the hub keeps it: _clean, clipped to TITLE_MAX."""
    return _clean(title)[:TITLE_MAX]


def linear_text(row: LinearRow) -> str:
    """The issue's description: the item as shared, and who shared it."""
    item = row.item
    parts = [f"**{item.headline}**", item.details]
    if item.pack:
        parts.append(f"What I learned: {item.pack}")
    parts.append(f"Shared in Onthat by {row.who} · project {item.project} · stage {item.stage}")
    return "\n\n".join(p for p in parts if p)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def team_choices(found: LinearTeams, default: str) -> list[str]:
    """The teams a member's issues may go to: the hub's team, then their own."""
    return [default, *(team for team in found.teams if team != default)]


def team_for(found: LinearTeams, default: str) -> str:
    """The team a member's new issues go to: their pick while it is still one of their
    choices, else their only team, else the hub's."""
    if found.chosen and found.chosen in team_choices(found, default):
        return found.chosen
    return found.teams[0] if len(found.teams) == 1 else default


class LinearWriter:
    def __init__(
        self,
        store: Store,
        cfg: LinearConfig,
        client: LinearClient,
        *,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._store, self._cfg, self._client, self._clock = store, cfg, client, clock
        self._teams: dict[str, tuple[str, dict[str, str]]] = {}  # key: team id, state ids
        self._labels: dict[str, str] = {}  # team id: its `onthat` label id
        self._nodes: dict[str, list[dict]] = {}  # key: its workflow state nodes, for this pass
        self._unnumbered: set[str] = set()  # issue ids Linear gave no number for: asked once

    def run(self) -> None:
        """One pass: look up members' teams that are due and, with tickets on, the workspace's
        url key until it is kept and members' open tickets that are due; then take back unshared
        items, close the issues of items that left the board, and write new and changed ones;
        with tickets on, last, look up the numbers of issues made before the hub kept them."""
        self._nodes = {}
        sharing = [member for member in self._store.members() if not member.read_only]
        for member in sharing:
            if self._due(self._store.linear_teams(member.id).checked, LOOK_UP_EVERY):
                self._try(self._look_up, member)
        if self._cfg.tickets:
            if not self._store.linear_workspace():
                self._try(self._read_workspace)
            for member in sharing:
                if self._due(self._store.linear_tickets(member.id).checked, TICKETS_EVERY):
                    self._try(self._refresh_tickets, member)
        rows = self._store.linear_rows()
        on_board = {(row.item.id, row.member_id) for row in rows}
        for link in self._store.linear_links():
            left = (link.item_id, link.member_id) not in on_board
            if link.unshared:
                self._try(self._withdraw, link)
            elif link.kind == "issue" and link.stage not in ("", CLOSED) and left:  # open
                self._try(self._close, link)
        for row in rows:
            self._try(self._write, row)
        if self._cfg.tickets:  # laptops are told their own issues' numbers only then
            self._number_issues()

    def _number_issues(self) -> None:
        """The numbers of Onthat's own issues on the board that have none (made before the hub
        kept them), at most NUMBERS_PER_PASS a pass: a laptop names the issue an update
        rewrites. An issue Linear gives no number for (gone, or out of the app's sight) is not
        asked again while the hub runs."""
        links = [row.link for row in self._store.linear_rows() if row.link is not None]
        unnumbered = [
            link
            for link in links
            if link.kind == "issue" and not link.number and link.linear_id not in self._unnumbered
        ]
        for link in unnumbered[:NUMBERS_PER_PASS]:
            self._try(self._number, link)

    def _number(self, link: LinearLink) -> None:
        try:
            number = self._client.issue_number(link.linear_id)
        except Refused:
            self._unnumbered.add(link.linear_id)
            raise  # logged, with Linear's error codes only
        if number:
            self._store.save_link_number(link.item_id, link.linear_id, number)
        else:
            self._unnumbered.add(link.linear_id)

    def _try(self, step: Callable, *args: object) -> None:
        try:
            step(*args)
        except Exception as exc:  # retried on the next pass
            # a LinearError's message is safe to log (LinearError); anything else, its type only
            reason = f"{type(exc).__name__}: {exc}" if isinstance(exc, LinearError) else ""
            log.error(
                "linear %s failed (%s)", step.__name__.strip("_"), reason or type(exc).__name__
            )

    def _team(self, team: str) -> tuple[str, dict[str, str]]:
        """A team's id and the state ids Onthat moves its issues to."""
        if team not in self._teams:
            self._teams[team] = self._client.team(team)
        return self._teams[team]

    def _ids(self, team: str) -> tuple[str, dict[str, str], str]:
        """As _team, with the team's `onthat` label id: made only when an issue goes there."""
        team_id, states = self._team(team)
        if team_id not in self._labels:
            self._labels[team_id] = self._client.onthat_label(team_id)
        return team_id, states, self._labels[team_id]

    def _team_nodes(self, team: str) -> list[dict]:
        """A team's workflow state nodes, read once a pass: where its tickets move to."""
        if team not in self._nodes:
            self._nodes[team] = self._client.team_nodes(team)[1]
        return self._nodes[team]

    def _due(self, checked: str, every: timedelta) -> bool:
        """Whether what was looked up at `checked` (ISO time) is `every` old."""
        try:
            return self._clock() - datetime.fromisoformat(checked) >= every
        except (TypeError, ValueError):  # never looked up
            return True

    def _read_workspace(self) -> None:
        """The workspace's url key, which laptops build ticket links from: kept only when it is
        one (WORKSPACE_RE), so a link carries nothing else, and read again next pass if not."""
        key = self._client.workspace()
        if isinstance(key, str) and WORKSPACE_RE.fullmatch(key):
            self._store.save_linear_workspace(key)

    def _refresh_tickets(self, member: Member) -> None:
        """The member's open tickets, read again in one call: theirs, then the unassigned ones
        in their usable teams, each with where each stage would move it (ticket_moves). Onthat's
        own issues (labelled `onthat`), numbers a laptop would refuse (TICKET_RE) and tickets in
        a team Onthat can't read are left out; a member who is no Linear user gets an empty list.
        Any other failure keeps the last list, to be read again on the next pass."""
        teams = list(self._store.linear_teams(member.id).teams)
        user_id, nodes = self._client.open_tickets(member.email, teams)
        if not user_id:  # no ticket is theirs, and they have no teams
            nodes = []
        tickets = []
        for node in nodes:
            number, state, team = node["identifier"], node["state"], node["team"]["key"]
            if not isinstance(number, str) or not TICKET_RE.fullmatch(number):
                continue
            if any(label["name"] == LABEL for label in node["labels"]["nodes"]):
                continue
            try:
                moves = ticket_moves(state, self._team_nodes(team))
            except UnusableTeam:
                continue
            title, status = _clean_title(node["title"]), _clean(state["name"])
            tickets.append(OpenTicket(number, title, status, team, node["id"], moves))
        self._store.save_linear_tickets(member, user_id, tickets, self._clock().isoformat())

    def _look_up(self, member: Member) -> None:
        """The member's Linear teams that Onthat can keep issues in. A team the key can't see,
        whose workflow lacks a state Onthat needs, or whose key a laptop would refuse
        (TEAM_KEY_RE) is left out; any other failure keeps the last lookup, to be tried again on
        the next pass."""
        usable = []
        for team in self._client.user_teams(member.email):
            if not isinstance(team, str) or not TEAM_KEY_RE.fullmatch(team):
                continue
            try:
                self._team(team)
            except UnusableTeam:
                continue
            usable.append(team)
        self._store.save_linear_teams(member, usable, self._clock().isoformat())

    def _approved_team(self, item: Item, member_id: int) -> str | None:
        """The team the item's approval names, if the hub may put this member's issues there
        (one of team_choices); None for work approved without a Linear line or for elsewhere."""
        kind, _, team = item.linear.partition(":")
        if kind != "issue":
            return None
        return (
            team
            if team in team_choices(self._store.linear_teams(member_id), self._cfg.team)
            else None
        )

    def _withdraw(self, link: LinearLink) -> None:
        """Cancels an open issue; a closed one stays as it was closed (Done stays Done). A
        ticket stays as it is, comments and all: only its link goes."""
        if link.kind == "comment":  # made under the earlier rule, on someone else's ticket
            self._client.delete_comment(link.linear_id)
        elif link.kind == "issue" and link.stage != CLOSED:
            self._cancel(link.linear_id)
        self._store.drop_linear_link(link.item_id)

    def _cancel(self, issue_id: str) -> None:
        """Moves one of Onthat's own issues to its team's canceled state."""
        canceled = self._client.issue_states(issue_id)["canceled"]
        self._client.update_issue(issue_id, stateId=canceled)

    def _close(self, link: LinearLink) -> None:
        """Its item left the board: Done after a pull request, else Canceled. The link is then
        CLOSED, so it is not closed or canceled again, and an item back on the board reopens it."""
        states = self._client.issue_states(link.linear_id)
        self._client.update_issue(
            link.linear_id, stateId=states["done" if link.stage == "pr" else "canceled"]
        )
        self._store.linear_sent(link.item_id, link.sent, CLOSED)

    def _write(self, row: LinearRow) -> None:
        """An issue is written for its item's approval (item.linear). While that approval is
        the one its link was written for, the issue is updated where it is, with the states of
        the team it is in now (moved by hand or not); approved for another of the member's
        teams, it moves there. A link from before links recorded their approval counts as
        written for the item's approval if the item is as it was last written or names no team
        it could move to, else (approved again since, or back on the board) for the team its
        issue is in now: one call, once.

        With tickets on, work approved for a ticket goes to it (_write_ticket), unless its link
        is Onthat's own issue for that same approval (the ticket failed its first check), which is
        updated as above. A ticket's link never takes this path: an item on a ticket approved
        for an issue again ("Not this ticket") leaves the ticket as it is and gets Onthat's own
        issue, as an item without a link does, unless its link stopped: then nothing more is
        written for it, and no issue of Onthat's own is opened halfway through."""
        text = linear_text(row)
        sent, link, item = _hash(text), row.link, row.item
        to_ticket = self._cfg.tickets and item.linear.startswith("ticket:")
        if not to_ticket and not item.linear.startswith("issue:"):
            return  # stays on the hub: approved without this line, or for a ticket with tickets off
        if link is not None and link.kind == "comment":  # earlier rule, approved again since
            if not to_ticket and self._approved_team(item, row.member_id) is None:
                return  # no issue of its own can replace it: the comment stays
            self._client.delete_comment(link.linear_id)  # the item gets its ticket or own issue
            self._store.drop_linear_link(item.id)
            link = None
        fallback = link is not None and (link.kind, link.approved) == ("issue", item.linear)
        if to_ticket and not fallback:
            self._write_ticket(row, link)
            return
        if link is not None and link.kind == "ticket":  # approved for an issue
            if link.stage == STOPPED:
                return  # its ticket refused it: it stays stopped
            self._store.drop_linear_link(item.id)  # "Not this ticket": the ticket stays as it is
            link = None
        if link is not None and not link.approved:
            unchanged = (link.sent, link.stage) == (sent, item.stage)
            if unchanged or self._approved_team(item, row.member_id) is None:
                approved = item.linear  # as last written, or nowhere it could move: no call
            else:
                approved = f"issue:{self._client.issue_team(link.linear_id)}"
            self._store.approve_link(item.id, approved)
            link = replace(link, approved=approved)
        if link is not None and link.approved == item.linear:  # approved where it is
            if (link.sent, link.stage) == (sent, item.stage):
                return  # unchanged, and not closed since
            state = self._client.issue_states(link.linear_id)[item.stage]
            number = self._client.update_issue(
                link.linear_id, stateId=state, title=item.headline, description=text
            )
            self._store.linear_sent(item.id, sent, item.stage, number=number)
            return
        team = self._approved_team(item, row.member_id)
        if team is None:
            return  # approved for a team this member's issues don't go to: stays on the hub
        team_id, states, label_id = self._ids(team)
        state = states[item.stage]
        if link is not None:  # approved again, for another of the member's teams: it moves
            number = self._client.update_issue(
                link.linear_id,
                stateId=state,
                title=item.headline,
                description=text,
                teamId=team_id,
                addedLabelIds=[label_id],
            )
            self._store.linear_sent(item.id, sent, item.stage, item.linear, number=number)
            return
        linear_id, number = self._client.create_issue(team_id, state, label_id, item.headline, text)
        self._store.save_linear_link(
            item.id, row.member_id, linear_id, sent, item.stage, item.linear, number=number
        )

    def _write_ticket(self, row: LinearRow, link: LinearLink | None) -> None:
        """Work approved for a ticket (item.linear "ticket:N"), each write only after the
        ticket, read again, passes the check (_theirs). The first write (no link to it yet)
        cancels Onthat's own issue for the item, if open, and marks it the ticket's duplicate,
        assigns an unassigned ticket to the sharer, moves it forward (_move_forward) and adds the
        item as a comment. A ticket that fails the check then gets nothing: the item gets Onthat's
        own issue instead (_own_issue_instead). A link to another ticket is only replaced: that
        ticket is left as it is. Later writes: _ticket_stage."""
        item = row.item
        if link is not None and link.kind == "ticket" and link.approved == item.linear:
            self._ticket_stage(row, link)
            return
        ticket = self._client.ticket(item.linear.removeprefix("ticket:"))
        own = link if link is not None and link.kind == "issue" else None  # never a ticket link
        if not self._theirs(ticket, row.member_id):
            self._own_issue_instead(row, own)
            return
        if own is not None and own.stage != CLOSED:  # a closed one stays as it was closed
            self._step("own issue cancel", self._cancel, own.linear_id)
            self._step("duplicate mark", self._client.mark_duplicate, own.linear_id, ticket["id"])
        if ticket["assignee"] is None:
            user_id = self._store.linear_tickets(row.member_id).user_id  # from the last refresh
            if user_id:
                self._step(
                    "ticket assignment", self._client.update_issue, ticket["id"], assigneeId=user_id
                )
            else:
                log.warning("linear ticket assignment skipped (no Linear user known yet)")
        self._move_forward(ticket, item.stage)
        text = linear_text(row)
        self._step("ticket comment", self._client.comment, ticket["id"], text)
        sent = _hash(text)
        self._store.save_linear_link(
            item.id, row.member_id, ticket["id"], sent, item.stage, item.linear, kind="ticket"
        )

    def _ticket_stage(self, row: LinearRow, link: LinearLink) -> None:
        """A ticket written to before: each further stage its item reaches moves it forward and
        adds one comment, once the ticket, read again, still passes the check and is the issue
        first written to. If not, the link stops, and nothing more is written for the item (no
        comment, no move, and no issue of Onthat's own halfway through, a duplicate) unless it is
        approved for another ticket. A stopped link, an update within the stage or a stage
        back: nothing, not even a read."""
        item = row.item
        if link.stage not in STAGES or STAGES.index(item.stage) <= STAGES.index(link.stage):
            return
        ticket = self._client.ticket(item.linear.removeprefix("ticket:"))
        if not self._theirs(ticket, row.member_id) or ticket["id"] != link.linear_id:
            self._store.linear_sent(item.id, link.sent, STOPPED)
            return
        self._move_forward(ticket, item.stage)
        text = linear_text(row)
        self._step("ticket comment", self._client.comment, ticket["id"], text)
        self._store.linear_sent(item.id, _hash(text), item.stage)

    def _own_issue_instead(self, row: LinearRow, own: LinearLink | None) -> None:
        """An item whose ticket failed the check at the first write: Onthat's own issue, opened in
        the member's team (team_for), or the one it has, kept. Either way its link is approved
        for the ticket, so it is updated as Onthat's own issue from then on (the one kept, from the
        next pass), and the ticket is not read again for it."""
        item = row.item
        if own is not None:
            self._store.linear_sent(item.id, own.sent, own.stage, item.linear)
            return
        text = linear_text(row)
        team = team_for(self._store.linear_teams(row.member_id), self._cfg.team)
        team_id, states, label_id = self._ids(team)
        issue, number = self._client.create_issue(
            team_id, states[item.stage], label_id, item.headline, text
        )
        self._store.save_linear_link(
            item.id, row.member_id, issue, _hash(text), item.stage, item.linear, number=number
        )

    def _theirs(self, ticket: dict | None, member_id: int) -> bool:
        """Whether approved work may be written to this ticket, as Linear just answered: Linear
        found it (so the app sees its team), it is open (neither completed nor canceled), it is
        not one of Onthat's own issues (labelled `onthat`), and it is assigned to the sharer (their
        email, in any case), or to nobody in one of the sharer's usable teams. Those are the
        tickets their list holds, checked here live, as the list may be minutes old."""
        member = self._store.member(member_id)
        if ticket is None or member is None:  # not found or not visible; or the member left
            return False
        if ticket["state"]["type"] in ("completed", "canceled"):
            return False
        if any(label["name"] == LABEL for label in ticket["labels"]["nodes"]):
            return False  # Onthat's own issue, a teammate's or theirs: never written as a ticket
        assignee = ticket["assignee"]
        if assignee is None:
            return ticket["team"]["key"] in self._store.linear_teams(member_id).teams
        email = assignee.get("email")  # an app user has none
        return isinstance(email, str) and email.casefold() == member.email.casefold()

    def _move_forward(self, ticket: dict, stage: str) -> None:
        """Moves a ticket to its team's state for the stage (_targets) when that is further
        along than where it is now (_ahead): never back, never past a person's move, never to a
        completed or canceled state."""
        target = _targets(self._team_nodes(ticket["team"]["key"])).get(stage)
        if target is not None and _ahead(target, ticket["state"]):
            self._step("ticket move", self._client.update_issue, ticket["id"], stateId=target["id"])

    def _step(self, name: str, call: Callable, *args: object, **kwargs: object) -> None:
        """A step of a ticket's write that Linear may refuse (the app's scope may not allow it):
        logged and skipped, never retried, so the rest of the write still goes. Any other
        failure, a rate limit included, is raised, and the write tried again on the next pass."""
        try:
            call(*args, **kwargs)
        except Refused as exc:  # its message is safe to log (LinearError)
            log.warning("linear %s skipped (%s)", name, exc)


def writer_for(
    store: Store,
    cfg: HubConfig,
    *,
    transport: Transport | None = None,
    sign_in: SignIn | None = None,
    clock: Callable[[], datetime] = _utcnow,
) -> LinearWriter | None:
    """The writer in `hub+linear` mode; None in `hub` mode, which never calls Linear."""
    if cfg.record != "hub+linear" or cfg.linear is None:
        return None
    app = (cfg.linear.client_id, cfg.linear.client_secret) if cfg.linear.client_id else None
    scope = TICKET_SCOPE if cfg.linear.tickets else SCOPE
    client = LinearClient(
        cfg.linear.api_key, transport, app=app, sign_in=sign_in, clock=clock, scope=scope
    )
    return LinearWriter(store, cfg.linear, client, clock=clock)
