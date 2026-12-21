# The hub with its web pages, on Google Cloud

The web pages show what the team shares in a browser: who is on what, by project, and the
lessons. They need Google Cloud, because Google's Identity-Aware Proxy (IAP) signs people in.
Without the pages, any Linux server will do: see [README.md](README.md).

![The Lessons page: what people learned, by project](../docs/images/lessons.jpg)

The hub runs on one small VM, `onthat`, that holds the database, serves the laptop API through
Caddy and the web pages behind an IAP load balancer. The scripts here create
**billable** resources: read each one, then run it yourself. Nothing runs them for you.

The examples below use `your-gcp-project`, `hub-api.example.com` (the laptop API),
`hub.example.com` (the web pages) and the team domain `example.com`: yours come from your
`site.env` (next section).

| File | What it is |
|---|---|
| `gcp-create-infra.sh` | Service account `onthat-vm`, static IP, VM, backup bucket, firewall |
| `gcp-create-web-lb.sh` | HTTPS load balancer + IAP for the web host; prints `iap_audience` |
| `provision.sh` | On the VM: user `onthat`, uv + Python 3.12, Caddy, sqlite3, gcloud, claude CLI, systemd units, journald |
| `deploy.sh` | From your laptop: pull, sync, test, restart (rolls back on failure) |
| `github-deploy.yml.example` | The same from GitHub Actions, on every push to your fork's `main` |
| `gcp-create-ci-deployer.sh` | Lets that workflow deploy: service account `onthat-deployer`, Workload Identity provider, OS Login SSH to the VM |
| `Caddyfile` | The API host (`{$ONTHAT_API_HOST}`): `/v1/*` to the hub, 404 for everything else |
| `onthat-hub.service` | The hub: `onthat hub serve --config /etc/onthat/hub.toml`, as user `onthat` |
| `onthat-backup.service`, `.timer` | Nightly `VACUUM INTO`, upload to the bucket, delete the copy |
| `hub.toml.example` | Copied once to `/etc/onthat/hub.toml`, with the site's values filled in |
| `site.env.example` | The site's settings: copy to `~/.config/onthat/site.env` and fill in |
| `site-env.sh` | Sourced by the laptop scripts: loads `site.env`, names any missing setting |

The VM image is Debian 12, whose Python is 3.11; Onthat needs 3.12 or newer, so `provision.sh`
and `deploy.sh` use a uv-managed 3.12.

## Your site's settings

Nothing site-specific is in the repo. The scripts read your project, host names, bucket and
team domain from a `site.env` file of `KEY=value` lines:

```bash
mkdir -p ~/.config/onthat
cp deploy/site.env.example ~/.config/onthat/site.env
chmod 600 ~/.config/onthat/site.env
$EDITOR ~/.config/onthat/site.env
```

| Key | What it is |
|---|---|
| `ONTHAT_PROJECT`, `ONTHAT_REGION`, `ONTHAT_ZONE` | Where the hub lives |
| `ONTHAT_VM` | The VM's name (`onthat`) |
| `ONTHAT_API_HOST` | The laptop API's name, e.g. `hub-api.example.com` (Caddy, A record to the VM) |
| `ONTHAT_WEB_HOST` | The web pages' name, e.g. `hub.example.com` (A record to the load balancer) |
| `ONTHAT_BUCKET` | The backup bucket, e.g. `your-gcp-project-onthat-backups` |
| `ONTHAT_TEAM_DOMAIN` | The team's Google Workspace domain: IAP and the hub let only its accounts in |
| `ONTHAT_REPO_URL` | What the VM clones: this repository or your fork |
| `ONTHAT_EXTRA_DOMAINS` | Optional: more Workspace domains the same team signs in with, comma-separated |
| `ONTHAT_TIMEZONE` | Optional: the team's timezone for a new `hub.toml` (UTC when unset) |

`gcp-create-infra.sh`, `gcp-create-web-lb.sh` and `deploy.sh` read
`${ONTHAT_SITE_ENV:-$HOME/.config/onthat/site.env}`; an `ONTHAT_` variable already in your
environment wins over the file, and a setting that is missing stops the script with its name.
To keep the file elsewhere (a private folder, say), make `~/.config/onthat/site.env` a symlink to
it or set `ONTHAT_SITE_ENV`.

On the VM, the same values live in `/etc/onthat/site.env` (root:onthat, 640): `provision.sh`
writes it the first time from the `ONTHAT_` variables you pass it, and keeps it after that.
Caddy reads `ONTHAT_API_HOST` from it (a systemd drop-in) and the backup reads `ONTHAT_BUCKET`.

