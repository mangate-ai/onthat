import os
import re
import subprocess
from pathlib import Path

import pytest

from onthat.guard import AUTH_STATUS_TIMEOUT_S
from onthat.hub.assistant import ASK_DEADLINE_S
from onthat.hub.config import load_config
from onthat.hub.serve import GRACEFUL_SHUTDOWN_S

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
SITE = "/etc/onthat/site.env"
VM_SITE = {
    "ONTHAT_API_HOST": "hub-api.example.com",
    "ONTHAT_WEB_HOST": "hub.example.com",
    "ONTHAT_TEAM_DOMAIN": "example.com",
    "ONTHAT_BUCKET": "your-gcp-project-onthat-backups",
    "ONTHAT_REPO_URL": "git@github.com:mangate-ai/onthat.git",
}


def _lines(name):
    lines = (DEPLOY / name).read_text().replace("\\\n", " ").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]


def _in_order(text, *needles):
    at = 0
    for needle in needles:
        at = text.index(needle, at) + len(needle)


def test_caddy_proxies_only_v1_with_the_stamp_and_404s_the_rest():
    lines = _lines("Caddyfile")
    heads = [ln for ln in lines if ln.split()[0] in {"handle", "reverse_proxy"}]
    assert heads == ["handle /v1/* {", "reverse_proxy 127.0.0.1:8787 {", "handle {"]
    _in_order("\n".join(lines), "reverse_proxy", "header_up X-Via-Caddy 1", "handle {\nrespond 404")
    assert not {ln.split()[0] for ln in lines} & {"log", "handle_path", "route", "file_server"}


def test_web_pages_sit_behind_iap_for_the_team_domain_and_rules_target_the_vm():
    lines = _lines("gcp-create-web-lb.sh") + _lines("gcp-create-infra.sh")
    assert any(ln.startswith('DOMAIN="$ONTHAT_TEAM_DOMAIN"') for ln in lines)
    assert any("backend-services update" in ln and "--iap=enabled" in ln for ln in lines)
    iap = next(ln for ln in lines if "iap web add-iam-policy-binding" in ln)
    assert '--service=onthat-bes --member="domain:${d}"' in iap
    rules = [ln for ln in lines if "firewall-rules create" in ln]
    assert len(rules) == 4 and all('--target-tags="$TAG"' in ln for ln in rules)
    deny = next(ln for ln in rules if "onthat-deny-public-ssh" in ln)
    assert "--action=DENY --rules=tcp:22" in deny and "--source-ranges=0.0.0.0/0" in deny


def test_an_asks_deadline_fits_the_load_balancers_backend_timeout():
    text = "\n".join(_lines("gcp-create-web-lb.sh"))
    timeouts = {int(t) for t in re.findall(r"--timeout=(\d+)s", text)}
    assert len(timeouts) == 1 and ASK_DEADLINE_S <= timeouts.pop() - 5  # wait + guard + call


def test_hub_service_runs_as_onthat_restarts_and_outwaits_the_graceful_shutdown():
    lines = _lines("onthat-hub.service")
    assert {"User=onthat", "Restart=always", "StartLimitBurst=5"} <= set(lines)
    timeout = next(int(ln.partition("=")[2]) for ln in lines if ln.startswith("TimeoutStopSec="))
    assert timeout >= GRACEFUL_SHUTDOWN_S + AUTH_STATUS_TIMEOUT_S  # + a login check's run


def test_deploy_restarts_only_after_the_tests_and_rolls_back_when_unhealthy():
    text = "\n".join(_lines("deploy.sh"))
    assert text.count("systemctl restart onthat-hub") == 2 and "|| true" not in text
    _in_order(
        text,
        'if ! as_onthat "uv sync --frozen --extra hub --python 3.12 && uv run --frozen',
        '--python 3.12 pytest -q"; then',
        'reset --hard "$before"',
        "exit 1",
        '"http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then return 0; fi',
        "sleep 1\ndone\nreturn 1\n}",
        "systemctl restart onthat-hub || ! healthy; then",
        'reset --hard "$before"',
        "systemctl restart onthat-hub && healthy",
        "exit 1",
        'echo "deployed ',
    )


def test_backup_vacuums_uploads_under_a_new_name_and_always_deletes_the_copy():
    lines = _lines("onthat-backup.service") + _lines("onthat-backup.timer")
    assert {
        "TimeoutStartSec=30min",
        "ExecStopPost=/usr/bin/rm -f /var/lib/onthat/backup.db",
        "OnCalendar=*-*-* 03:30:00 UTC",
    } <= set(lines)
    vacuum, upload = [ln for ln in lines if ln.startswith("ExecStart=")]
    assert re.fullmatch(r"ExecStart=/usr/bin/sqlite3 .*\"VACUUM INTO '\S+/backup.db'\"", vacuum)
    # $$ is systemd's escape for $: bash expands the bucket, and refuses an empty one.
    bucket = re.escape('"gs://$${ONTHAT_BUCKET:?}/hub-$$(date -u')
    assert re.search(r"gcloud storage cp \S+backup.db " + bucket, upload)
    assert f"EnvironmentFile={SITE}" in lines


