import base64
import dataclasses
import hashlib
import html
import logging
import re
from datetime import UTC, date, datetime
from types import SimpleNamespace
from urllib.parse import quote_plus

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from onthat.hub.api import build_api_app
from onthat.hub.config import AlsoAsk, HubConfig, LinearConfig
from onthat.hub.html import COPY_SCRIPT, SCRIPT_HASH, Safe, page, tag
from onthat.hub.iap import DEV_HEADER, IAP_HEADER
from onthat.hub.store import Store
from onthat.hub.web import _arrange, build_web_app, same_origin
from onthat.shared import Item

NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
TODAY = date(2026, 10, 5)
MOBILE = "Android app"
PACK = "Kept the grid in one place, since two copies drifted."
CSP = (  # scripts: only the copy script, by its hash
    f"default-src 'none'; script-src '{SCRIPT_HASH}'; style-src 'unsafe-inline'; "
    "form-action 'self'; frame-ancestors 'none'"
)
EVIL = "<script>alert(1)</script>"
EVIL_SHOWN = "&lt;script&gt;alert(1)&lt;/script&gt;"


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "hub.db")


@pytest.fixture
def cfg(tmp_path):
    site = {"domain": "example.com", "api_url": "https://hub-api.example.com"}
    return HubConfig(db_path=tmp_path / "hub.db", dev=True, admins=("ada@example.com",), **site)


def _item(n: int, headline: str, project: str = MOBILE, details: str = "", pack=None) -> Item:
    return Item(f"{n:016x}", headline, details, project, None, "2026-10-04", pack=pack or "")


def _member(store, email, name, items=(), *, read_only=False, kept=()):
    member = store.add_member(email, name, read_only=read_only, today=TODAY)
    if items or kept:
        token, _ = store.redeem_join_code(store.create_join_code(member.id, NOW), "machine 1", NOW)
        device = store.device_for_token(token, TODAY)
        store.put_items(device, [*kept, *items], [], TODAY)
        if kept:  # they leave the board, their packs kept
            store.put_items(device, list(items), [], TODAY)
    return member


def _client(store, cfg, email=None, *, assistant=None, site="same-origin", verifier=None):
    app = build_web_app(store, cfg, clock=lambda: NOW, verifier=verifier, assistant=assistant)
    sent = {"sec-fetch-site": site} if site else {}
    if email is not None:
        sent[DEV_HEADER] = email
    return TestClient(app, client=("127.0.0.1", 50000), headers=sent)


def _api(store, cfg) -> TestClient:
    return TestClient(build_api_app(store, cfg, clock=lambda: NOW))


def _join_codes(store: Store) -> int:
    return store._db.execute("SELECT COUNT(*) FROM join_codes WHERE used = 0").fetchone()[0]


def _main(page: str) -> str:
    """A page's <main>, without the stylesheet in its head (its comments name tags too)."""
    return page.split("<main>", 1)[1]


def _strip(text: str) -> str:
    return html.unescape(re.sub(r"<style>.*?</style>|<[^>]+>", " ", text, flags=re.S))


def _shared(store: Store, n: int):
    return next(t for t in store.team_items() if t.item.id == f"{n:016x}")


class FakeAssistant:
    def __init__(self, sentences=(), pairs=()) -> None:
        self.sentences, self.pairs, self.questions = list(sentences), list(pairs), []

    async def ask(self, question: str):
        self.questions.append(question)
        return SimpleNamespace(reply=None, sentences=self.sentences, error=None)

    def overlaps(self):
        return "2026-10-05", self.pairs


class _Boom(FakeAssistant):
    async def ask(self, question: str):
        raise RuntimeError(f"could not answer: {question}")


class _Verifier:
    def __init__(self, result) -> None:
        self.result = result

    def email_of(self, request):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _Racing:
    """The first member lookup misses a read-only member made a moment ago."""

    def __init__(self, store: Store) -> None:
        self.store, self.looked_up = store, False

    def __getattr__(self, name: str):
        return getattr(self.store, name)

    def member_by_email(self, email: str):
        first, self.looked_up = not self.looked_up, True
        return None if first else self.store.member_by_email(email)


@pytest.fixture
def team(store):
    ada = _member(store, "ada@example.com", "Ada", [_item(1, "Cache thumbnail images")])
    dana = _member(
        store,
        "dana@example.com",
        "Dana",
        [_item(2, "Rewrite the pricing page", "Marketing site"), _item(3, "Session recorder")],
    )
    return ada, dana


def test_tag_escapes_values_and_passes_safe_markup_through():
    assert tag("<p>{}</p>", '<b>"x" & y\'') == "<p>&lt;b&gt;&quot;x&quot; &amp; y&#x27;</p>"
    assert tag("<div>{}</div>", tag("<i>{}</i>", "{0}")) == "<div><i>{0}</i></div>"
    shown = page("<T>", Safe(""), nav=[("/a?b&c", "<N>")], me=(3, "<Dana>"))
    assert "<T>" not in shown and "<N>" not in shown and "<Dana>" not in shown
    assert 'href="/a?b&amp;c"' in shown


