# Keeping shared work in Linear

A hub can also keep its items in Linear: set `record = "hub+linear"` and a `[linear]` table in
its `hub.toml` (see [deploy/hub.toml.example](../deploy/hub.toml.example)). The hub signs in as
Onthat's own Linear app, so its issues show as made by Onthat; with a personal API key instead,
every issue would show as made by that key's owner. The app's secret lives only on the hub;
laptops never hold it. With
`record = "hub"`, the default, the hub never calls Linear. Nobody needs to open Linear: ask your
agent (with Linear's MCP) or Onthat.

- **What reaches Linear:** every shared item, at every stage, as one issue Onthat opens in the
  sharer's Linear team, labelled `onthat` and left unassigned, so no one is pinged. The title
  is the headline; the description is the item as you approved it (headline, details, what
  you learned), who shared it, the project and the stage. The approval says so: a new item's,
  "Linear: opens a new issue in ENG for this work."; an update's, that it updates Onthat's own
  issue there. With tickets on (below), an update's approval names that issue, with its link:
  "Linear: updates ENG-12, Onthat's own issue for this work.". If the laptop does not know its
  number yet (a share minutes ago), it asks the hub for it once. `onthat_check` also gives the
  issue each of this session's items is on.
- **Your own tickets (opt-in, `tickets = true` in `[linear]`, needs the Onthat app):** the hub
  keeps each member's open tickets (assigned to them, plus unassigned ones in their Linear
  teams; Onthat's own issues left out), refreshes them every 10 minutes and sends them only to
  that member's laptops. The approval offers the ticket the branch names, else up to three the
  agent suggests (pick one, or "None of these"); a ticket you turn down for an item is not
  offered again for it, and auto-share uses only the branch's ticket or an existing link.
  With your yes, the item then updates that ticket instead of opening a second issue: one
  comment per stage, an unassigned ticket assigned to you, and the status moved forward only
  (Todo at plan, In Progress after a commit, In Review with a pull request), never back and
  never to Done or Canceled. Before every write the hub checks the ticket: it must still be
  there, open, not an Onthat issue, and yours or unassigned in your team. If it fails that check
  at the first write, Onthat opens its own issue as before; if it fails it later, updates to
  that ticket stop. A step Linear refuses (a status move, an assignment) is skipped and
  logged, and the comment still goes. An item that already had its
  own issue, once linked to a ticket, cancels that issue and marks it a duplicate. Comments
  stay if the item is unshared.
- **Which team:** the hub looks up each member's Linear teams by email once a day. Someone in
  one team gets that team; someone in several picks one on the hub's Me page; anyone else, or
  in a team the key can't see, gets `team` from `hub.toml`. An issue approved again for another
  of the person's teams moves there. Changing `team` later leaves each issue where it is, still
  updated there, until it is approved again for another team. A workspace-wide `onthat` label, if you make one, is used
  in every team; otherwise Onthat makes one in each team it writes to (with an API key; the
  Onthat app needs the workspace label).
- **Its state follows the work:** Todo at plan, In Progress after a commit, In Review with a
  pull request. Each approved update rewrites the issue and moves it.
- **Onthat closes its own issues:** when an item leaves the board (its session inactive for 14
  days), its issue goes to Done if it reached a pull request, else to Canceled; unsharing it
  moves it to Canceled. Onthat never closes or rewrites a ticket it did not open, and creates no
  label but `onthat`. The only Linear text that
  reaches an agent is the titles and workflow state names of your own open tickets and your
  teams' unassigned ones, each withheld unless it passes the checks a shared headline does,
  for matching, as untrusted data.
- **The Onthat app:** a Linear workspace admin makes it once under Settings → API → OAuth
  applications → New, named Onthat, with "Client credentials" on and Public and Webhooks off,
  and copies its client id and secret into `[linear]`. The app sees only public teams: on its
  page, give it each private team people share from, or Onthat can't keep issues there. The
  hub asks for `read,issues:create` (with ticket updates on, `read,issues:create,comments:create`),
  keeps one token and signs in again when Linear
  refuses it. That scope can't make labels, so the admin also makes a workspace-wide `onthat`
  label.