def test_caddy_serves_the_api_host_named_in_the_site_env():
    assert _lines("Caddyfile")[0] == "{$ONTHAT_API_HOST} {"
    text = (DEPLOY / "provision.sh").read_text()
    # caddy gets the file through a drop-in, and validates the Caddyfile with the same value
    _in_order(
        text,
        "caddy.service.d/onthat.conf",
        "EnvironmentFile=%s",
        '"$SITE_FILE"',
        "systemctl daemon-reload",
        'ONTHAT_API_HOST="$ONTHAT_API_HOST" caddy validate',
        "install -D -m 644",
    )


def _site_functions(tmp_path: Path, script: str, env: dict[str, str] | None = None):
    """Runs provision.sh's site functions alone (chown is a no-op: the test is not root)."""
    text = (DEPLOY / "provision.sh").read_text()
    block = text[text.index("# >>> site functions") : text.index("# <<< site functions")]
    (tmp_path / "functions.sh").write_text(block)
    prelude = f'set -euo pipefail\nU=onthat\nchown() {{ :; }}\n. "{tmp_path}/functions.sh"\n'
    return subprocess.run(
        ["bash", "-c", prelude + script],
        env={"PATH": os.environ["PATH"]} | (env or {}),
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_provision_writes_the_site_env_once_from_the_environment(tmp_path):
    site = tmp_path / "site.env"
    r = _site_functions(tmp_path, f'write_site_env "{site}"', VM_SITE | {"ONTHAT_PROJECT": "p"})
    assert r.returncode == 0, r.stderr
    assert oct(site.stat().st_mode & 0o777) == "0o640"
    lines = [ln for ln in site.read_text().splitlines() if not ln.startswith("#")]
    assert lines == [f"{k}={v}" for k, v in VM_SITE.items()]  # the VM's keys, nothing else
    before = site.read_text()
    again = VM_SITE | {"ONTHAT_BUCKET": "other-bucket"}
    r = _site_functions(tmp_path, f'write_site_env "{site}"', again)
    assert r.returncode == 0 and "kept" in r.stdout and site.read_text() == before
    r = _site_functions(tmp_path, f'read_site_env "{site}"; echo "$ONTHAT_BUCKET"', again)
    assert r.stdout.splitlines()[-1] == "your-gcp-project-onthat-backups"  # the file wins


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "pass these in the environment: " + " ".join(VM_SITE)),
        (VM_SITE | {"ONTHAT_BUCKET": ""}, "pass these in the environment: ONTHAT_BUCKET\n"),
        (VM_SITE | {"ONTHAT_API_HOST": "x.com; rm -rf /"}, "not a plain value: ONTHAT_API_HOST\n"),
        (VM_SITE | {"ONTHAT_TIMEZONE": 'UTC"'}, "not a plain value: ONTHAT_TIMEZONE\n"),
    ],
)
def test_provision_refuses_a_missing_or_unsafe_site_value(tmp_path, env, message):
    site = tmp_path / "site.env"
    r = _site_functions(tmp_path, f'write_site_env "{site}"', env)
    assert r.returncode == 1 and message in r.stderr and not site.exists()


def test_a_new_hub_toml_takes_the_site_values(tmp_path):
    out = tmp_path / "hub.toml"
    script = f'render_hub_toml "{DEPLOY / "hub.toml.example"}" "{out}"'
    r = _site_functions(tmp_path, script, VM_SITE | {"ONTHAT_WEB_HOST": "onthat.example.org"})
    assert r.returncode == 0, r.stderr
    cfg = load_config(out)
    assert (cfg.api_url, cfg.web_origin) == (
        "https://hub-api.example.com",
        "https://onthat.example.org",
    )
    assert (cfg.domain, cfg.timezone) == ("example.com", "UTC")
    zoned = VM_SITE | {"ONTHAT_TIMEZONE": "Europe/Paris"}
    assert _site_functions(tmp_path, script, zoned).returncode == 0
    assert load_config(out).timezone == "Europe/Paris"
    two = VM_SITE | {"ONTHAT_EXTRA_DOMAINS": "example.org,Example.net"}
    assert _site_functions(tmp_path, script, two).returncode == 0
    assert load_config(out).domains == ("example.com", "example.org", "example.net")


def test_provision_keeps_an_existing_site_env_and_hub_toml():
    text = (DEPLOY / "provision.sh").read_text()
    _in_order(
        text,
        'install -d -o root -g "$U" -m 750 /etc/onthat',
        'write_site_env "$SITE_FILE"',
        'read_site_env "$SITE_FILE"',
        'REPO_URL="$ONTHAT_REPO_URL"',
        "git clone",
        "if [[ ! -f /etc/onthat/hub.toml ]]; then",
        'render_hub_toml "$APP/deploy/hub.toml.example" /etc/onthat/hub.toml.new',
        'install -o root -g "$U" -m 640 /etc/onthat/hub.toml.new /etc/onthat/hub.toml',
    )
    assert "mangate-ai/onthat →" not in text


@pytest.mark.parametrize("value", ["example.org,,example.net", "example.org,", "a b.org", "x"])
def test_a_bad_extra_domain_list_is_refused_before_hub_toml_is_written(tmp_path, value):
    r = _site_functions(tmp_path, f'site_key_ok ONTHAT_EXTRA_DOMAINS "{value}"')
    assert r.returncode != 0
    ok = _site_functions(tmp_path, 'site_key_ok ONTHAT_EXTRA_DOMAINS "example.org,example.net"')
    assert ok.returncode == 0
    no_comma = _site_functions(tmp_path, 'site_key_ok ONTHAT_API_HOST "a.example.com,b.com"')
    assert no_comma.returncode != 0  # only the domain list may hold a comma