For the commands below, load the file into your shell once:

```bash
set -a; . ~/.config/onthat/site.env; set +a
```

## Before you start (owner)

- `gcloud auth login` with an account that can create resources in your project.
- The `default` network exists in your project (`gcloud compute networks list --project
  "$ONTHAT_PROJECT"`). Every firewall rule here is made on it.
- Whoever manages your domain's DNS, for two A records (DNS-only, not proxied).
- For a private fork: admin access to it, to add a read-only deploy key.

## First deploy, in this order

1. **Infra.** From the repo root on your laptop:

   ```bash
   deploy/gcp-create-infra.sh
   ```

   It prints the VM's static IP. Add an A record pointing your API host to the VM's IP
   (DNS-only). If the run stops on a missing service account or a permission error right after
   creating it, that is IAM propagation: wait a minute and run it again. Re-running is safe.

2. **Web load balancer.**

   ```bash
   deploy/gcp-create-web-lb.sh
   ```

   It prints the LB's IP and an `iap_audience = "..."` line; keep that line for step 4. Add
   an A record pointing your web host to the load balancer's IP (DNS-only). The managed
   certificate provisions 15-60 minutes after the name resolves.

3. **Provision the VM.** Copy the script up and run it as root (SSH is IAP-only), passing it
   the settings the VM needs (with `site.env` loaded into your shell, as above):

   ```bash
   gcloud compute scp deploy/provision.sh "$ONTHAT_VM":/tmp/provision.sh \
     --zone "$ONTHAT_ZONE" --project "$ONTHAT_PROJECT" --tunnel-through-iap
   gcloud compute ssh "$ONTHAT_VM" --zone "$ONTHAT_ZONE" --project "$ONTHAT_PROJECT" \
     --tunnel-through-iap --command "sudo env ONTHAT_API_HOST=$ONTHAT_API_HOST \
       ONTHAT_WEB_HOST=$ONTHAT_WEB_HOST ONTHAT_TEAM_DOMAIN=$ONTHAT_TEAM_DOMAIN \
       ONTHAT_BUCKET=$ONTHAT_BUCKET ONTHAT_REPO_URL=$ONTHAT_REPO_URL \
       ONTHAT_TIMEZONE=${ONTHAT_TIMEZONE:-UTC} \
       ONTHAT_EXTRA_DOMAINS=${ONTHAT_EXTRA_DOMAINS:-} bash /tmp/provision.sh"
   ```

   It writes `/etc/onthat/site.env` and, from it, a first `/etc/onthat/hub.toml`, and finishes by
   starting `onthat-hub` and the backup timer. For a private fork, the first run stops at the
   clone and prints a public key: add it on GitHub as a **read-only** deploy key (the repo's
   Settings → Deploy keys), then run the same `ssh` command again.

4. **Hub config.** On the VM (`gcloud compute ssh onthat ... --tunnel-through-iap`):

   ```bash
   sudo nano /etc/onthat/hub.toml   # paste the iap_audience line; set admins = ["you@example.com"]
   sudo systemctl restart onthat-hub
   ```

   Until `iap_audience` is set, the web host serves only `/healthz`. With it, the hub refuses
   to start without `domain` and `web_origin`; `provision.sh` filled
   them in from `site.env`, so check them while you are there.

   **A second email domain.** Anyone who can sign in can make themselves a member with one
   click, so add a domain only if everyone who holds an address there belongs on the board.
   To add one to a running hub:
   - add `extra_domains = ["example.org"]` to `/etc/onthat/hub.toml` next to `domain`, above
     any `[section]` (a key below a section header belongs to that section, and the hub
     refuses to start), then `sudo systemctl restart onthat-hub`;
   - add `ONTHAT_EXTRA_DOMAINS=example.org` to your laptop's `site.env` and run
     `gcp-create-web-lb.sh` again, so IAP lets the domain through too. IAP here uses
     Google-managed sign-in: if the domain is a different Google organisation from the
     project's, its accounts may still be refused until the OAuth consent screen allows them;
   - add the same line to `/etc/onthat/site.env` on the VM, so a rebuilt `hub.toml` keeps it.

   To remove a domain, take it out of all three, remove its members on the Admin page (their
   laptops keep their tokens otherwise), and drop its IAP grant, which the script never
   removes: `gcloud iap web remove-iam-policy-binding --resource-type=backend-services
   --service=onthat-bes --member=domain:example.org --role=roles/iap.httpsResourceAccessor`.

