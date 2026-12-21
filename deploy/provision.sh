#!/usr/bin/env bash
# Provision the Onthat hub VM (Debian 12, made by gcp-create-infra.sh). Run ON the VM as root.
# Re-running is safe: it re-applies the Caddyfile, the systemd units and the journald limit,
# and leaves the code, /etc/onthat/site.env and /etc/onthat/hub.toml alone (deploy.sh moves the
# code, behind its test gate).
#
# The site's settings (host names, bucket, team domain, repo) live in /etc/onthat/site.env. The
# first run writes it from ONTHAT_ variables passed in the environment (deploy/GOOGLE-CLOUD.md):
#   sudo env ONTHAT_API_HOST=… ONTHAT_WEB_HOST=… ONTHAT_TEAM_DOMAIN=… ONTHAT_BUCKET=… \
#     ONTHAT_REPO_URL=… bash provision.sh
# Later runs read it and ignore the environment: to change a value, edit the file.
#
# Installs uv (with its own Python 3.12: Debian 12 ships 3.11 and onthat needs >= 3.12), Caddy,
# sqlite3, gcloud and the claude CLI (native installer, as user onthat), clones the repo to
# /opt/onthat through a read-only deploy key, and starts onthat-hub and the backup timer. No
# Ops Agent: logs stay in journald (7 days). The owner's manual steps are in deploy/GOOGLE-CLOUD.md.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }

# Only ONTHAT_ names are read (see gcp-create-infra.sh for why).
BRANCH="${ONTHAT_BRANCH:-main}"
APP=/opt/onthat
U=onthat
HOME_DIR=/home/onthat
# `as_onthat CMD…` runs CMD as user onthat with onthat' HOME. cd / first: onthat may not be able
# to read the directory root was started in, and git and uv both look at it.
cd /
as_onthat() { sudo -u "$U" -H "$@"; }
# ver_ge A B: version A >= version B.
ver_ge() { [[ "$(printf '%s\n%s\n' "$2" "$1" | sort -V | head -n1)" == "$2" ]]; }
export DEBIAN_FRONTEND=noninteractive

# >>> site functions (tests/test_deploy_files.py runs this block on its own)
SITE_FILE=/etc/onthat/site.env
# What the VM needs: Caddy's site address, the hub's addresses and team domain for a new
# hub.toml, the backup bucket and the repo to clone. ONTHAT_TIMEZONE (UTC when unset) and
# ONTHAT_EXTRA_DOMAINS (comma-separated, none when unset) are optional.
SITE_KEYS="ONTHAT_API_HOST ONTHAT_WEB_HOST ONTHAT_TEAM_DOMAIN ONTHAT_BUCKET ONTHAT_REPO_URL"
SITE_OPTIONAL="ONTHAT_TIMEZONE ONTHAT_EXTRA_DOMAINS"
# A value is one plain word: systemd, Caddy and sed read the file, so no quotes, spaces, `&`,
# `|` or shell metacharacters. ONTHAT_EXTRA_DOMAINS alone is a list: domains joined by commas.
site_value_ok() { [[ "$1" =~ ^[A-Za-z0-9@:/._+=~%-]+$ ]]; }
site_key_ok() {  # site_key_ok KEY VALUE
  if [[ "$1" == ONTHAT_EXTRA_DOMAINS ]]; then
    [[ "$2" =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+(,[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+)*$ ]]
  else
    site_value_ok "$2"
  fi
}
# write_site_env FILE: the first time, FILE (root:onthat 640) from the SITE_KEYS in the
# environment; an existing FILE is kept as it is.
write_site_env() {
  local file="$1" key missing="" bad="" body=""
  if [[ -f "$file" ]]; then
    echo "  (kept ${file}; to change a value, edit it there)"
    return 0
  fi
  for key in $SITE_KEYS $SITE_OPTIONAL; do
    if [[ -z "${!key:-}" ]]; then
      [[ " $SITE_OPTIONAL " == *" $key "* ]] || missing="${missing} ${key}"
    elif ! site_key_ok "$key" "${!key}"; then
      bad="${bad} ${key}"
    else
      body="${body}${key}=${!key}"$'\n'
    fi
  done
  if [[ -n "$missing" ]]; then
    echo "✖ ${file} does not exist yet: pass these in the environment:${missing}" >&2
    echo "  (sudo env ONTHAT_…=… bash provision.sh; see deploy/GOOGLE-CLOUD.md)" >&2
    return 1
  fi
  if [[ -n "$bad" ]]; then
    echo "✖ not a plain value:${bad}" >&2
    return 1
  fi
  (
    umask 077
    printf '# Onthat site settings, written once by provision.sh: edit them here.\n%s' "$body" >"$file"
  )
  chown "root:${U}" "$file"
  chmod 640 "$file"
}
# read_site_env FILE: sets each SITE_KEYS/SITE_OPTIONAL key that FILE names (KEY=value lines).
read_site_env() {
  local key val
  while IFS='=' read -r key val || [[ -n "$key" ]]; do  # a last line without a newline too
    case " $SITE_KEYS $SITE_OPTIONAL " in *" $key "*) ;; *) continue ;; esac
    site_key_ok "$key" "$val" || { echo "✖ $1: $key is not a plain value" >&2; return 1; }
    printf -v "$key" '%s' "$val"
  done <"$1"
}
# render_hub_toml EXAMPLE OUT: the example config with this site's addresses, domains and
# timezone (values already checked by site_key_ok, so sed takes them as they are).
render_hub_toml() {
  local extra=""
  [[ -z "${ONTHAT_EXTRA_DOMAINS:-}" ]] || extra="\"${ONTHAT_EXTRA_DOMAINS//,/\", \"}\""
  sed -e "s|^api_url = .*|api_url = \"https://${ONTHAT_API_HOST}\"|" \
    -e "s|^web_origin = .*|web_origin = \"https://${ONTHAT_WEB_HOST}\"|" \
    -e "s|^domain = .*|domain = \"${ONTHAT_TEAM_DOMAIN}\"|" \
    -e "s|^extra_domains = .*|extra_domains = [${extra}]|" \
    -e "s|^timezone = .*|timezone = \"${ONTHAT_TIMEZONE:-UTC}\"|" \
    "$1" >"$2"
}
# <<< site functions

