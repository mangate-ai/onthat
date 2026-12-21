"""The Join page, and Setup for a laptop member: the steps first, then the optional ones and
the fix for a blocked share, and the facts on what is shared folded at the bottom. Besides
those facts, only the join command is folded, as it carries a single-use code; every other
command is in view."""

from __future__ import annotations

from onthat.hub.html import Safe, cmd, concat, icon, tag
from onthat.hub.store import Member

# ---- Join ----------------------------------------------------------------------------------

READERS = (
    "every member of this hub, its admins, and people with access to its cloud project, and, "
    "when the hub's assistant is on, Anthropic through the hub's Claude API key"
)


PERMISSIONS = (
    "An agent that runs with permission prompts turned off has no last check on what it reads, "
    "teammates' context packs included."
)

# For a person to run themselves, once, when Claude Code's own check blocks an Onthat share
# before Onthat asks: allow Onthat's tools that write to the hub. Onthat still asks before each.
# docs/settings.md has it too, with the Codex version.
ALLOW_IN_CLAUDE = (
    "cp ~/.claude/settings.json ~/.claude/settings.json.bak 2>/dev/null; python3 -c 'import "
    'json,pathlib; p=pathlib.Path.home()/".claude/settings.json"; d=json.loads(p.read_text()) '
    'if p.exists() else {}; a=d.setdefault("permissions",{}).setdefault("allow",[]); '
    '[a.append(r) for r in ("mcp__onthat__onthat_share",'
    '"mcp__onthat__onthat_unshare") if r not in a]; p.write_text(json.dumps(d,indent=2))\''
)


def _facts(linear_team: str | None, tickets: bool = False) -> Safe:
    """What is shared, what never is, who can read it and how to take it back, one fact a line,
    folded below the steps: one click opens them, and the steps come first. A link to /join#shared
    opens the fold, as browsers open a closed <details> around the target. The same words whether or
    not the assistant is on: it can be switched on after someone joined. `linear_team` is set in
    hub+linear mode, where every item also becomes an Onthat issue in its sharer's Linear team: the
    viewer's, or "" when it is not known (someone not yet a member). With `tickets`, work approved
    for the person's own open ticket goes there."""
    shared = [
        (
            "👍",
            "Only what you approve, one item at a time, each shown to you first. Joining "
            "shares nothing.",
        ),
        (
            "📝",
            "An item is a headline, up to three sentences, the project, the repo name, the day "
            "you last worked on it and whether it has a commit or pull request yet.",
        ),
        (
            "📦",
            "Optionally a context pack: one paragraph, up to 1,000 characters, on what was "
            "decided, what failed, the gotchas and the parts of the code involved. It shows on "
            "the Lessons page and stays 180 days after its item leaves the board.",
        ),
    ]
    never = [
        (
            "🙈",
            "Personal sessions. Asked your work agent about a doctor's visit, a house or a "
            "holiday? It marks the session personal: Onthat never shares it automatically, and "
            "the dialog defaults to Don't send.",
        ),
        (
            "🚷",
            "Sensitive topics. Onthat refuses an item that mentions health, sickness, salary, "
            "leave, layoffs, resignation, harassment, pregnancy, a visa or a lawsuit.",
        ),
        ("💬", "Never prompts, transcripts, file contents, paths, branches or links."),
        (
            "🔑",
            "Onthat refuses an item that looks like a common API key, token or private key, or "
            "an email address. Read each item in the dialog before you approve it.",
        ),
        (
            "💻",
            "Drafting a context pack reads your session on your laptop only. Nothing leaves "
            "without the dialog.",
        ),
    ]
    readers = [
        ("👥", f"Shared items can be read by {READERS}."),
        ("⚠️", PERMISSIONS),
    ]
    if linear_team is not None:
        where = f"Linear team {linear_team}" if linear_team else "your Linear team"
        shared.append(
            (
                "🗂️",
                f"This hub also keeps each item as an issue in {where}, assigned to you. Onthat "
                "moves it as the work moves and closes it when the work goes quiet.",
            )
        )
        readers.insert(
            1, ("🗂️", "Their Linear issues can be read by everyone in that Linear workspace.")
        )
    if linear_team is not None and tickets:
        shared.append(
            (
                "🎫",
                "Work you approve for one of your own open Linear tickets goes there instead: a "
                "comment for each stage it reaches. Onthat only ever moves that ticket forward.",
            )
        )
    back = [
        (
            "🗑️",
            tag(
                "{} removes an item at once, and from teammates' laptops at their next sync. "
                "Nightly backups keep a copy up to 7 days.",
                Safe("<code>onthat hub unshare</code>"),
            ),
        ),
        ("🧹", tag("{} unshares everything on a laptop.", Safe("<code>onthat hub leave</code>"))),
        ("🚪", "Leave on the Me page removes you and everything you shared."),
    ]
    if linear_team is not None:
        back.append(("🗂️", "Unsharing cancels an item's Linear issue; Linear keeps its text."))
    if linear_team is not None and tickets:
        back.append(("🎫", "Unsharing leaves a ticket as it is, with its comments."))
    sections = [
        ("✅", "What is shared", shared, ""),
        ("🚫", "What is not shared", never, " no"),
        ("👀", "Who can read it", readers, ""),
        ("↩️", "How to take it back", back, ""),
    ]
    return tag(
        '<details class="fold"><summary>{}{}</summary><div class="facts" id="shared">{}</div>'
        "</details>",
        icon("chev"),
        "What is shared and who can read it",
        concat(
            tag(
                '<section class="fact{}"><h2><span class="em" aria-hidden="true">{}</span>{}'
                "</h2><ul>{}</ul></section>",
                extra,
                mark,
                title,
                concat(
                    tag(
                        '<li><span class="em" aria-hidden="true">{}</span><span>{}</span></li>',
                        em,
                        text,
                    )
                    for em, text in lines
                ),
            )
            for mark, title, lines, extra in sections
        ),
    )