5. **The assistant (optional).** Ask answers questions about the board, and Overlaps points out
   items that look like the same work. Both call Claude with an API key of the hub's own, which
   is billed for them. In `/etc/onthat/hub.toml`, set `assistant = true` and
   `anthropic_api_key = "sk-ant-..."`, then `sudo systemctl restart onthat-hub`.

6. **Check.**
   - `curl -s -o /dev/null -w '%{http_code}\n' "https://$ONTHAT_API_HOST/v1/items"` → `401`
   - `curl -s -o /dev/null -w '%{http_code}\n' "https://$ONTHAT_API_HOST/"` → `404`
   - `https://hub.example.com` (your web host) asks for Google sign-in, then shows Join.
   - On the VM: `sudo journalctl -u onthat-hub -f`, `systemctl list-timers onthat-backup`.
   - **One test backup.** On the VM run `sudo systemctl start onthat-backup` (it waits for the
     whole backup), then from your laptop `gcloud storage ls "gs://$ONTHAT_BUCKET/"`
     should list a `hub-<time>.db`. `gcloud storage cp` needs the VM's account to create and
     read objects (`roles/storage.objectCreator` and `roles/storage.objectViewer` on the
     bucket). If it fails with a 403, fix the grant in `gcp-create-infra.sh`, not on the VM.

7. **Join.** Open `https://hub.example.com/join` (your web host), join with your laptop, then
   two teammates and a PM (Read only).

**Network note.** The `default` network's `default-allow-internal` rule lets the other
VMs in the project reach the hub's web port `:8788` directly. The hub still requires a valid IAP
JWT for this backend, and the laptop API on `:8787` listens on loopback only.

## Updates

From your laptop:

```bash
deploy/deploy.sh
```

