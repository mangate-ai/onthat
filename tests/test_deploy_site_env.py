"""The laptop-side deploy scripts read the site's settings from a site.env file.

Each script runs here against a fake `gcloud` that only logs its arguments, so nothing is
created anywhere; what matters is which settings reach gcloud and what a missing one says.
"""

import os
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
SITE = {
    "ONTHAT_PROJECT": "your-gcp-project",
    "ONTHAT_REGION": "us-central1",
    "ONTHAT_ZONE": "us-central1-a",
    "ONTHAT_VM": "onthat",
    "ONTHAT_API_HOST": "hub-api.example.com",
    "ONTHAT_WEB_HOST": "hub.example.com",
    "ONTHAT_BUCKET": "your-gcp-project-onthat-backups",
    "ONTHAT_TEAM_DOMAIN": "example.com",
    "ONTHAT_REPO_URL": "git@github.com:mangate-ai/onthat.git",
}
REQUIRED = {
    "gcp-create-infra.sh": [
        "ONTHAT_PROJECT",
        "ONTHAT_REGION",
        "ONTHAT_ZONE",
        "ONTHAT_VM",
        "ONTHAT_API_HOST",
        "ONTHAT_WEB_HOST",
        "ONTHAT_BUCKET",
    ],
    "gcp-create-web-lb.sh": [
        "ONTHAT_PROJECT",
        "ONTHAT_ZONE",
        "ONTHAT_VM",
        "ONTHAT_WEB_HOST",
        "ONTHAT_TEAM_DOMAIN",
    ],
    "deploy.sh": ["ONTHAT_PROJECT", "ONTHAT_ZONE", "ONTHAT_VM"],
}


def _site_file(path: Path, values: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# a comment\n\n" + "".join(f"{k}={v}\n" for k, v in values.items()))
    return path


def _run(tmp_path: Path, script: str, *, site: dict | None = SITE, env: dict | None = None):
    """Runs a deploy script with a logging fake gcloud; returns the result and gcloud's calls."""
    bin_dir, log = tmp_path / "bin", tmp_path / "gcloud.log"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "gcloud"
    # A plain `describe` fails, so each create runs; a `describe --format` answers empty.
    fake.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" | head -n 1 >> "{log}"\n'
        'case "$*" in *describe*--format*) exit 0 ;; *describe*) exit 1 ;; esac\n'
    )
    fake.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    full_env = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", "HOME": str(home)}
    if site is not None:
        full_env["ONTHAT_SITE_ENV"] = str(_site_file(tmp_path / "site.env", site))
    result = subprocess.run(
        ["bash", str(DEPLOY / script)],
        env=full_env | (env or {}),
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


@pytest.mark.parametrize("script", sorted(REQUIRED))
def test_each_script_takes_the_project_from_the_site_file(tmp_path, script):
    result, calls = _run(tmp_path, script)
    assert result.returncode == 0, result.stderr
    assert calls and all("your-gcp-project" in call for call in calls)


@pytest.mark.parametrize("script", sorted(REQUIRED))
def test_a_missing_setting_is_named_and_nothing_runs(tmp_path, script):
    result, calls = _run(tmp_path, script, site={})
    assert result.returncode == 1 and calls == []
    assert f"missing site setting(s): {' '.join(REQUIRED[script])}" in result.stderr
    assert str(tmp_path / "site.env") in result.stderr and "site.env.example" in result.stderr
    for key in REQUIRED[script]:
        result, calls = _run(tmp_path, script, site={k: v for k, v in SITE.items() if k != key})
        assert result.returncode == 1 and calls == []
        assert f"missing site setting(s): {key}\n" in result.stderr


def test_without_onthat_site_env_the_file_in_the_home_config_is_read(tmp_path):
    _site_file(tmp_path / "home" / ".config" / "onthat" / "site.env", SITE)
    result, calls = _run(tmp_path, "deploy.sh", site=None)
    assert result.returncode == 0, result.stderr
    assert calls == ["compute ssh onthat --zone us-central1-a --project your-gcp-project "
                     "--tunnel-through-iap --ssh-key-expire-after=30m --quiet "
                     "--command set -euo pipefail"]  # fmt: skip


def test_without_any_site_file_the_environment_alone_will_do(tmp_path):
    result, calls = _run(tmp_path, "deploy.sh", site=None, env=SITE)
    assert result.returncode == 0, result.stderr
    assert "--project your-gcp-project" in calls[0]


def test_a_setting_in_the_environment_wins_over_the_file(tmp_path):
    result, calls = _run(tmp_path, "deploy.sh", env={"ONTHAT_ZONE": "europe-west1-b"})
    assert result.returncode == 0, result.stderr
    assert "--zone europe-west1-b --project your-gcp-project" in calls[0]


def test_infra_stamps_its_notice_from_the_web_host(tmp_path):
    result, calls = _run(tmp_path, "gcp-create-infra.sh")
    assert result.returncode == 0, result.stderr
    desc = (
        "--description=DO NOT DELETE — hub.example.com, owned by the Onthat hub (team hub VM "
        "onthat; recreate with deploy/gcp-create-infra.sh)."
    )
    assert any(call.endswith(desc) for call in calls if "instances create onthat" in call)
    [labels] = [call for call in calls if "--update-labels" in call]
    assert "gs://your-gcp-project-onthat-backups " in labels
    assert labels.endswith("--update-labels=do-not-delete=hub-example-com,owner=onthat-hub")
    assert "hub-api.example.com -> " in result.stdout


def test_the_web_lb_serves_the_web_host_to_the_team_domain(tmp_path):
    result, calls = _run(tmp_path, "gcp-create-web-lb.sh")
    assert result.returncode == 0, result.stderr
    assert any("--domains=hub.example.com " in call for call in calls)
    assert any("--member=domain:example.com " in call for call in calls)
    assert not any("--member=domain:example.org " in call for call in calls)
    assert any(
        call.startswith("--project=your-gcp-project compute instance-groups") for call in calls
    )


def test_the_web_lb_lets_extra_team_domains_through_iap(tmp_path):
    site = SITE | {"ONTHAT_EXTRA_DOMAINS": "example.org,example.net"}
    result, calls = _run(tmp_path, "gcp-create-web-lb.sh", site=site)
    assert result.returncode == 0, result.stderr
    for d in ("example.com", "example.org", "example.net"):
        assert any(f"--member=domain:{d} " in call for call in calls), d


def test_the_web_lb_refuses_a_bad_extra_domain_before_creating_anything(tmp_path):
    site = SITE | {"ONTHAT_EXTRA_DOMAINS": "example.org,,example.net"}
    result, calls = _run(tmp_path, "gcp-create-web-lb.sh", site=site)
    assert result.returncode != 0 and "not a domain" in result.stderr
    assert calls == []