def test_only_signed_in_members_get_past_healthz_and_join(store, cfg, team):
    _, dana = team
    fake = FakeAssistant()
    nobody = _client(store, cfg, assistant=fake)
    assert nobody.get("/healthz").text == "ok"
    for r in [
        nobody.get("/"),
        nobody.get("/join"),
        nobody.get("/lessons"),
        nobody.post("/join/laptop"),
    ]:
        assert r.status_code == 403 and "Cache thumbnail" not in r.text
    assert nobody.post("/join/readonly").status_code == 403
    eve = _client(store, cfg, "eve@example.com", assistant=fake)
    device = store.devices(dana.id)[0].token_hash
    gets = ["/", "/?q=cache", "/lessons", f"/people/{dana.id}", "/me", "/admin", "/ask"]
    gets += ["/overlaps"]
    posts = {
        "/me/name": {"name": "Eve"},
        "/me/leave": {"confirm": "yes"},
        "/me/devices/remove": {"device": device},
        "/admin/remove": {"member_id": str(dana.id), "confirm": "yes"},
        "/ask": {"question": "who is on pricing?"},
    }
    sent = [eve.get(p, follow_redirects=False) for p in gets]
    sent += [eve.post(p, data=d, follow_redirects=False) for p, d in posts.items()]
    for r in sent:
        assert (r.status_code, r.headers["location"]) == (303, "/join"), r.url
    assert eve.get("/join").status_code == 200
    assert fake.questions == [] and store.devices(dana.id) != []
    assert store.member_by_email("eve@example.com") is None and _join_codes(store) == 0


def test_outside_dev_identity_comes_only_from_a_verifier_that_answers(
    store, cfg, team, caplog, monkeypatch
):
    prod = dataclasses.replace(cfg, dev=False, iap_audience="/projects/1/global/backendServices/2")

    def get(verifier) -> int:
        app = build_web_app(store, prod, clock=lambda: NOW, verifier=verifier)
        headers = {IAP_HEADER: "assertion", DEV_HEADER: "ada@example.com"}
        return TestClient(app, client=("10.0.0.7", 1), headers=headers).get("/").status_code

    assert get(_Verifier("dana@example.com")) == 200
    assert get(_Verifier(None)) == 403
    with caplog.at_level(logging.INFO):
        assert get(_Verifier(OSError("jwks fetch failed for ada@example.com"))) == 403
    assert "OSError" in caplog.text and "ada@example.com" not in caplog.text
    monkeypatch.setattr("onthat.hub.web.request_email", lambda *args: "ada@example.com")
    assert get(None) == 403


def test_every_page_escapes_teammate_text_runs_no_script_and_sends_the_headers(store, cfg, team):
    tricky = 'R&D #1 "alpha" <b onclick=x>'
    kept = [_item(8, EVIL, tricky, pack=EVIL)]  # on Lessons and Ask
    mal = _member(
        store,
        "<img src=x onerror=alert(1)>@example.com",
        "Mal",
        [_item(9, EVIL, tricky, EVIL)],
        kept=kept,
    )
    said = SimpleNamespace(
        text="Mal is on <b>it</b>.", cites=[_shared(store, 9), *store.past_packs()]
    )
    fake = FakeAssistant([said], pairs=[(_shared(store, 1), _shared(store, 9))])
    ada = _client(store, cfg, "ada@example.com", assistant=fake)
    home = ada.get("/")
    (link,) = re.findall(r'href="(/lessons\?project=R%26D[^"]*)"', home.text)
    assert "&" not in link and "#" not in link
    shown = {
        "home": home,
        "person": ada.get(f"/people/{mal.id}"),
        "one project": ada.get(html.unescape(link)),
        "ask": ada.post("/ask", data={"question": "who is on <img src=q>?"}),
        "overlaps": ada.get("/overlaps"),
        "lessons": ada.get("/lessons"),
    }
    for name, r in shown.items():
        assert EVIL_SHOWN in r.text, name
    assert "Cache thumbnail" not in shown["one project"].text
    assert "Mal is on &lt;b&gt;it&lt;/b&gt;." in shown["ask"].text
    assert "who is on &lt;img src=q&gt;?" in shown["ask"].text
    searched = ada.get("/", params={"q": '"><img src=x>'})
    assert 'value="&quot;&gt;&lt;img src=x&gt;"' in searched.text
    admin = ada.get("/admin")
    assert "&lt;img src=x onerror=alert(1)&gt;@example.com" in admin.text
    others = [searched, admin, ada.get("/me"), ada.get("/ask"), ada.get("/join")]
    others += [ada.get("/people/9999"), _client(store, cfg).get("/")]
    others += [_client(store, cfg, "eve@example.com").post("/join/laptop")]
    for r in [*shown.values(), *others, _client(store, cfg).get("/healthz")]:
        text = r.text.lower()
        assert r.headers["content-security-policy"] == CSP, r.url
        assert r.headers["cache-control"] == "no-store", r.url
        text = text.replace(f"<script>{COPY_SCRIPT}</script>".lower(), "")  # the one allowed
        assert "<script" not in text and "<img" not in text and "<b " not in text, r.url
        assert "<link" not in text and "<iframe" not in text and "url(" not in text, r.url
        assert not re.search(r"<[^>]+\son\w+\s*=", re.sub(r'"[^"]*"', "", text)), r.url
        assert not re.search(r'(?:src|href|action)="(?:https?:)?//', text), r.url


def test_each_command_has_a_copy_button_run_by_the_one_script_the_csp_allows(store, cfg, team):
    dana = _client(store, cfg, "dana@example.com")
    setup = dana.get("/join")
    blocks = re.findall(r'<pre class="cmd">.*?</pre>', setup.text, flags=re.S)
    assert len(blocks) == 4  # join (in one), update, auto-share, the Claude Code allow
    assert all('<button class="copy" type="button" hidden>Copy</button>' in b for b in blocks)
    (script,) = re.findall(r"<script>(.*?)</script>", setup.text, flags=re.S)
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    policy = setup.headers["content-security-policy"]
    assert f"script-src 'sha256-{digest}'" in policy and SCRIPT_HASH == f"sha256-{digest}"
    assert "unsafe" not in policy.split("script-src")[1].split(";")[0]
    assert "<script" not in dana.get("/").text  # a page without commands runs no script