def _choice(
    main: bool, audience: str, title: str, mark: str, text: str, action: str, button: str
) -> Safe:
    return tag(
        '<div class="{}"><span class="for">{}</span><h2>{}{}</h2><p>{}</p>'
        '<form method="post" action="{}"><button class="{}" type="submit">{}</button></form></div>',
        "choice main" if main else "choice",
        audience,
        icon(mark),
        title,
        text,
        action,
        "btn pri" if main else "btn",
        button,
    )


def _join_panel(command: tuple[str, str] | None, install_source: str) -> Safe:
    """One card for every laptop member: the two steps that set up a laptop, then the update
    for a laptop set up already. Install shows this visit's single-use command (`command` is
    the API's URL and the code), folded in a <details> until asked for: it opens in place, with
    no script, and stays open, and the page's script also copies it, the first command in the
    card. Running it again on a laptop that joined starts it over and takes back what it
    shared, so the update says "instead". `uv tool install --force` fetches the newest commit
    and moves a laptop installed from another source onto `install_source`; install-agent then
    refreshes the skill and hooks and reloads Claude Code's Onthat servers, and from then on
    Onthat updates itself."""
    if command is None:
        first = tag("<strong>{}</strong>", "Open this page again for your join command.")
    else:
        api_url, code = command
        first = tag(
            '<strong>{}</strong><span>{}</span><details class="reveal"><summary '
            'class="btn pri lg" id="join-go">{}</summary>{}<div class="timer"><span>{}{}</span>'
            "</div></details>",
            "Click Install, then paste it in your Terminal.",
            "Needs uv.",
            "Install",
            cmd(
                tag(
                    "uv tool install --force {} &amp;&amp; onthat install-agent --yes &amp;&amp; "
                    'onthat hub join {} <span class="tk">{}</span>',
                    install_source,
                    api_url,
                    code,
                )
            ),
            icon("clock"),
            "Works once, for 15 minutes",
        )
    second = tag(
        "<strong>{}</strong><span>{}</span>",
        "Start a new Claude Code or Codex session.",
        "In Codex, approve its hook in /hooks.",
    )
    return tag(
        '<section class="done" id="join"><h2>Set up this laptop</h2><ol class="steps"><li><div>'
        '{}</div></li><li><div>{}</div></li></ol><div class="update" id="update"><p>{}</p>{}'
        "<p>{}</p></div></section>",
        first,
        second,
        "Already set up on this laptop? Update instead:",
        cmd(
            tag("uv tool install --force {} &amp;&amp; onthat install-agent --yes", install_source)
        ),
        "Then start a new Codex chat; Claude Code picks it up by itself.",
    )


