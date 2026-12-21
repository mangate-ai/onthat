"""What a share's approval offers for the person's Linear tickets, and what an answer stamps.

Pure decisions, no I/O: which of the member's open tickets the approval offers (the dialog and
the agent's question card both use this), what its Linear lines say, and the item stamp
(`Item.linear`) an answer produces. The hub only ever writes where the stamp says, so nothing
here may stamp a ticket that is not on the member's list.
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from onthat.hubclient import MyTicket
from onthat.shared import STAGES, TICKET_RE, ticket_key, ticket_url

NONE_NEW = "None of these: Onthat opens its own issue"
NONE_KEEP = "None of these: keep Onthat's own issue"
NOT_THIS = "Not this ticket"
TITLE_HIDDEN = "(title not shown)"
STATUS_HIDDEN = "(status not shown)"
MAX_OFFERED = 3

_NONE_ANSWERS = {NONE_NEW, NONE_KEEP, NOT_THIS, "none"}
# A ticket number inside a branch name: not glued to other letters, digits or a longer number.
_IN_BRANCH_RE = re.compile(rf"(?<![A-Z0-9]){TICKET_RE.pattern}(?![0-9])")


def branch_ticket(branch: str | None, numbers: Collection[str]) -> str:
    """The first number in `branch` (in any case) that is on `numbers`, else "". Only a number
    on the member's list counts, so a branch like sprint-12/eng-345-x finds ENG-345."""
    for found in _IN_BRANCH_RE.findall((branch or "").upper()):
        if found in numbers:
            return found
    return ""


@dataclass(frozen=True)
class TicketOffer:
    options: tuple[MyTicket, ...] = ()
    preselect: str = ""  # the number answered when the person gives no answer
    none_label: str = NONE_NEW
    stopped: str = ""  # a ticket the hub stopped writing to: nothing is offered
    current: str = ""  # the item's stamp now
    default: str = ""  # the stamp for "none of these"
    written: bool = False  # the hub says it writes the item to its linked ticket
    issue: str = ""  # Onthat's own issue an update rewrites (ENG-12), named when none is offered


def ticket_offer(
    *,
    proposed: Sequence[str],
    branch: str,
    mine: Sequence[MyTicket],
    declined: Collection[str],
    state: str,
    current: str,
    default: str,
    auto: bool,
) -> TicketOffer:
    """What this approval offers. `state` is the hub's word on the item's link ("ticket:X",
    "stopped:X", "issue" or ""), `current` the item's stamp; `declined` are tickets already
    turned down for it. An auto-share never uses `proposed`: only a linked or branch ticket.
    The hub's word on a link holds even when the member's list is empty (only a hub with
    tickets on sends links); with neither (tickets off, an older hub), nothing is offered."""
    link = state or current
    if link.startswith("stopped:"):
        return TicketOffer(stopped=link.removeprefix("stopped:"), current=current, default=default)
    if not mine and not state.startswith("ticket:"):
        return TicketOffer(current=current, default=default)
    if link.startswith("ticket:"):
        number = link.removeprefix("ticket:")
        # A linked ticket that has left the list is still the link: offered, title withheld.
        ticket = next((t for t in mine if t.number == number), MyTicket(number, "", "", {}))
        return TicketOffer(
            options=(ticket,),
            preselect=number,
            none_label=NOT_THIS,
            current=current,
            default=default,
            written=state == link,  # else the item's own stamp: the hub has yet to write it
        )
    refused = set(declined)
    if state == "issue" and current.startswith("ticket:"):
        refused.add(current.removeprefix("ticket:"))  # the hub refused it: never offered again
    by_number = {t.number: t for t in mine if t.number not in refused}
    chosen = [branch_ticket(branch, by_number)]
    if not chosen[0]:
        chosen = []
        for number in () if auto else proposed:
            number = number.upper()
            if number in by_number and number not in chosen and len(chosen) < MAX_OFFERED:
                chosen.append(number)
    return TicketOffer(
        options=tuple(by_number[n] for n in chosen),
        preselect=chosen[0] if len(chosen) == 1 else "",
        none_label=NONE_KEEP if state == "issue" else NONE_NEW,
        current=current,
        default=default,
    )


def _ticket_line(ticket: MyTicket, stage: str) -> str:
    move = ticket.moves.get(stage, "")
    return f'{ticket.number} "{ticket.title or TITLE_HIDDEN}"' + (f" → {move}" if move else "")


def issue_lines(number: str, workspace: str) -> list[str]:
    """The approval's Linear lines for an update that rewrites the item's own issue `number`,
    its link built as a ticket's is (ticket_url)."""
    lines = [f"Linear: updates {number}, Onthat's own issue for this work."]
    if url := ticket_url(workspace, number):
        lines.append(f"  {url}")
    return lines


def approval_lines(
    offer: TicketOffer, *, stage: str, workspace: str, team_line: str, last: str = ""
) -> list[str]:
    """The approval's Linear lines. A ticket's link is built here from the workspace, never taken
    from ticket text; it is left out when the workspace is unknown. `last` is the stage the item
    was last approved at ("" for a new item): the hub writes a ticket once a stage, so an update
    of an item it writes to its ticket adds no comment and no move until a further stage. With
    no ticket offered, an update names the item's own issue when the hub said its number."""
    if offer.stopped:
        return [
            f"Linear: {offer.stopped} is closed or no longer yours: "
            "nothing more goes to Linear for this work."
        ]
    if not offer.options:
        if offer.issue:
            return issue_lines(offer.issue, workspace)
        return [team_line] if team_line else []
    if len(offer.options) == 1:
        ticket = offer.options[0]
        within = stage in STAGES and last in STAGES and STAGES.index(stage) <= STAGES.index(last)
        if offer.written and within:
            lines = [
                f'Linear: stays on {ticket.number} "{ticket.title or TITLE_HIDDEN}"; '
                "no new comment until the next stage."
            ]
        else:
            lines = [
                f"Linear: updates {_ticket_line(ticket, stage)}, adds this as a comment "
                "(it stays on the ticket if you unshare)."
            ]
        if url := ticket_url(workspace, ticket.number):
            lines.append(f"  {url}")
        return lines
    lines = ['Linear: which ticket is this work? Pick one, or "None of these".']
    for ticket in offer.options:
        url = ticket_url(workspace, ticket.number)
        lines.append(f"  {_ticket_line(ticket, stage)}" + (f"  {url}" if url else ""))
    return lines


def stamp_for(offer: TicketOffer, chosen: str) -> tuple[str, tuple[str, ...]]:
    """The item stamp for an answer, and the tickets newly declined. A number that was offered
    is the ticket (the others are declined); a none answer is `default` and declines every
    offered ticket; no answer keeps a linked or stopped ticket, else takes the preselect, else
    `default`. A stopped ticket is never declined: any answer but a number keeps `current`."""
    offered = [t.number for t in offer.options]
    if chosen in offered:
        return ticket_key(chosen), tuple(n for n in offered if n != chosen)
    if offer.stopped:
        return offer.current, ()
    if chosen in _NONE_ANSWERS:
        return offer.default, tuple(offered)
    if offer.none_label == NOT_THIS and offered:  # linked: no answer keeps the link
        return offer.current, ()
    if offer.preselect:
        return ticket_key(offer.preselect), tuple(n for n in offered if n != offer.preselect)
    return offer.default, ()