@pytest.mark.parametrize(
    ("headers", "dev", "expected"),
    [
        ({"sec-fetch-site": "same-origin"}, False, True),
        ({"sec-fetch-site": "cross-site"}, False, False),
        ({"sec-fetch-site": "same-site"}, False, False),
        ({"sec-fetch-site": "cross-site", "origin": "https://hub.example.com"}, False, False),
        ({"origin": "https://hub.example.com"}, False, True),
        ({"origin": "https://evil.example"}, False, False),
        ({"origin": "https://hub.example.com.evil.example"}, False, False),
        ({"origin": "http://localhost:8788"}, False, False),
        ({"origin": "http://localhost:8788"}, True, True),
        ({"origin": "http://evil.example"}, True, False),
        ({}, False, False),
    ],
)
def test_a_post_must_come_from_the_hubs_own_pages(tmp_path, headers, dev, expected):
    raw = [(k.encode(), v.encode()) for k, v in headers.items()]
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": raw})
    cfg = HubConfig(db_path=tmp_path / "hub.db", dev=dev, web_origin="https://hub.example.com")
    assert same_origin(request, cfg) is expected


def test_a_hub_without_a_web_origin_accepts_no_origin_header(tmp_path):
    raw = [(b"origin", b"")]
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": raw})
    assert same_origin(request, HubConfig(db_path=tmp_path / "hub.db")) is False


def test_a_post_from_elsewhere_changes_nothing(store, cfg, team):
    ada, dana = team
    [device] = store.devices(dana.id)
    for site in ["cross-site", "same-site", None]:
        eve = _client(store, cfg, "eve@example.com", site=site)
        assert eve.post("/join/laptop").status_code == 403
        assert eve.post("/join/readonly").status_code == 403
        ada_elsewhere = _client(store, cfg, "ada@example.com", site=site)
        for path, data in [
            ("/me/leave", {"confirm": "yes"}),
            ("/me/name", {"name": "Mallory"}),
            ("/admin/remove", {"member_id": str(dana.id), "confirm": "yes"}),
        ]:
            assert ada_elsewhere.post(path, data=data).status_code == 403
    assert store.member_by_email("eve@example.com") is None and _join_codes(store) == 0
    assert store.member(ada.id).name == "Ada" and store.devices(dana.id) == [device]


def test_join_with_this_laptop_gives_a_single_use_code_only_in_the_page_body(
    store, cfg, team, caplog
):
    cfg = dataclasses.replace(cfg, install_source="git+https://example.com/fork.git")
    eve = _client(store, cfg, "eve@example.com")
    with caplog.at_level(logging.DEBUG):
        joined = eve.post("/join/laptop", follow_redirects=False)
        assert (joined.status_code, joined.headers.get("location")) == (303, "/join#join")
        r = eve.get("/join")  # the one Setup page: the command is on it, folded
    one = r"\$\s+uv tool install --force (\S+) && onthat install-agent --yes && onthat hub join "
    found = re.search(one + r"(\S+)\s+(ontj_[A-Za-z0-9_-]+)", _strip(r.text))  # one command
    assert found is not None and found.group(1, 2) == (cfg.install_source, cfg.api_url)
    assert r.text.count('<pre class="cmd">') == 4  # join, update, auto-share, Claude Code allow
    folded = re.findall(r'<details class="([a-z]+)"', _main(r.text))
    assert folded == ["reveal", "fold"]  # the join command, then what is shared
    assert "/join/laptop" not in r.text  # nothing on the page leads to another page
    code = found.group(3)
    assert r.text.count(code) == 1 and code not in caplog.text
    assert all(code not in value for value in r.headers.values())
    # opened from a link, the back button or a sign-in redirect: back to Join, no new code
    before = _join_codes(store)
    for path in ("/join/laptop", "/join/readonly"):
        got = _client(store, cfg, "eve@example.com").get(path, follow_redirects=False)
        assert (got.status_code, got.headers.get("location")) == (303, "/join")
    assert _join_codes(store) == before
    attributes = re.findall(r'(?:href|action|src)="[^"]*"', r.text)
    assert attributes and all(code not in a and "?" not in a for a in attributes)
    api = _api(store, cfg)
    assert api.post("/v1/join", json={"code": code, "label": "machine 1"}).status_code == 200
    assert api.post("/v1/join", json={"code": code, "label": "machine 2"}).status_code == 410


def test_setup_puts_the_steps_first_and_folds_what_is_shared_last(store, cfg, team):
    cfg = dataclasses.replace(cfg, install_source="git+ssh://git@github.com/Acme/onthat.git")
    _member(store, "sam@example.com", "Sam")  # joined, no laptop yet
    _member(store, "pat@example.com", "Pat", read_only=True)
    join = (
        f"uv tool install --force {cfg.install_source} && onthat install-agent --yes && onthat hub"
    )
    update = f"uv tool install --force {cfg.install_source} && onthat install-agent --yes Copy"
    wanted = [  # one page, with or without a laptop: Install again would start one over
        "Set up this laptop",
        "Click Install",
        join,
        "Start a new Claude",
        "Already set up on this laptop? Update instead:",
        update,
        "Optional",
        "onthat settings share auto --repos '<org_repos_name>/*'",
        "If Claude Code blocks an Onthat share",
        "then restart Claude Code",
        "What is shared and who can read it",
        "Only what you approve",
    ]
    for email in ("sam@example.com", "dana@example.com"):  # no laptop yet, and one
        page = _client(store, cfg, email).get("/join").text
        assert '<a href="/join" aria-current' in page and ">Install<" in page
        shown = _strip(page)
        found = [shown.find(s) for s in wanted]
        assert -1 not in found and found == sorted(found), dict(zip(wanted, found, strict=True))
        assert shown.count("onthat settings share auto") == 1
        # folded: the join command, which carries a single-use code, and what is shared
        main = _main(page)
        (command,) = re.findall(r'<details class="reveal">.*?</details>', main, re.S)
        assert command.startswith('<details class="reveal"><summary class="btn pri lg" id="join')
        assert "onthat hub join" in command and main.count("<details") == 2
        card = main[main.index('id="join"') :]  # Install copies the card's first command
        assert "onthat hub join" in card[: card.index("</pre>")]
        (facts,) = re.findall(r'<details class="fold">.*?</details>', main, re.S)
        assert "Only what you approve" in facts and "What is not shared" in facts
        assert '<div class="facts" id="shared">' in facts  # the board's link opens the fold
    for email in ("pat@example.com", "eve@example.com"):
        page = _client(store, cfg, email).get("/join").text
        assert "Update instead" not in page and ">Setup<" not in page
        main = _main(page)  # to join, or read only: what is shared comes after, folded
        assert main.index("read only") < main.index('<details class="fold">')


