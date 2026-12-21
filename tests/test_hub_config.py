from pathlib import Path

import pytest

from onthat.hub.config import AlsoAsk, HubConfig, load_config

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy" / "hub.toml.example"
# The keys a hub cannot guess: who may sign in, and the addresses it shows and checks.
SITE = 'domain = "example.com"\napi_url = "https://hub-api.example.com"\n'
SITE += 'web_origin = "https://hub.example.com"\n'


def _load(tmp_path, text: str, *, site: str = SITE, **kwargs):
    path = tmp_path / "hub.toml"
    path.write_text('db_path = "/x"\n' + site + text)
    return load_config(path, **kwargs)


ATLAS = '[also_ask]\nname = "Atlas"\nserver = "atlas"\ntools = ["who_is_on", "search"]\n'


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("dev = true\n", "unknown hub config key: dev"),
        ("api_prot = 1\n", "unknown hub config key: api_prot"),
        ('api_port = "8787"\n', "wrong type for hub config key: api_port"),
        ("api_port = true\n", "wrong type for hub config key: api_port"),
        ('admins = ["not-an-email"]\n', "wrong type for hub config key: admins"),
        ("history_weeks = -1\n", "wrong value for hub config key: history_weeks"),
        ('timezone = "Mars/Base"\n', "wrong value for hub config key: timezone"),
        ('domain = ""\n', "wrong value for hub config key: domain"),
        ('domain = "@example.com"\n', "wrong value for hub config key: domain"),
        ('domain = "localhost"\n', "wrong value for hub config key: domain"),
        ('extra_domains = "example.org"\n', "wrong type for hub config key: extra_domains"),
        ('never_share = "Acme/*"\n', "wrong type for hub config key: never_share"),
        ('never_share = ["Acme/*", "Acme"]\n', "wrong value for hub config key: never_share"),
        ('team_repos = "Acme/*"\n', "wrong type for hub config key: team_repos"),
        ('team_repos = ["Acme"]\n', "wrong value for hub config key: team_repos"),
        ('team_repos = ["Acme/*\'"]\n', "wrong value for hub config key: team_repos"),
        (
            'install_source = "onthat;rm${IFS}-rf${IFS}~"\n',
            "wrong value for hub config key: install_source",
        ),
        (
            ATLAS + 'install_url = "https://example.com/x\\" onclick=\\"y"\n',
            "wrong value for hub config key: also_ask.install_url",
        ),
    ],
)
def test_bad_configs_are_refused_by_key(tmp_path, text, message):
    site = "\n".join(ln for ln in SITE.splitlines() if ln.split()[0] not in text) + "\n"
    with pytest.raises(ValueError, match=message):
        _load(tmp_path, text, site=site)


IAP = 'iap_audience = "/projects/1/global/backendServices/2"\n'


@pytest.mark.parametrize("key", ["domain", "api_url", "web_origin"])
def test_with_web_pages_a_config_must_name_the_team_domain_and_its_own_addresses(tmp_path, key):
    site = "".join(ln + "\n" for ln in SITE.splitlines() if not ln.startswith(key + " "))
    for text, dev in [(IAP, False), ("", True)]:  # behind Google's sign-in, or in dev mode
        with pytest.raises(ValueError, match=f"missing hub config key: {key}"):
            _load(tmp_path, text, site=site, dev=dev)


def test_a_hub_without_web_pages_needs_only_its_database_and_its_address(tmp_path):
    cfg = _load(tmp_path, "", site='api_url = "https://hub-api.example.com"\n')
    assert (cfg.iap_audience, cfg.domains, cfg.assistant) == (None, (), False)


def test_the_assistant_needs_an_api_key_which_is_never_shown(tmp_path):
    with pytest.raises(ValueError, match="missing hub config key: anthropic_api_key"):
        _load(tmp_path, "assistant = true\n")
    cfg = _load(tmp_path, 'assistant = true\nanthropic_api_key = "sk-ant-secret"\n')
    assert cfg.assistant and cfg.anthropic_api_key == "sk-ant-secret"
    assert "sk-ant-secret" not in repr(cfg)
    with pytest.raises(ValueError, match="wrong value .*: anthropic_api_key") as err:
        _load(tmp_path, 'anthropic_api_key = "sk-ant-secret\\n"\n')
    assert "sk-ant-secret" not in str(err.value)


def test_defaults_name_no_site_and_count_days_in_utc(tmp_path):
    cfg = HubConfig(db_path=tmp_path / "hub.db")
    assert (cfg.domain, cfg.api_url, cfg.web_origin) == ("", "", "")
    assert cfg.timezone == "UTC"
    assert cfg.install_source == "git+https://github.com/mangate-ai/onthat.git"
    loaded = _load(tmp_path, "")
    assert (loaded.domain, loaded.timezone) == ("example.com", "UTC")


@pytest.mark.parametrize("bad", ['["@example.org"]', '["localhost"]', "[1]"])
def test_an_extra_domain_must_be_a_domain(tmp_path, bad):
    with pytest.raises(ValueError, match="wrong value for hub config key: extra_domains"):
        _load(tmp_path, f"extra_domains = {bad}\n")


