# Running the shared database

Onthat's hub is one small program with one SQLite file. This page puts it on any Linux server.
It gives your team everything their agents use. The web pages are extra and need Google Cloud:
see [GOOGLE-CLOUD.md](GOOGLE-CLOUD.md).

You need:

- A Linux server with systemd (the smallest size will do), and root on it.
- A name for it, such as `hub-api.example.com`, with a DNS record pointing at the server.
- Ports 80 and 443 open to the internet.

## Set it up

1. **Install it**, under a user of its own:

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin sh
   sudo useradd --system --create-home --home-dir /home/onthat --shell /usr/sbin/nologin onthat
   sudo install -d -o onthat -g onthat -m 700 /var/lib/onthat
   sudo install -d -o onthat -g onthat /opt/onthat
   sudo -u onthat -H git clone https://github.com/mangate-ai/onthat.git /opt/onthat
   sudo -u onthat -H sh -c 'cd /opt/onthat && uv sync --frozen --no-dev --extra hub --python 3.12'
   sudo -u onthat -H git -C /opt/onthat update-ref refs/onthat/deployed HEAD
   ```

   The last line marks this version as the one laptops should run.

2. **Configure it**, with your own name in `api_url`:

   ```bash
   sudo install -d /etc/onthat
   sudo tee /etc/onthat/hub.toml <<'TOML'
   db_path = "/var/lib/onthat/hub.db"
   api_url = "https://hub-api.example.com"
   web_host = "127.0.0.1"
   TOML
   sudo chown root:onthat /etc/onthat/hub.toml && sudo chmod 640 /etc/onthat/hub.toml
   ```

   Every other setting is optional: [hub.toml.example](hub.toml.example) explains them.

3. **Start it:**

   ```bash
   sudo cp /opt/onthat/deploy/onthat-hub.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now onthat-hub
   ```

4. **Put HTTPS in front.** Install [Caddy](https://caddyserver.com/docs/install) 2.11.1 or
   newer, which gets the certificate by itself, then:

   ```bash
   sed 's/{$ONTHAT_API_HOST}/hub-api.example.com/' /opt/onthat/deploy/Caddyfile \
     | sudo tee /etc/caddy/Caddyfile
   sudo systemctl reload caddy
   ```

5. **Check it.** This should print `401`: the database is up and refuses strangers.

   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' https://hub-api.example.com/v1/items
   ```

## People

Run these on the server. `invite` prints a command for that person to run on their laptop. It
works once, within 24 hours.

```bash
sudo -u onthat /opt/onthat/.venv/bin/onthat hub invite dana@example.com --name Dana \
  --config /etc/onthat/hub.toml
sudo -u onthat /opt/onthat/.venv/bin/onthat hub members --config /etc/onthat/hub.toml
sudo -u onthat /opt/onthat/.venv/bin/onthat hub remove dana@example.com \
  --config /etc/onthat/hub.toml
```

`remove` cuts off that person's laptops and deletes everything they shared.

## Update

```bash
sudo -u onthat -H sh -c 'cd /opt/onthat && git pull --ff-only \
  && uv sync --frozen --no-dev --extra hub --python 3.12'
sudo systemctl restart onthat-hub
sudo -u onthat -H git -C /opt/onthat update-ref refs/onthat/deployed HEAD
```

Laptops then update themselves in the background. To run your own fork, clone that instead and
set `install_source` in `hub.toml`, so laptops install from it too.

## Back it up

Everything is in one file. This makes a safe copy while the hub runs (it needs `sqlite3`):

```bash
sudo -u onthat sqlite3 /var/lib/onthat/hub.db "VACUUM INTO '/var/lib/onthat/backup.db'"
```

Move the copy off the server, and delete it there: the command won't overwrite an old one. A
backup also keeps what people have since taken back, so don't keep copies longer than you need.