def test_setup_buttons_share_one_style_and_its_script_never_hides_a_step(store, cfg, team):
    """Install and the team tool's link look alike, and nothing on Setup is swapped out: the
    join command stays where Install opened it, with the next step under it."""
    url = "https://example.com/atlas"
    atlas = dataclasses.replace(cfg, also_ask=AlsoAsk("Atlas", "atlas", ("search",), url))
    page = _client(store, atlas, "dana@example.com").get("/join").text
    styles = set(re.findall(r'class="(btn[^"]*)"', page))
    assert styles == {"btn pri lg"}
    assert ".hidden=true" not in COPY_SCRIPT and "join.hidden" not in COPY_SCRIPT
    assert "getElementById('next')" not in COPY_SCRIPT


def test_setup_names_the_hubs_team_repos_in_the_auto_share_command(store, cfg, team):
    acme = dataclasses.replace(cfg, team_repos=("Acme/*", "Acme-labs/*"))
    shown = _strip(_client(store, acme, "dana@example.com").get("/join").text)
    assert "onthat settings share auto --repos 'Acme/*' 'Acme-labs/*'" in shown
    assert "org_repos_name" not in shown


def test_the_join_page_links_the_tool_the_hub_also_asks_only_with_its_install_page(
    store, cfg, team
):
    url = "https://example.com/atlas?for=onthat&os=mac"
    atlas = dataclasses.replace(cfg, also_ask=AlsoAsk("Atlas", "atlas", ("search",), url))
    link = f'<a class="btn pri lg" href="{html.escape(url)}">Install Atlas</a>'
    setup = _client(store, atlas, "eve@example.com").post("/join/laptop").text
    assert link in setup
    shown = _strip(setup)  # the steps first, then the tool, then auto-share
    steps = ["Start a new Claude", "Install Atlas", "Auto-share"]
    assert [shown.find(s) for s in steps] == sorted(shown.find(s) for s in steps)
    assert link in _client(store, atlas, "dana@example.com").get("/join").text
    unlinked = dataclasses.replace(atlas, also_ask=AlsoAsk("Atlas", "atlas", ("search",)))
    assert "Atlas" not in _client(store, unlinked, "eve@example.com").post("/join/laptop").text
    assert "Atlas" not in _client(store, unlinked, "dana@example.com").get("/join").text


def test_a_read_only_member_never_gets_a_laptop_code(store, cfg, team):
    pat = _client(store, cfg, "pat@example.com")
    joined = pat.post("/join/readonly")
    assert joined.url.path == "/" and "Cache thumbnail" in joined.text
    assert "/join/laptop" not in pat.get("/join").text
    assert pat.post("/join/readonly", follow_redirects=False).status_code == 303
    for client in [pat, _client(_Racing(store), cfg, "pat@example.com")]:
        refused = client.post("/join/laptop")
        assert refused.status_code == 409 and "ontj_" not in refused.text
    member = store.member_by_email("pat@example.com")
    assert member.read_only and store.devices(member.id) == []
    assert _join_codes(store) == 0 and len(store.members()) == 3


def test_only_admins_matched_without_case_see_admin_or_remove_anyone(store, cfg, team):
    ada, dana = team
    shouty = dataclasses.replace(cfg, admins=("ADA@Example.COM",))
    dana_client = _client(store, shouty, "dana@example.com")
    assert dana_client.get("/admin").status_code == 403
    assert 'href="/admin"' not in dana_client.get("/").text
    removal = {"member_id": str(ada.id), "confirm": "yes"}
    assert dana_client.post("/admin/remove", data=removal).status_code == 403
    assert store.member(ada.id) is not None
    ada_client = _client(store, shouty, "ada@example.com")
    assert ada_client.get("/admin").status_code == 200
    assert 'href="/admin"' in ada_client.get("/").text