def _optional(connect: tuple[str, str] | None, team_repos: tuple[str, ...]) -> Safe:
    """The optional steps, in view, for members who joined earlier too: installing the team's
    own tool that the hub names in [also_ask] (from its name and install page; the agent asks
    it with the person's own access, never Onthat's), then the opt-in auto-share setting for the
    hub's `team_repos` patterns (a placeholder where it names none)."""
    repos = " ".join(f"'{p}'" for p in team_repos) or "'<org_repos_name>/*'"
    parts = []
    if connect:
        parts.append(
            tag(
                '<h3>Ask {} too</h3><p>{}</p><a class="btn pri lg" href="{}">Install {}</a>',
                connect[0],
                f"So your agent also asks {connect[0]} who else is on the same work.",
                connect[1],
                connect[0],
            )
        )
    parts.append(
        tag(
            "<h3>Auto-share</h3><p>{}</p>{}<p>{}</p>",
            "To share without asking in your team's repos (other repos still ask):",
            cmd(tag("onthat settings share auto --repos {}", repos)),
            tag("Back to asking: {}", Safe("<code>onthat settings share ask</code>")),
        )
    )
    return tag('<section class="panel" id="next"><h2>Optional</h2>{}</section>', concat(parts))


def _allow_panel() -> Safe:
    """For a person whose Claude Code blocks an Onthat share before Onthat asks (auto mode): the
    command that allows Onthat's tools that write to the hub, once per laptop, and how to run it,
    in view. docs/settings.md has the Codex version."""
    return tag(
        '<section class="panel" id="allow"><h2>{}</h2>{}<p>{}</p></section>',
        "If Claude Code blocks an Onthat share",
        cmd(tag("{}", ALLOW_IN_CLAUDE)),
        "Copy and paste it in your Terminal, then restart Claude Code.",
    )


def join_page(
    member: Member | None,
    command: tuple[str, str] | None,
    install_source: str,
    linear_team: str | None = None,
    connect: tuple[str, str] | None = None,
    team_repos: tuple[str, ...] = (),
    tickets: bool = False,
) -> Safe:
    """Join for someone who has not joined: laptop or read only, then the facts, folded. Setup
    for a laptop member, one page, the same for everyone: the two steps that join a laptop
    (with its single-use `command`) and the update for one set up already; then the optional
    steps (the [also_ask] tool that `connect` names with its install page, auto-share for
    `team_repos`), the fix for a blocked share and the facts (with `tickets`, what happens to
    the person's own Linear tickets), folded. A read-only member sees only the facts."""
    if member is None:
        return concat(
            [
                tag(
                    '<h1 class="ptitle">Join your team on Onthat</h1><p class="lede">{}</p>',
                    "See what everyone's coding agents are working on, so you know whom to talk "
                    "to about what.",
                ),
                tag(
                    '<div class="choices">{}{}</div>',
                    _choice(
                        True,
                        "For developers",
                        "Join with this laptop",
                        "laptop",
                        "One command on the laptop you code on.",
                        "/join/laptop",
                        "Join with this laptop",
                    ),
                    _choice(
                        False,
                        "For PMs and managers",
                        "Read only",
                        "eye",
                        "See every page, share nothing, no laptop needed.",
                        "/join/readonly",
                        "Join read only",
                    ),
                ),
                _facts(linear_team, tickets),
            ]
        )
    if member.read_only:
        return concat(
            [
                tag(
                    '<h1 class="ptitle">Your membership</h1>'
                    '<p class="lede">You are a member as <strong>{}</strong>.</p>',
                    member.name,
                ),
                tag(
                    '<p class="soft">{}<span>{}</span></p>',
                    icon("eye"),
                    "You joined read only, so no laptop shares from your account. To share from "
                    "a laptop, leave on the Me page and join again with it.",
                ),
                _facts(linear_team, tickets),
            ]
        )
    return tag(
        '<div class="setup">{}</div>',
        concat(
            [
                tag(
                    '<h1 class="ptitle">Setup</h1>'
                    '<p class="lede">You are a member as <strong>{}</strong>.</p>',
                    member.name,
                ),
                _join_panel(command, install_source),
                _optional(connect, team_repos),
                _allow_panel(),
                _facts(linear_team, tickets),
            ]
        ),
    )