To deploy on every push to your own fork's `main` instead, run `gcp-create-ci-deployer.sh` once
and copy `github-deploy.yml.example` to `.github/workflows/deploy.yml`. The script sets up a
Workload Identity provider that accepts only your repo's `main` running that workflow, SSH with
OS Login to this VM only, and OS Login on the VM (SSH keys in the VM's metadata stop working;
who keeps sudo SSH is the script's `ONTHAT_SSH_ADMINS`). A red deploy job means the hub was not
updated (or, with exit code 3, it was, but `provision.sh` must be run; see below). One deploy
runs at a time: a laptop deploy during one from GitHub waits for it.

It pulls, runs `uv sync --frozen --extra hub` and the test suite on the VM (a couple of
minutes), and restarts `onthat-hub` only if both pass; otherwise it resets to the previous
commit, re-syncs and leaves the running hub alone. If the restarted hub does not answer
`/healthz` within 30 s, it rolls back, restarts the previous version and exits non-zero. It
records the last healthy release in the VM's git ref `refs/onthat/deployed`, so a run that was
cut short (a dropped tunnel) is retried by the next one, not skipped. While a unit or the
Caddyfile in the checkout differs from its installed copy, every run (a re-run too) says so
and exits 3; a release that changes `provision.sh` itself is flagged once. Then re-run `sudo bash /opt/onthat/deploy/provision.sh` on
the VM (it re-applies the Caddyfile, units and journald limit and keeps `/etc/onthat/site.env`
and `/etc/onthat/hub.toml`).

Laptops follow: the hub tells each laptop the commit in `refs/onthat/deployed` (read at most
once a minute), and a laptop installed from git updates itself to it at a background sync,
when that commit is on `main` of the repo the laptop was installed from and ahead of its own.
So the VM must deploy `main` from the same repo as the Join page's `install_source`: a laptop
never installs a commit that is not on that `main`.

The `claude` CLI does not update itself: Onthat sets `DISABLE_AUTOUPDATER=1` in the environment
of every `claude` it starts, and the hub unit sets it too, because the hub relies on exact CLI
flags. To update it on purpose, run
`sudo -u onthat -H /home/onthat/.local/bin/claude update` on the VM, restart `onthat-hub` and
try an Ask.

## Moving Linear from an API key to the Onthat app

A hub that writes Linear with a personal `api_key` shows that person as the creator of every
Onthat issue. To have them show as Onthat, in this order:

1. A Linear admin makes the Onthat app (see [docs/linear.md](../docs/linear.md)), makes a workspace-wide
   `onthat` label if there is none (the app may not make labels), and, on the app's page under
   Settings → Applications, gives it every private team people share from. The app sees only
   public teams: a private one it was not given stops getting issues, and its open issues stop
   moving (the log names the team: `no such team KEY`).
2. In `/etc/onthat/hub.toml`, replace `api_key` with `client_id` and `client_secret`, then
   `sudo systemctl restart onthat-hub`. Share one item and check that its issue says Onthat made it.
3. Tell the key's owner: from now on Linear notifies them of the hub's changes to the issues
   their key made, as it does for anyone else's.

A new client secret (rotated in Linear) needs the same edit and a restart; until then every pass
logs `SignIn: http 400 invalid_client`.

## Turning on ticket updates

With `[linear] tickets = true`, approved work updates people's own open Linear tickets instead
of opening a second issue (see [docs/linear.md](../docs/linear.md)). It needs the Onthat app.

1. Put `tickets = true` under `[linear]` in `/etc/onthat/hub.toml`, then
   `sudo systemctl restart onthat-hub`.
2. Check it: within about 10 minutes, `onthat_check` on a member's laptop lists `my_tickets`,
   and the hub's log (`sudo journalctl -u onthat-hub`) shows no Linear errors. An error names
   what Linear turned down: the app's scope, or a private team the app was not given.

To turn it off, set `tickets = false` and restart. Comments already on tickets stay.

## Restore from backup

Backups are `gs://<ONTHAT_BUCKET>/hub-<UTC time>.db`, kept 7 days. The VM can
write and read them but not overwrite or delete them. Restore from your own account:

```bash
gcloud storage ls "gs://$ONTHAT_BUCKET/"
gcloud storage cp "gs://$ONTHAT_BUCKET/hub-<time>.db" /tmp/hub.db
gcloud compute scp /tmp/hub.db "$ONTHAT_VM":/tmp/hub.db \
  --zone "$ONTHAT_ZONE" --project "$ONTHAT_PROJECT" --tunnel-through-iap
```

Then on the VM:

```bash
sudo systemctl stop onthat-hub
sudo rm -f /var/lib/onthat/hub.db-wal /var/lib/onthat/hub.db-shm
sudo install -o onthat -g onthat -m 600 /tmp/hub.db /var/lib/onthat/hub.db && rm /tmp/hub.db
```

The backup brings back everything removed after it was taken, so re-apply those removals. A
restore brings back items and packs deleted since that backup; tell members to delete them
again.
First, with the hub still stopped, the **items unshared since the backup**: each is back, and
the laptop that shared it no longer lists it, so its next push would record it as having left
the board (its headline stays in the board's history) instead of leaving no trace. Ask the team what they
unshared since the backup, find each item's id, and delete it with its history. An item that
had already left the board when it was unshared is back as a kept context pack: find it and
delete it with the last two commands instead:

```bash
sudo -u onthat sqlite3 /var/lib/onthat/hub.db "SELECT items.id, members.email, items.headline FROM items JOIN members ON members.id = items.member_id ORDER BY members.email"
sudo -u onthat sqlite3 /var/lib/onthat/hub.db "PRAGMA secure_delete=ON; DELETE FROM history WHERE item_id = '<id>' AND member_id = (SELECT member_id FROM items WHERE id = '<id>'); DELETE FROM items WHERE id = '<id>';"
sudo -u onthat sqlite3 /var/lib/onthat/hub.db "SELECT past_packs.item_id, members.email, past_packs.headline FROM past_packs JOIN members ON members.id = past_packs.member_id ORDER BY members.email"
sudo -u onthat sqlite3 /var/lib/onthat/hub.db "PRAGMA secure_delete=ON; DELETE FROM history WHERE item_id = '<id>' AND member_id = (SELECT member_id FROM past_packs WHERE item_id = '<id>'); DELETE FROM past_packs WHERE item_id = '<id>';"
sudo systemctl start onthat-hub
```

Then, before telling the team the hub is back: remove again on the **Admin** page every member
removed or who left since the backup (their items show until then), and ask everyone who
removed a laptop on **Me** since the backup to remove it again.

Items shared since the backup return on members' next sync. A laptop that joined since the
backup is unknown to the restored hub: it shows as removed and must join again.

## Ownership

Every resource the scripts create carries the description "DO NOT DELETE — <web host>,
owned by the Onthat hub" (the bucket carries it as labels, e.g.
`do-not-delete=hub-example-com`). If one is deleted anyway,
re-run the script that made it; re-running is safe.