@pytest.mark.parametrize("by", ["admin", "leave"])
def test_removal_needs_the_box_ticked_then_deletes_everything_at_once(store, cfg, team, by):
    _, dana = team
    code = store.create_join_code(dana.id, NOW)
    ada = _client(store, cfg, "ada@example.com")
    if by == "admin":
        client, path, data = ada, "/admin/remove", {"member_id": str(dana.id)}
    else:
        client, path, data = _client(store, cfg, "dana@example.com"), "/me/leave", {}
    for confirm in [{}, {"confirm": "on"}, {"confirm": "YES"}]:
        assert client.post(path, data=data | confirm).status_code == 400
    assert store.member(dana.id) and store.devices(dana.id) and store.items_of(dana.id)
    history = lambda: " ".join(e.headline for e in store.flow(project=None, weeks=8, today=TODAY))  # noqa: E731
    assert _join_codes(store) == 1 and "Rewrite the pricing" in history()
    assert client.post(path, data=data | {"confirm": "yes"}, follow_redirects=False).is_redirect
    assert store.member(dana.id) is None
    for table in ["devices", "items", "history", "join_codes"]:  # not just hidden: gone
        sql = f"SELECT COUNT(*) FROM {table} WHERE member_id = ?"
        assert store._db.execute(sql, (dana.id,)).fetchone()[0] == 0, table
    assert "Rewrite the pricing" not in ada.get("/").text + history()
    assert _api(store, cfg).post("/v1/join", json={"code": code, "label": "x"}).status_code == 410


def test_on_me_a_member_removes_only_their_own_laptops_and_renames_only_validly(store, cfg, team):
    ada, dana = team
    [mine], [theirs] = store.devices(ada.id), store.devices(dana.id)
    client = _client(store, cfg, "ada@example.com")
    text = client.get("/me").text
    assert mine.token_hash in text and theirs.token_hash not in text
    remove = "/me/devices/remove"
    assert client.post(remove, data={"device": theirs.token_hash}).status_code == 404
    assert store.devices(dana.id) == [theirs]
    assert client.post(remove, data={"device": mine.token_hash}).url.path == "/me"
    assert store.devices(ada.id) == [] and store.items_of(ada.id) == []
    for name in ["Dana", "dANA", "R2-D2", "   ", "A" * 41]:
        assert client.post("/me/name", data={"name": name}).status_code == 400, name
    assert store.member(ada.id).name == "Ada"
    assert client.post("/me/name", data={"name": "Ada L"}).url.path == "/me"


def test_no_page_shows_numbers_about_a_person(store, cfg, team):
    _, dana = team
    client = _client(store, cfg, "ada@example.com")
    person = _strip(client.get(f"/people/{dana.id}").text)
    assert "Rewrite the pricing page" in person
    assert not re.search(r"\b\d+\s+(items?|shared|updates?|projects?)\b", person, re.I)
    home = client.get("/").text
    people = home[home.index('<select id="who"') : home.index("</select>")]
    assert f'<option value="{dana.id}">Dana</option>' in people
    assert not re.search(r"\d", _strip(people))
    hers = _strip(client.get("/", params={"who": dana.id}).text)  # no count on a filtered page
    assert "Rewrite the pricing page" in hers
    assert not re.search(r"\b\d+\s+(items?|projects?)\b", hers, re.I)


def test_projects_filter_to_items_with_a_commit_or_pr(store, cfg, team):
    pr = dataclasses.replace(_item(4, "Ship the grid cache"), stage="pr")
    committed = dataclasses.replace(_item(5, "Round the hours", "Billing"), stage="commit")
    _member(store, "max@example.com", "Max", [pr, committed])
    client = _client(store, cfg, "ada@example.com")
    everything = _strip(client.get("/").text)
    assert "Cache thumbnail images" in everything and "Ship the grid cache" in everything
    assert "In flight on the team" in everything and "worked on in the last 14 days" in everything
    work = client.get("/", params={"stage": "work", "q": '"><img src=x>'})
    assert "No shared items match." in work.text and "&lt;img src=x&gt;" in work.text
    work = _strip(client.get("/?stage=work").text)
    assert "Ship the grid cache" in work and "Round the hours" in work
    assert "Cache thumbnail images" not in work and "Session recorder" not in work
    assert "With a commit or PR" in work and "With a commit or PR" in everything
    assert "Session recorder" in _strip(client.get("/?stage=pr").text)  # only "work" filters


def _rows(page: str) -> list[tuple[str, str]]:
    """The Projects page's project rows in order: (" open" or "", the project's name)."""
    return re.findall(r'<details class="proj"( open)?><summary>.*?</span>(.*?)</h3>', page)


def test_projects_are_rows_newest_first_closed_until_a_filter_opens_them(store, cfg, team):
    client = _client(store, cfg, "ada@example.com")
    assert _rows(client.get("/").text) == [(" open", MOBILE), (" open", "Marketing site")]
    days = ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05"]
    steps = [
        dataclasses.replace(_item(10 + n, f"Step {n}", f"Project {n}"), active_on=day)
        for n, day in enumerate(days)
    ]
    steps[0] = dataclasses.replace(steps[0], stage="pr")
    lee = _member(store, "lee@example.com", "Lee", steps)
    page = client.get("/").text
    assert _rows(page) == [
        ("", "Project 4"),
        ("", MOBILE),  # ties by name
        ("", "Marketing site"),
        ("", "Project 3"),
        ("", "Project 2"),
        ("", "Project 1"),
        ("", "Project 0"),
    ]
    assert "2 items" in _strip(page) and "People" not in _strip(page)
    for params in ({"q": "step"}, {"who": lee.id}, {"stage": "work"}):
        rows = _rows(client.get("/", params=params).text)
        assert rows and all(opened for opened, _ in rows), params


