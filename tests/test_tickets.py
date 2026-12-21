from dataclasses import replace

from onthat.hubclient import MyTicket
from onthat.tickets import (
    NONE_NEW,
    NOT_THIS,
    approval_lines,
    branch_ticket,
    stamp_for,
    ticket_offer,
)

NO_MOVES = {"plan": "", "commit": "", "pr": ""}
MINE = [
    MyTicket(
        "ENG-1", "Grid is slow", "Todo", {"plan": "", "commit": "In Progress", "pr": "In Review"}
    ),
    MyTicket("ENG-2", "Cache misses", "Todo", NO_MOVES),
    MyTicket("ENG-3", "Retry on timeout", "Todo", NO_MOVES),
    MyTicket("ENG-4", "Docs", "Todo", NO_MOVES),
    MyTicket("ENG-8", "Fix login", "Todo", NO_MOVES),
    MyTicket("ENG-9", "Fix logout", "Todo", NO_MOVES),
    MyTicket("ENG-123", "", "Todo", {"plan": "", "commit": "", "pr": "In Review"}),
    MyTicket("ENG-345", "Sprint work", "Todo", NO_MOVES),
]


def offer_for(**kw):
    args = dict(
        proposed=[], branch="", mine=MINE, declined=(), state="", current="",
        default="issue:ENG", auto=False,
    )  # fmt: skip
    return ticket_offer(**{**args, **kw})


def numbers(offer):
    return [t.number for t in offer.options]


def test_a_ticket_the_branch_names_is_offered_alone_and_preselected():
    offer = offer_for(proposed=["ENG-9", "ENG-8"], branch="ENG-123")
    assert numbers(offer) == ["ENG-123"] and offer.preselect == "ENG-123"


def test_branch_numbers_are_found_in_any_case_and_only_if_on_the_list():
    assert branch_ticket("max/eng-123-grid", {"ENG-123"}) == "ENG-123"
    assert branch_ticket("feature/ENG-123_cache", {"ENG-123"}) == "ENG-123"
    assert branch_ticket("sprint-12/eng-345-x", {"ENG-345"}) == "ENG-345"
    assert branch_ticket("release-2026", {"ENG-345"}) == "" and branch_ticket(None, {"ENG-1"}) == ""
    assert branch_ticket("eng-1234-x", {"ENG-123"}) == ""


def test_one_suggestion_is_preselected_and_two_or_three_are_not():
    one = offer_for(proposed=["eng-1"])
    assert numbers(one) == ["ENG-1"] and one.preselect == "ENG-1"
    many = offer_for(proposed=["ENG-1", "ENG-2", "ENG-1", "ENG-404", "ENG-3", "ENG-4"])
    assert numbers(many) == ["ENG-1", "ENG-2", "ENG-3"] and many.preselect == ""


def test_a_ticket_turned_down_or_refused_for_an_item_is_never_offered_again():
    assert numbers(offer_for(proposed=["ENG-1", "ENG-2"], declined={"ENG-1"})) == ["ENG-2"]
    refused = offer_for(proposed=["ENG-2", "ENG-3"], state="issue", current="ticket:ENG-2")
    assert numbers(refused) == ["ENG-3"] and refused.none_label.startswith("None of these: keep")


def test_auto_share_uses_only_a_linked_or_branch_ticket():
    offer = offer_for(proposed=["ENG-1"], auto=True)
    assert offer.options == () and stamp_for(offer, offer.preselect)[0] == "issue:ENG"
    assert numbers(offer_for(proposed=["ENG-1"], branch="eng-2-x", auto=True)) == ["ENG-2"]


def test_a_linked_item_offers_its_ticket_with_not_this_ticket_and_a_stopped_one_offers_nothing():
    linked = offer_for(proposed=["ENG-2"], state="ticket:ENG-1", current="ticket:ENG-1")
    assert (numbers(linked), linked.preselect, linked.none_label) == (
        ["ENG-1"],
        "ENG-1",
        "Not this ticket",
    )
    stopped = offer_for(proposed=["ENG-2"], state="stopped:ENG-1", current="ticket:ENG-1")
    assert stopped.options == () and approval_lines(
        stopped, stage="pr", workspace="acme", team_line=""
    ) == ["Linear: ENG-1 is closed or no longer yours: nothing more goes to Linear for this work."]
    assert stamp_for(stopped, "") == ("ticket:ENG-1", ())
    assert stamp_for(stopped, "none") == stamp_for(stopped, "") == ("ticket:ENG-1", ())


def test_a_linked_ticket_off_the_list_is_still_offered_without_a_title():
    offer = offer_for(state="ticket:ENG-77", current="ticket:ENG-77")
    assert offer.options == (MyTicket("ENG-77", "", "", {}),)
    assert approval_lines(offer, stage="pr", workspace="acme", team_line="") == [
        'Linear: updates ENG-77 "(title not shown)", adds this as a comment '
        "(it stays on the ticket if you unshare).",
        "  https://linear.app/acme/issue/ENG-77",
    ]


def test_the_line_names_a_move_only_when_the_hub_would_make_it():
    offer = offer_for(branch="ENG-1")
    lines = approval_lines(offer, stage="commit", workspace="acme", team_line="")
    assert lines[0] == (
        'Linear: updates ENG-1 "Grid is slow" → In Progress, adds this as a comment '
        "(it stays on the ticket if you unshare)."
    )
    assert approval_lines(offer, stage="plan", workspace="acme", team_line="")[0].count("→") == 0
    withheld = offer_for(branch="ENG-123")
    lines = approval_lines(withheld, stage="commit", workspace="acme", team_line="")
    assert lines[1] == "  https://linear.app/acme/issue/ENG-123" and "(title not shown)" in lines[0]
    assert "→" not in lines[0]


