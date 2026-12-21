"""The Me and Admin pages."""

from __future__ import annotations

from typing import NamedTuple

from onthat.hub.html import Safe, concat, icon, tag
from onthat.hub.pages.parts import NOTHING, person
from onthat.hub.store import Device, Member
from onthat.shared import MAX_NAME

# ---- Me and Admin --------------------------------------------------------------------------


class TeamChoice(NamedTuple):
    """A member's Linear team in hub+linear mode: where their issues go and what they may pick
    (the hub's team first), and whether the hub has looked their teams up yet."""

    team: str
    choices: tuple[str, ...]
    looked_up: bool


def _team_panel(choice: TeamChoice) -> Safe:
    """Where the member's Linear issues go, with a choice when they are in several teams."""
    if not choice.looked_up:
        text = (
            f"Your items' Linear issues go to team {choice.team} for now. The hub looks up your "
            "Linear teams within the hour; if you are in more than one, you can pick here then."
        )
    elif len(choice.choices) == 1:
        text = f"Your items' Linear issues go to team {choice.team}."
    else:
        options = concat(
            tag(
                '<label class="check"><input type="radio" name="team" value="{}"{}>{}</label>',
                team,
                Safe(" checked") if team == choice.team else NOTHING,
                f"{team} (this hub's default)" if n == 0 else team,
            )
            for n, team in enumerate(choice.choices)
        )
        return tag(
            '<section class="panel"><h2>Linear team</h2><p>{}</p>'
            '<form method="post" action="/me/linear-team">{}'
            '<button class="btn" type="submit">Save</button></form><p class="soft">{}</p>'
            "</section>",
            "Where your items' Linear issues go.",
            options,
            "New items go there. An item you already shared moves there the next time you "
            "approve it.",
        )
    return tag('<section class="panel"><h2>Linear team</h2><p>{}</p></section>', text)


def me_page(
    member: Member, devices: list[Device], error: str | None, team: TeamChoice | None = None
) -> Safe:
    parts = [
        tag(
            '<h1 class="ptitle">Me</h1><p class="lede">{}</p>',
            "Your name as the team sees it, the laptops that share for you, and leaving.",
        )
    ]
    if error:
        parts.append(tag('<p class="err" role="alert">{}</p>', error))
    parts.append(
        tag(
            '<section class="panel"><form method="post" action="/me/name">'
            '<label class="f" for="name">Your name</label><div class="row"><input id="name" '
            'type="text" name="name" value="{}" maxlength="{}" required>'
            '<button class="btn" type="submit">Rename</button></div></form></section>',
            member.name,
            MAX_NAME,
        )
    )
    if team is not None:
        parts.append(_team_panel(team))
    if member.read_only:
        note = Safe("<p>Read only: no laptops.</p>")
    elif not devices:
        note = Safe('<p>No laptops yet. Add one from <a href="/join">Join</a>.</p>')
    else:
        note = Safe("<p>Removing a laptop also unshares everything shared from it, at once.</p>")
    rows = concat(
        tag(
            '<div class="dev"><span class="nm">{}{}</span><span class="meta">joined {} · last '
            'seen {}</span><form method="post" action="/me/devices/remove"><input type="hidden" '
            'name="device" value="{}"><button class="btn sm danger" type="submit">Remove'
            '<span class="vh"> {}</span></button></form></div>',
            icon("laptop"),
            d.label,
            d.created_on,
            d.last_auth_on,
            d.token_hash,
            d.label,
        )
        for d in devices
    )
    parts.append(tag('<section class="panel"><h2>Laptops</h2>{}{}</section>', note, rows))
    parts.append(
        Safe(
            '<section class="panel danger"><h2>Leave the team</h2><p>Removes you, your laptops '
            "and everything you shared, now. It cannot be undone.</p>"
            '<form class="row" method="post" action="/me/leave"><label class="check">'
            '<input type="checkbox" name="confirm" value="yes" required>Yes, remove me and '
            'everything I shared</label><button class="btn sm danger" type="submit">Leave'
            "</button></form></section>"
        )
    )
    return concat(parts)


def admin_page(members: list[Member], viewer: Member, error: str | None) -> Safe:
    """Members by name, email and join date, each with a Remove that needs its box ticked."""
    rows = concat(
        tag(
            "<tr><td>{}</td>"
            '<td class="em">{}</td><td class="jd">{}</td><td>'
            '<form method="post" action="/admin/remove">'
            '<input type="hidden" name="member_id" value="{}"><label class="check">'
            '<input type="checkbox" name="confirm" value="yes" required> Delete their data'
            '<span class="vh"> ({})</span></label><button class="btn sm danger" type="submit">'
            'Remove<span class="vh"> {}</span></button></form></td></tr>',
            person(m.id, m.name, _member_tags(m, viewer)),
            m.email,
            m.joined_on,
            m.id,
            m.name,
            m.name,
        )
        for m in members
    )
    parts = [
        tag(
            '<h1 class="ptitle">Admin</h1><p class="lede">{}</p>',
            "Removing a member deletes their laptops, items, join codes and history at once. "
            "It cannot be undone.",
        )
    ]
    if error:
        parts.append(tag('<p class="err" role="alert">{}</p>', error))
    parts.append(
        tag(
            '<section class="panel"><table class="mem"><thead><tr><th scope="col">Name</th>'
            '<th scope="col">Email</th><th scope="col">Joined</th><th scope="col">'
            '<span class="vh">Remove</span></th></tr></thead><tbody>{}</tbody></table></section>',
            rows,
        )
    )
    return concat(parts)


def _member_tags(m: Member, viewer: Member) -> Safe:
    words = (["read only"] if m.read_only else []) + (["you"] if m.id == viewer.id else [])
    return concat(tag(' <span class="ro">{}</span>', w) for w in words)