def test_extra_domains_join_the_team_domain_lower_cased(tmp_path):
    cfg = _load(tmp_path, 'extra_domains = ["Example.ORG"]\n')
    assert cfg.domains == ("example.com", "example.org")
    assert HubConfig(db_path=tmp_path / "hub.db").domains == ()


def test_the_shipped_example_config_loads():
    cfg = load_config(EXAMPLE)
    assert cfg.domain == "example.com" and cfg.timezone == "UTC"
    assert cfg.domains == ("example.com",)
    assert cfg.api_url == "https://hub-api.example.com"
    assert cfg.web_origin == "https://hub.example.com"
    assert not cfg.assistant and cfg.anthropic_api_key == ""


def test_a_config_without_a_db_path_is_refused(tmp_path):
    (tmp_path / "hub.toml").write_text(SITE)
    with pytest.raises(ValueError, match="missing hub config key: db_path"):
        load_config(tmp_path / "hub.toml")


@pytest.mark.parametrize("host", ["0.0.0.0", "10.128.0.2", "::", "hub-api.example.com", ""])
def test_the_api_listener_must_stay_on_loopback_unless_dev(tmp_path, host):
    with pytest.raises(ValueError, match="wrong value for hub config key: api_host"):
        _load(tmp_path, f'api_host = "{host}"\n')
    assert _load(tmp_path, f'api_host = "{host}"\n', dev=True).dev is True
    for loopback in ["127.0.0.1", "localhost", "::1"]:
        assert _load(tmp_path, f'api_host = "{loopback}"\n').api_host == loopback


LINEAR = '[linear]\napi_key = "lin_api_secret"\nteam = "ENG"\n'


def test_linear_mode_takes_a_checked_linear_table_and_never_shows_the_key(tmp_path):
    assert _load(tmp_path, "").record == "hub" and _load(tmp_path, "").linear is None
    cfg = _load(tmp_path, 'record = "hub+linear"\n' + LINEAR)
    assert (cfg.record, cfg.linear.team) == ("hub+linear", "ENG")
    earlier = 'record = "hub+linear"\n' + LINEAR + 'ticket_prefixes = ["ENG"]\n'  # ignored
    assert _load(tmp_path, earlier).linear == cfg.linear
    assert "lin_api_secret" not in repr(cfg)
    bad = [
        ('record = "linear"\n', "wrong value for hub config key: record"),
        ('record = "hub+linear"\n', "missing hub config key: linear"),
        (LINEAR.replace('team = "ENG"', 'team = "eng; x"'), "wrong value .*: linear.team"),
        (LINEAR.replace('api_key = "lin_api_secret"', 'api_key = ""'), "linear.api_key"),
        (LINEAR + 'state = "Done"\n', "unknown hub config key: linear.state"),
    ]
    for text, message in bad:
        with pytest.raises(ValueError, match=message) as err:
            _load(tmp_path, 'record = "hub+linear"\n' + text if "record" not in text else text)
        assert "lin_api_secret" not in str(err.value)


APP = '[linear]\nclient_id = "onthat-app"\nclient_secret = "app_secret"\nteam = "ENG"\n'


def test_linear_signs_in_as_the_onthat_app_and_then_takes_no_key(tmp_path):
    cfg = _load(tmp_path, 'record = "hub+linear"\n' + APP)
    assert (cfg.linear.client_id, cfg.linear.client_secret, cfg.linear.api_key) == (
        "onthat-app", "app_secret", ""
    )  # fmt: skip
    assert "app_secret" not in repr(cfg)
    bad = [
        (APP.replace('client_secret = "app_secret"\n', ""), "missing .*: linear.client_secret"),
        (APP.replace('client_id = "onthat-app"\n', ""), "missing .*: linear.client_id"),
        (APP.replace('"app_secret"', '" "'), "wrong value .*: linear.client_secret"),
        (APP + 'api_key = "lin_api_secret"\n', "linear.api_key goes with no client_id"),
    ]
    for text, message in bad:
        with pytest.raises(ValueError, match=message) as err:
            _load(tmp_path, 'record = "hub+linear"\n' + text)
        assert "app_secret" not in str(err.value) and "lin_api_secret" not in str(err.value)


def test_also_ask_names_a_read_only_tool_and_its_install_page_or_is_off(tmp_path):
    assert _load(tmp_path, "").also_ask is None
    cfg = _load(tmp_path, ATLAS + 'install_url = "https://example.com/atlas"\n')
    assert cfg.also_ask == AlsoAsk(
        "Atlas", "atlas", ("who_is_on", "search"), "https://example.com/atlas"
    )
    assert _load(tmp_path, ATLAS).also_ask.install_url == ""


def test_tickets_need_the_onthat_app_and_a_true_or_false(tmp_path):
    on = 'record = "hub+linear"\n' + APP + "tickets = true\n"
    assert _load(tmp_path, on).linear.tickets is True
    assert _load(tmp_path, 'record = "hub+linear"\n' + APP).linear.tickets is False
    assert _load(tmp_path, 'record = "hub+linear"\n' + LINEAR).linear.tickets is False
    with pytest.raises(ValueError, match="linear.tickets"):
        _load(tmp_path, 'record = "hub+linear"\n' + LINEAR + "tickets = true\n")
    with pytest.raises(ValueError, match="wrong value .*: linear.tickets"):
        _load(tmp_path, 'record = "hub+linear"\n' + APP + 'tickets = "yes"\n')
