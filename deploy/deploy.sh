#!/usr/bin/env bash
# Deploy the branch /opt/onthat tracks (main) to the Onthat hub VM: pull, `uv sync`, run the
# tests, restart onthat-hub. If the sync or the tests fail, roll the code and the venv back and
# leave the running hub alone. If the restarted hub then does not answer /healthz, roll back
# and restart the previous version. Run it from your laptop after merging to main. SSH is
# IAP-only (public :22 is denied), so it tunnels.
set -euo pipefail

# The site's settings come from your site.env (deploy/site-env.sh says where it is and how
# the environment overrides it); only the ONTHAT_ names are read (see gcp-create-infra.sh).
. "$(dirname "${BASH_SOURCE[0]}")/site-env.sh"
site_require ONTHAT_PROJECT ONTHAT_ZONE ONTHAT_VM
PROJECT="$ONTHAT_PROJECT"
ZONE="$ONTHAT_ZONE"
VM="$ONTHAT_VM"

# What runs on the VM, as the ssh user. Everything for the repo and the venv runs as user onthat
# (-H: with onthat' HOME, for its deploy key and uv cache). The tests run with ONTHAT_LIVE unset
# (sudo resets the environment), so tests/live skips itself. /healthz answers on the web port
# even before iap_audience is set.
remote=$(cat <<'REMOTE'
set -euo pipefail
cd /
APP=/opt/onthat; U=onthat
# One deploy at a time on the VM, whoever starts it (CI on a merge, or a laptop): two runs'
# reset --hard and uv sync would interleave and break the checkout or the venv. The lock is on
# the checkout directory itself, whose inode git never replaces; it is released when this
# shell exits, however it exits.
exec 9<"$APP"
if ! flock -w 900 9; then
  echo "another deploy has held the lock for 15 min: not deploying"; exit 1
fi
as_onthat() { sudo -u "$U" -H bash -c "cd $APP && $1"; }
# `before` is the last commit that deployed healthy (refs/onthat/deployed), HEAD on the first
# deploy. HEAD alone would not do: it moves to the new commit before the tests run, so a run
# cut short (a dropped tunnel, Ctrl-C) leaves it on a commit that never passed.
before=$(sudo -u "$U" -H git -C "$APP" rev-parse -q --verify refs/onthat/deployed || sudo -u "$U" -H git -C "$APP" rev-parse HEAD)
head_was=$(sudo -u "$U" -H git -C "$APP" rev-parse HEAD)
sudo -u "$U" -H git -C "$APP" fetch origin
sudo -u "$U" -H git -C "$APP" reset --hard '@{upstream}'
after=$(sudo -u "$U" -H git -C "$APP" rev-parse HEAD)
# What provision.sh installs from deploy/ (the units, the Caddyfile, itself) is applied by
# provision.sh, never by this script. The laptop-side scripts and docs under deploy/ need no
# provision run, so they are left out.
provisioned_changed() {
  ! sudo -u "$U" -H git -C "$APP" diff --quiet "$before" "$after" -- \
    deploy/Caddyfile 'deploy/*.service' 'deploy/*.timer' deploy/provision.sh
}
deploy_note() {  # $1: what to say when the release changes what provision.sh applies
  if provisioned_changed; then echo "$1"; fi
}
# Each file provision.sh installs as is that differs from its installed copy (or has none).
# It compares the files themselves, not a commit range, so the run stays red on every deploy
# and re-run until provision.sh has applied them. A change to provision.sh itself has no
# installed copy: it is flagged on the deploy that brings it.
unapplied() {
  local f
  for f in "$APP"/deploy/*.service "$APP"/deploy/*.timer; do
    sudo cmp -s "$f" "/etc/systemd/system/${f##*/}" || echo "deploy/${f##*/}"
  done
  sudo cmp -s "$APP/deploy/Caddyfile" /etc/caddy/Caddyfile || echo "deploy/Caddyfile"
  if ! sudo -u "$U" -H git -C "$APP" diff --quiet "$before" "$after" -- deploy/provision.sh; then
    echo "deploy/provision.sh"
  fi
}
not_provisioned() {  # $1: what was deployed; exit 3 (red) when provision.sh has work to apply
  local stale
  stale=$(unapplied)
  if [ -n "$stale" ]; then
    echo "$1, BUT provision.sh has not applied:" $stale
    echo "apply it with  sudo bash $APP/deploy/provision.sh  on the VM"
    exit 3
  fi
}
# Nothing to deploy only when the checkout, the last healthy deploy and upstream all agree.
if [ "$before" = "$after" ] && [ "$head_was" = "$after" ]; then
  not_provisioned "already at ${after:0:7}"
  echo "already at ${after:0:7}, nothing to deploy"; exit 0
fi
if ! as_onthat "uv sync --frozen --extra hub --python 3.12 && uv run --frozen --extra hub --python 3.12 pytest -q"; then
  echo "sync or tests FAILED on ${after:0:7}: rolling back to ${before:0:7}, not restarting"
  sudo -u "$U" -H git -C "$APP" reset --hard "$before"
  # In a condition, so a failing resync is reported here instead of ending the run unexplained.
  if ! as_onthat "uv sync --frozen --extra hub --python 3.12"; then
    echo "resync to ${before:0:7} FAILED (the venv may not match it): the running hub was left alone; fix the venv before it restarts"
  fi
  deploy_note "${after:0:7} also changes deploy/: provision.sh applies that, and this deploy did not"
  exit 1
fi
# The web port from the deployed config (web_port, 8788 by default), read with the venv's
# Python as user onthat (the file is root:onthat 640); 8788 if it cannot be read.
port=$(sudo -u "$U" -H "$APP/.venv/bin/python" -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb")).get("web_port", 8788))' /etc/onthat/hub.toml) || port=8788
healthy() {  # up to 30 s for the hub to answer
  for _ in $(seq 30); do
    if curl -fsS --max-time 2 "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 1
}
# The unit gives up after 5 starts in 300 s (StartLimitBurst), and then refuses `restart`:
# reset-failed before every restart. A refused restart counts as an unhealthy hub, so it
# takes the rollback, and the rollback's own restart never stops the script before it says
# what happened.
sudo systemctl reset-failed onthat-hub
if ! sudo systemctl restart onthat-hub || ! healthy; then
  echo "onthat-hub did not restart or does not answer on /healthz (30 s) on ${after:0:7}: rolling back to ${before:0:7}"
  sudo -u "$U" -H git -C "$APP" reset --hard "$before"
  if ! as_onthat "uv sync --frozen --extra hub --python 3.12"; then
    echo "resync to ${before:0:7} FAILED (the venv may not match it): restarting it anyway"
  fi
  sudo systemctl reset-failed onthat-hub
  if sudo systemctl restart onthat-hub && healthy; then
    echo "rolled back: onthat-hub answers again on ${before:0:7}"
  else
    echo "onthat-hub does not answer on ${before:0:7} either"
  fi
  echo "see: sudo journalctl -u onthat-hub -n 50   (the tests passed: look at the config first)"
  deploy_note "${after:0:7} also changes deploy/: provision.sh applies that, and this deploy did not"
  exit 1
fi
echo "deployed ${before:0:7} -> ${after:0:7}; onthat-hub is answering on /healthz"
sudo -u "$U" -H git -C "$APP" update-ref refs/onthat/deployed HEAD
# The code is live, but provision.sh (units, Caddyfile) has not run: exit non-zero so a CI
# deploy goes red instead of leaving the note in a log nobody reads.
not_provisioned "DEPLOYED ${after:0:7}"
REMOTE
)

echo "» deploying to ${VM} (${PROJECT}/${ZONE})…"
# The key gcloud adds to the account's OS Login profile expires: a CI runner starts with a new
# key every time, and keys that never expire would fill the profile's size limit after some
# dozens of deploys. --quiet: no prompt for a new key's passphrase.
gcloud compute ssh "$VM" --zone "$ZONE" --project "$PROJECT" --tunnel-through-iap \
  --ssh-key-expire-after=30m --quiet --command "$remote"