def test_a_team_group_is_one_row_with_its_counts_people_and_overlap_flag(store, cfg, team):
    store.put_groups(
        0,
        [
            {"name": "Apps", "projects": [MOBILE, "Marketing site"]},
            {"name": "Infra", "projects": ["Ops", "Not on the board"]},
        ],
    )
    for n, name in enumerate(["Lee", "Max", "Ned", "Oda", "Pia"]):  # "apps": the group's name
        _member(store, f"{name.lower()}@example.com", name, [_item(10 + n, f"Step {n}", "apps")])
    _member(store, "rae@example.com", "Rae", [_item(20, "Tidy the logs", "Ops")])
    fake = FakeAssistant(pairs=[(_shared(store, 1), _shared(store, 2))])
    page = _client(store, cfg, "ada@example.com", assistant=fake).get("/").text
    (group,) = re.findall(r'<details class="proj grp" open><summary>(.*?)</summary>', page)
    shown = " ".join(_strip(group).split())
    assert shown.startswith("Apps 3 projects · 8 items May be the same work")
    assert "Ada, Dana, Lee, Max, Ned, Oda, Pia yesterday" in shown
    assert group.count('class="av c') == 5 and ">+2<" in group
    # inside the group, newest first and closed; Infra has one project here: a row of its own
    assert _rows(page) == [("", MOBILE), ("", "apps"), ("", "Marketing site"), (" open", "Ops")]
    assert "Other projects" not in page and "Step 4" in page
    saved = [{"name": "Web", "projects": ["A", "B"]}, {"name": "Mobile", "projects": ["Web", "C"]}]
    arranged = _arrange(dict.fromkeys("A B Web C".split(), []), saved)  # the saved list wins
    assert [(g, [p for p, _ in rows]) for g, rows in arranged] == [
        ("Web", ["A", "B"]),
        ("Mobile", ["Web", "C"]),
    ]


def test_projects_that_differ_only_in_case_are_one_project_grouped_in_any_case(store, cfg, team):
    store.put_groups(0, [{"name": "Apps", "projects": ["ANDROID APP"]}])  # saved in another case
    newest = Item(f"{40:016x}", "Tidy the grid", "", "android App", None, "2026-10-05")
    lee = _member(store, "lee@example.com", "Lee", [dataclasses.replace(newest, pack=PACK)])
    page = _client(store, cfg, "ada@example.com").get("/").text
    # one row, under the newest item's spelling, in the group that lists it in another case
    assert [name for _, name in _rows(page)] == ["android App", "Marketing site"]
    assert all(h in page for h in ("Cache thumbnail images", "Session recorder", "Tidy the grid"))
    # a person's page names who else shares in the project, whatever case they wrote it in
    mine = _strip(_client(store, cfg, "lee@example.com").get(f"/people/{lee.id}").text)
    assert "Ada" in mine and "Dana" in mine
    lessons = _client(store, cfg, "ada@example.com").get("/lessons?project=ANDROID+APP").text
    assert PACK in html.unescape(lessons)
    assert {e.project for e in store.flow(project="ANDROID APP", weeks=8, today=TODAY)} == {
        "Android app",
        "android App",
    }


def test_the_person_filter_keeps_one_members_items_with_the_search_and_stage(store, cfg, team):
    ada, dana = team
    pr = dataclasses.replace(_item(4, "Ship the pricing grid", "Marketing site"), stage="pr")
    lee = _member(store, "lee@example.com", "Lee", [pr])
    pat = _member(store, "pat@example.com", "Pat", read_only=True)
    client = _client(store, cfg, "ada@example.com")

    def shown(**params) -> str:
        return _strip(client.get("/", params=params).text)

    options = re.findall(r'<option value="(\d*)"[^>]*>([^<]*)</option>', client.get("/").text)
    people = [(str(m.id), m.name) for m in (ada, dana, lee)]  # not Pat: nothing shared
    assert options == [("", "Everyone"), *people]
    hers = client.get("/", params={"who": dana.id}).text
    assert f'<option value="{dana.id}" selected>Dana</option>' in hers
    assert f'href="/?who={dana.id}&amp;stage=work"' in hers  # the stage chips keep it
    hers = _strip(hers)
    assert "Items shared by Dana" in hers and "Session recorder" in hers
    assert "Cache thumbnail" not in hers and "Ship the pricing grid" not in hers
    searched = shown(who=dana.id, q="pricing")
    assert "Rewrite the pricing page" in searched and "Session recorder" not in searched
    assert "Ship the pricing grid" not in searched
    assert "Ship the pricing grid" in shown(who=lee.id, stage="work")
    assert "No shared items match." in shown(who=dana.id, stage="work")
    everyone = shown()
    for bad in ["abc", "9999", "-1", " 2", "²", "1" * 5000, str(pat.id)]:
        assert shown(who=bad) == everyone, bad


def test_packs_are_on_the_lessons_page_by_project_and_never_on_the_board(store, cfg, team):
    ada, _ = team
    [device] = store.devices(ada.id)
    pack = "Chose an LRU cache " + EVIL
    store.put_items(device, [_item(1, "Cache thumbnail images", pack=pack)], [], TODAY)
    steps = [
        dataclasses.replace(
            _item(100 + n, f"Earlier step {n}", "Billing", pack="Tried polling."), active_on=day
        )
        for n, day in ((1, "2026-09-20"), (2, "2026-10-01"))
    ]
    lee = _member(store, "lee@example.com", "Lee", kept=steps)
    client = _client(store, cfg, "ada@example.com")
    board = [client.get(p).text for p in ("/", f"/people/{ada.id}", f"/people/{lee.id}")]
    for text in board:
        assert "LRU" not in text and "Tried polling" not in text and "Earlier step" not in text
    assert "Cache thumbnail" not in _strip(client.get("/", params={"q": "lru"}).text)
    links = re.findall(r'href="(/lessons\?[^"]*)"', board[0])
    assert [html.unescape(link) for link in links] == ["/lessons?project=" + quote_plus(MOBILE)]
    lessons = client.get("/lessons").text
    assert EVIL_SHOWN in lessons and "Rewrite the pricing" not in lessons
    shown = _strip(lessons)
    order = [
        shown.index(t)
        for t in (MOBILE, "Chose an LRU", "Billing", "Earlier step 2", "Earlier step 1")
    ]
    assert order == sorted(order) and "left the board" in shown
    one = _strip(client.get(html.unescape(links[0])).text)
    assert "Chose an LRU cache" in one and "Earlier step" not in one
    pat = _member(store, "pat@example.com", "Pat", read_only=True)
    assert _client(store, cfg, pat.email).get("/lessons").status_code == 200
    assert not re.search(r"\b\d+\s+(items?|packs?|lessons?|shared)\b", shown, re.I)