echo "» base packages…"
apt-get update -y
# sqlite3 comes from apt: the backup unit runs /usr/bin/sqlite3, and VACUUM INTO needs >= 3.27.
apt-get install -y curl git sqlite3 openssh-client ca-certificates gnupg \
  debian-keyring debian-archive-keyring apt-transport-https
sqlite_ver="$(sqlite3 --version | cut -d' ' -f1)"
ver_ge "$sqlite_ver" 3.27 || { echo "✖ sqlite3 $sqlite_ver is older than 3.27 (VACUUM INTO)." >&2; exit 1; }

echo "» user ${U}, ${APP}, /var/lib/onthat…"
id "$U" >/dev/null 2>&1 \
  || useradd --system --create-home --home-dir "$HOME_DIR" --shell /bin/bash "$U"
# The home holds the assistant account's Claude login (~/.claude*) and the uv Python.
chmod 700 "$HOME_DIR"
install -d -o "$U" -g "$U" -m 755 "$APP"
install -d -o "$U" -g "$U" -m 700 /var/lib/onthat /var/lib/onthat/assistant

echo "» ${SITE_FILE} (written once from the environment, then kept)…"
install -d -o root -g "$U" -m 750 /etc/onthat
write_site_env "$SITE_FILE"
read_site_env "$SITE_FILE"
for key in $SITE_KEYS; do
  [[ -n "${!key:-}" ]] || { echo "✖ ${SITE_FILE} has no ${key}: add it there." >&2; exit 1; }
done
REPO_URL="$ONTHAT_REPO_URL"

echo "» uv (system-wide, /usr/local/bin) and a uv-managed Python 3.12…"
command -v uv >/dev/null \
  || curl -LsSf https://astral.sh/uv/install.sh \
     | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
command -v uv >/dev/null || { echo "✖ uv did not install." >&2; exit 1; }
as_onthat uv python install 3.12

echo "» deploy key…"
KEY="$HOME_DIR/.ssh/id_ed25519"
as_onthat install -d -m 700 "$HOME_DIR/.ssh"
[[ -f "$KEY" ]] || as_onthat ssh-keygen -q -t ed25519 -N "" -C "onthat-hub deploy key" -f "$KEY"
# GitHub's published host key (docs.github.com: "GitHub's SSH key fingerprints"), pinned
# instead of trusting whatever answers the first connection.
GITHUB_HOST_KEY="github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
grep -qxF "$GITHUB_HOST_KEY" "$HOME_DIR/.ssh/known_hosts" 2>/dev/null \
  || echo "$GITHUB_HOST_KEY" | as_onthat tee -a "$HOME_DIR/.ssh/known_hosts" >/dev/null

echo "» clone ${REPO_URL} → ${APP}…"
if [[ ! -d "$APP/.git" ]]; then
  if ! as_onthat git clone --branch "$BRANCH" "$REPO_URL" "$APP"; then
    cat <<MSG