def test_several_tickets_are_listed_for_the_person_to_pick():
    offer = offer_for(proposed=["ENG-1", "ENG-2"])
    assert approval_lines(offer, stage="pr", workspace="acme", team_line="") == [
        'Linear: which ticket is this work? Pick one, or "None of these".',
        '  ENG-1 "Grid is slow" → In Review  https://linear.app/acme/issue/ENG-1',
        '  ENG-2 "Cache misses"  https://linear.app/acme/issue/ENG-2',
    ]


def test_choosing_none_declines_every_offered_ticket_and_no_answer_keeps_the_link():
    two = offer_for(proposed=["ENG-1", "ENG-2"])
    assert stamp_for(two, NONE_NEW) == stamp_for(two, "none") == ("issue:ENG", ("ENG-1", "ENG-2"))
    assert stamp_for(two, "ENG-2") == ("ticket:ENG-2", ("ENG-1",))
    assert stamp_for(two, "") == ("issue:ENG", ())
    assert stamp_for(two, "ENG-999") == ("issue:ENG", ())  # never stamps a number not offered
    linked = offer_for(state="ticket:ENG-1", current="ticket:ENG-1")
    assert stamp_for(linked, "") == ("ticket:ENG-1", ())
    assert stamp_for(linked, NOT_THIS) == ("issue:ENG", ("ENG-1",))
    one = offer_for(proposed=["ENG-1"])
    assert stamp_for(one, "") == ("ticket:ENG-1", ())


def test_with_no_tickets_from_the_hub_the_approval_is_as_today():
    offer = offer_for(proposed=["ENG-1"], mine=[])
    assert approval_lines(
        offer, stage="plan", workspace="", team_line="Also goes to Linear (ENG)"
    ) == ["Also goes to Linear (ENG)"]
    assert approval_lines(offer, stage="plan", workspace="", team_line="") == []
    assert stamp_for(offer, "") == ("issue:ENG", ())


def test_the_hubs_word_on_a_link_holds_even_with_no_tickets_on_the_list():
    stopped = offer_for(mine=[], state="stopped:ENG-123", current="ticket:ENG-123")
    assert approval_lines(
        stopped, stage="pr", workspace="acme", team_line="Also goes to Linear (ENG)"
    ) == [
        "Linear: ENG-123 is closed or no longer yours: nothing more goes to Linear for this work."
    ]
    assert stamp_for(stopped, "") == stamp_for(stopped, "none") == ("ticket:ENG-123", ())
    linked = offer_for(mine=[], state="ticket:ENG-123", current="ticket:ENG-123")
    assert (linked.options, linked.preselect, linked.none_label) == (
        (MyTicket("ENG-123", "", "", {}),),
        "ENG-123",
        NOT_THIS,
    )
    assert approval_lines(linked, stage="pr", workspace="acme", team_line="")[0] == (
        'Linear: updates ENG-123 "(title not shown)", adds this as a comment '
        "(it stays on the ticket if you unshare)."
    )
    assert stamp_for(linked, "") == ("ticket:ENG-123", ())
    # with no word from the hub (tickets off, an older hub), the item goes where today's would
    as_today = offer_for(mine=[], state="", current="ticket:ENG-123")
    assert as_today.options == () and stamp_for(as_today, "") == ("issue:ENG", ())


def test_an_update_within_the_stage_the_hub_wrote_says_no_new_comment_comes_yet():
    """The hub writes a ticket once a stage: an update of an item it wrote at this stage adds
    no comment and makes no move until the next stage."""
    written = offer_for(state="ticket:ENG-1", current="ticket:ENG-1")
    lines = approval_lines(written, stage="commit", workspace="acme", team_line="", last="commit")
    assert lines == [
        'Linear: stays on ENG-1 "Grid is slow"; no new comment until the next stage.',
        "  https://linear.app/acme/issue/ENG-1",
    ]
    further = approval_lines(written, stage="commit", workspace="acme", team_line="", last="plan")
    assert further[0] == (
        'Linear: updates ENG-1 "Grid is slow" → In Progress, adds this as a comment '
        "(it stays on the ticket if you unshare)."
    )
    # not yet written for it (picked since the hub last said): its first write comments
    pending = offer_for(state="", current="ticket:ENG-1")
    lines = approval_lines(pending, stage="commit", workspace="acme", team_line="", last="commit")
    assert lines[0] == further[0]


def test_an_update_of_an_item_on_its_own_issue_names_that_issue_when_nothing_is_offered():
    """Onthat rewrites the item's own issue where it is: the approval names it, with its link
    when the workspace is known, rather than the team a new item would go to."""
    team = "Also goes to Linear (ENG)"
    own = replace(offer_for(mine=[], state="issue", current="issue:ENG"), issue="ENG-12")
    assert approval_lines(own, stage="plan", workspace="acme", team_line=team) == [
        "Linear: updates ENG-12, Onthat's own issue for this work.",
        "  https://linear.app/acme/issue/ENG-12",
    ]
    assert approval_lines(own, stage="plan", workspace="", team_line=team) == [
        "Linear: updates ENG-12, Onthat's own issue for this work."
    ]
    # a ticket offered for it: the question about the ticket, as before
    asked = replace(
        offer_for(proposed=["ENG-1"], state="issue", current="issue:ENG"), issue="ENG-12"
    )
    lines = approval_lines(asked, stage="plan", workspace="acme", team_line=team)
    assert lines[0].startswith('Linear: updates ENG-1 "Grid is slow"') and "ENG-12" not in lines[0]
    assert stamp_for(own, "") == stamp_for(offer_for(mine=[]), "") == ("issue:ENG", ())