def test_overlaps_show_each_item_once_in_one_card_per_group_of_linked_items(store, cfg):
    _member(store, "ada@example.com", "Ada", [_item(1, "Silence ladder")])
    _member(store, "dana@example.com", "Dana", [_item(2, "Intro limit"), _item(3, "Book wait")])
    _member(store, "ben@example.com", "Ben", [_item(4, "Quiet turns")])
    a, b, c, d = (_shared(store, n) for n in (1, 2, 3, 4))

    def cards(*pairs):
        fake = FakeAssistant(pairs=pairs)
        shown = _main(_client(store, cfg, "ada@example.com", assistant=fake).get("/overlaps").text)
        found = []
        for card in re.findall(r'<article class="pair">(.*?)</article>', shown, flags=re.S):
            heads = re.findall(r'<h2 class="hl">(.*?)</h2>', card)
            footer = re.search(r"between (.*?)\.</span>", card).group(1)
            people = card.count('class="col"')
            found.append((heads, _strip(footer), card.count("≈"), people))
        return found

    assert cards((a, b), (a, c)) == [  # one item like two of a teammate's: drawn once
        (["Silence ladder", "Intro limit", "Book wait"], "Ada and Dana", 1, 2)
    ]
    assert cards((a, b), (d, b)) == [  # a third person's item, linked through Dana's
        (["Silence ladder", "Intro limit", "Quiet turns"], "Ada, Dana and Ben", 2, 3)
    ]
    assert cards((a, b), (d, c)) == [  # not linked: their own cards, in the assistant's order
        (["Silence ladder", "Intro limit"], "Ada and Dana", 1, 2),
        (["Quiet turns", "Book wait"], "Ben and Dana", 1, 2),
    ]
    assert cards((a, b), (d, c), (a, c)) == [  # a later pair joins the two
        (["Silence ladder", "Intro limit", "Book wait", "Quiet turns"], "Ada, Dana and Ben", 2, 3)
    ]


def test_ask_and_overlaps_do_not_exist_when_the_assistant_is_off(store, cfg, team):
    client = _client(store, cfg, "ada@example.com")
    assert client.get("/ask").status_code == 404
    assert client.post("/ask", data={"question": "who is on pricing?"}).status_code == 404
    assert client.get("/overlaps").status_code == 404


def test_a_question_travels_only_in_a_post_body_and_an_error_is_a_plain_500(
    store, cfg, team, caplog
):
    fake = FakeAssistant()
    client = _client(store, cfg, "ada@example.com", assistant=fake)
    for text in [client.get("/").text, client.get("/ask").text]:
        assert text.count('formaction="/ask"') == text.count('formmethod="post" formaction="/ask"')
        for form in re.findall(r'<form[^>]*action="/ask"[^>]*>', text):
            assert 'method="post"' in form and "?" not in form
    client.get("/ask", params={"question": "in a url"})
    client.post("/ask", data={"question": "in a body"})
    assert fake.questions == ["in a body"]
    secret = "who is on the secret pricing plan?"
    with caplog.at_level(logging.DEBUG):
        r = _client(store, cfg, "ada@example.com", assistant=_Boom()).post(
            "/ask", data={"question": secret}
        )
    assert (r.status_code, r.text) == (500, "Something went wrong.")
    assert r.headers["cache-control"] == "no-store"
    assert "RuntimeError" in caplog.text and "secret pricing" not in caplog.text


@pytest.mark.parametrize("assistant", [None, FakeAssistant()])
def test_the_join_page_says_what_is_shared_and_who_reads_it(store, cfg, team, assistant):
    text = _strip(_client(store, cfg, "eve@example.com", assistant=assistant).get("/join").text)
    for fact in [
        "Only what you approve",
        "What is not shared",
        "Never prompts, transcripts, file contents, paths",
        "180 days",
        "every member of this hub, its admins",
        "Anthropic through the hub's Claude API key",
        "Lessons page",
    ]:
        assert fact in text, fact
    assert "Linear" not in text
    linear = dataclasses.replace(cfg, record="hub+linear", linear=LinearConfig("key", "ENG"))
    text = _strip(_client(store, linear, "eve@example.com", assistant=assistant).get("/join").text)
    for fact in [
        "an issue in your Linear team",  # not a member yet: their team is not known
        "everyone in that Linear workspace",
        "Linear keeps",
    ]:
        assert fact in text, fact
    dana = _client(store, linear, "dana@example.com", assistant=assistant)
    assert "an issue in Linear team ENG" in _strip(dana.get("/join").text)


TICKET_FACTS = [
    "Work you approve for one of your own open Linear tickets",  # comments there instead
    "a comment for each stage it reaches",
    "Onthat only ever moves that ticket forward",
    "Unsharing leaves a ticket as it is, with its comments",
]