✖ cannot clone ${REPO_URL}. Add this public key as a READ-ONLY deploy key
  (the repo's Settings → Deploy keys on GitHub), then re-run this script:

$(cat "$KEY.pub")
MSG
    exit 1
  fi
  # deploy.sh's "last healthy release" starts as what provisioning cloned, so a first deploy
  # cut short is not mistaken for "nothing to deploy". Fresh clone only: a re-run must not
  # bless a commit that an interrupted deploy left untested.
  as_onthat git -C "$APP" update-ref refs/onthat/deployed HEAD
fi

echo "» Python env (Python 3.12, the hub extra)…"
as_onthat bash -c "cd $APP && uv sync --frozen --extra hub --python 3.12"

echo "» Caddy…"
if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y
  apt-get install -y caddy
fi
# Caddy >= 2.11.1 has the path-matcher fixes (CVE-2026-27587/8) the /v1/* rule relies on.
ver="$(caddy version | grep -oE 'v?[0-9]+\.[0-9]+\.[0-9]+' | head -n1 | tr -d v)"
[[ -n "$ver" ]] || { echo "✖ cannot read the Caddy version." >&2; exit 1; }
ver_ge "$ver" 2.11.1 || { echo "✖ Caddy $ver is older than 2.11.1: upgrade it first." >&2; exit 1; }
# The Caddyfile's site address is {$ONTHAT_API_HOST}: this drop-in gives the caddy unit (its
# run and its reload) the site settings. A new or changed drop-in needs a restart, not a reload.
DROPIN=/etc/systemd/system/caddy.service.d/onthat.conf
dropin="$(printf '[Service]\nEnvironmentFile=%s\n' "$SITE_FILE")"
caddy_action=reload-or-restart
if [[ "$(cat "$DROPIN" 2>/dev/null)" != "$dropin" ]]; then
  install -d /etc/systemd/system/caddy.service.d
  printf '%s\n' "$dropin" >"$DROPIN"
  caddy_action=restart
fi
systemctl daemon-reload
# Validate the repo's file first, so a bad Caddyfile never replaces the one that is serving.
ONTHAT_API_HOST="$ONTHAT_API_HOST" caddy validate --config "$APP/deploy/Caddyfile" --adapter caddyfile
install -D -m 644 "$APP/deploy/Caddyfile" /etc/caddy/Caddyfile
systemctl enable caddy
systemctl "$caddy_action" caddy

echo "» gcloud (apt, /usr/bin: the backup unit's PATH has no /snap/bin)…"
if [[ ! -x /usr/bin/gcloud ]]; then
  curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \
    | gpg --dearmor --yes -o /usr/share/keyrings/cloud.google.gpg
  echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \
    > /etc/apt/sources.list.d/google-cloud-sdk.list
  apt-get update -y
  apt-get install -y google-cloud-cli
fi
[[ -x /usr/bin/gcloud ]] || { echo "✖ /usr/bin/gcloud is missing." >&2; exit 1; }

echo "» claude CLI (native installer, as ${U})…"
[[ -x "$HOME_DIR/.local/bin/claude" ]] \
  || as_onthat bash -c 'curl -fsSL https://claude.ai/install.sh | bash'
# `curl | bash` hides a failed download, so look for the binary itself.
[[ -x "$HOME_DIR/.local/bin/claude" ]] || { echo "✖ the claude CLI did not install." >&2; exit 1; }

echo "» /etc/onthat/hub.toml (written once from the example and ${SITE_FILE}, then kept)…"
if [[ ! -f /etc/onthat/hub.toml ]]; then
  render_hub_toml "$APP/deploy/hub.toml.example" /etc/onthat/hub.toml.new
  install -o root -g "$U" -m 640 /etc/onthat/hub.toml.new /etc/onthat/hub.toml
  rm -f /etc/onthat/hub.toml.new
fi

echo "» journald keeps 7 days…"
install -d /etc/systemd/journald.conf.d
printf '[Journal]\nStorage=persistent\nMaxRetentionSec=7day\nSystemMaxUse=500M\n' \
  > /etc/systemd/journald.conf.d/onthat.conf
systemctl restart systemd-journald

echo "» systemd units…"
for UNIT in onthat-hub.service onthat-backup.service onthat-backup.timer; do
  install -m 644 "$APP/deploy/$UNIT" "/etc/systemd/system/$UNIT"
done
# After the venv exists: verify checks that ExecStart's /opt/onthat/.venv/bin/onthat does.
systemd-analyze verify /etc/systemd/system/onthat-hub.service \
  /etc/systemd/system/onthat-backup.service /etc/systemd/system/onthat-backup.timer
systemctl daemon-reload
systemctl enable --now onthat-backup.timer
systemctl enable onthat-hub
# After a crash loop the unit sits in start-limit-hit and refuses `restart`.
systemctl reset-failed onthat-hub
systemctl restart onthat-hub

cat <<MSG

✓ provisioned. onthat-hub: $(systemctl is-active onthat-hub), caddy: $(systemctl is-active caddy)
Manual steps left (deploy/GOOGLE-CLOUD.md):
  1) sudo nano /etc/onthat/hub.toml     # iap_audience, admins; then:
     sudo systemctl restart onthat-hub
  2) For Ask and Overlaps (optional): assistant = true and anthropic_api_key in hub.toml.
MSG