@pytest.mark.parametrize("email", ["eve@example.com", "dana@example.com"])  # to join, member
def test_with_ticket_updates_on_setup_says_what_happens_to_your_tickets(store, cfg, team, email):
    off = dataclasses.replace(cfg, record="hub+linear", linear=LinearConfig("key", "ENG"))
    on = dataclasses.replace(off, linear=LinearConfig("", "ENG", "id", "secret", tickets=True))
    for hub_cfg, shown in [(cfg, False), (off, False), (on, True)]:
        text = _strip(_client(store, hub_cfg, email).get("/join").text)
        assert all((fact in text) is shown for fact in TICKET_FACTS), (hub_cfg.linear, text)


def test_a_member_in_several_linear_teams_picks_where_their_issues_go(store, cfg, team):
    linear = dataclasses.replace(cfg, record="hub+linear", linear=LinearConfig("key", "ENG"))
    ada, dana = team
    web = _client(store, linear, "dana@example.com")
    page = web.get("/me").text
    assert "go to team ENG for now" in _strip(page) and 'name="team"' not in page  # not looked up
    store.save_linear_teams(dana, ["MOB", "WEB"], NOW.isoformat())
    page = web.get("/me").text
    assert page.count('type="radio" name="team"') == 3 and 'value="ENG" checked' in page
    assert "ENG (this hub's default)" in _strip(page)
    picked = web.post("/me/linear-team", data={"team": "WEB"}, follow_redirects=False)
    assert picked.status_code == 303 and 'value="WEB" checked' in web.get("/me").text
    assert "an issue in Linear team WEB" in _strip(web.get("/join").text)
    assert web.post("/me/linear-team", data={"team": "OPS"}).status_code == 400
    assert store.linear_teams(dana.id).chosen == "WEB"
    store.save_linear_teams(ada, ["ENG"], NOW.isoformat())  # only the hub's team: no choice
    page = _client(store, linear, "ada@example.com").get("/me").text
    assert 'name="team"' not in page and "go to team ENG." in _strip(page)
    # read only, or a hub that keeps no Linear issues: no team at all
    _member(store, "pat@example.com", "Pat", read_only=True)
    assert "Linear team" not in _client(store, linear, "pat@example.com").get("/me").text
    plain = _client(store, cfg, "dana@example.com")
    assert "Linear team" not in plain.get("/me").text
    assert plain.post("/me/linear-team", data={"team": "ENG"}).status_code == 404


def test_the_docs_and_setup_give_the_same_allow_command():
    from pathlib import Path

    from onthat.hub.pages.join import ALLOW_IN_CLAUDE

    docs = (Path(__file__).parent.parent / "docs" / "settings.md").read_text()
    assert ALLOW_IN_CLAUDE in docs  # they have the Codex one too


def test_a_project_named_for_a_group_joins_it_unless_another_group_lists_it():
    groups = [
        {"name": "Mobile", "projects": ["Mobile brain viewer"]},
        {"name": "Docs Next", "projects": []},
        {"name": "Docs", "projects": ["Mobile tools"]},  # a saved membership wins
    ]
    names = ["Mobile brain viewer", "mobile Model effort", "Mobilex", "Docs Next pages"]
    names += ["Docs story eval", "Mobile tools", "Ops"]
    arranged = _arrange(dict.fromkeys(names, []), groups)
    assert [(g, [p for p, _ in rows]) for g, rows in arranged] == [
        ("Mobile", ["mobile Model effort", "Mobile brain viewer"]),  # named for it, then listed
        ("Docs Next", ["Docs Next pages"]),  # the longest name it is named for
        ("Docs", ["Docs story eval", "Mobile tools"]),
        (None, ["Mobilex", "Ops"]),  # no space after the name: not named for it
    ]


def test_setup_gives_the_command_that_stops_claude_code_blocking_a_share(store, cfg, team):
    from onthat.hub.pages.join import ALLOW_IN_CLAUDE

    page = _client(store, cfg, "dana@example.com").get("/join").text
    start = page.index('<section class="panel" id="allow">')  # its own section, in view
    section = page[start : page.index("</section>", start)]
    assert "<details" not in section and "<ol" not in section
    nxt = page[page.index('id="next"') :]
    assert "If Claude Code blocks" not in nxt[: nxt.index("</section>")]
    shown = " ".join(_strip(section).split())  # the command, then how to run it
    assert shown == (
        f"If Claude Code blocks an Onthat share $ {ALLOW_IN_CLAUDE} Copy Copy and paste it in your "
        "Terminal, then restart Claude Code."
    )


def test_the_flow_page_is_gone_and_its_old_links_land_on_projects(store, cfg, team):
    said = SimpleNamespace(text="Ada is on it.", cites=[_shared(store, 1)])  # one project
    ada = _client(store, cfg, "ada@example.com", assistant=FakeAssistant([said]))
    for path in ("/flow", "/flow?project=Android+app"):
        r = ada.get(path, follow_redirects=False)
        assert (r.status_code, r.headers["location"]) == (303, "/")
    pages = {
        "projects": ada.get("/").text,
        "person": ada.get(f"/people/{team[1].id}").text,
        "answer": ada.post("/ask", data={"question": "who is on the thumbnails?"}).text,
    }
    for name, text in pages.items():
        assert "/flow" not in text and ">Flow<" not in text, name


def test_an_extra_team_domain_gets_the_join_page_and_a_join_code(store, cfg):
    two = dataclasses.replace(cfg, extra_domains=("example.org",))
    assert _client(store, cfg, "noor@example.org").get("/join").status_code == 403
    noor = _client(store, two, "noor@example.org")
    assert noor.get("/join").status_code == 200
    joined = noor.post("/join/laptop", follow_redirects=False)
    assert (joined.status_code, joined.headers.get("location")) == (303, "/join#join")
    assert store.member_by_email("noor@example.org") is not None
    assert _client(store, two, "eve@example.net").get("/join").status_code == 403
