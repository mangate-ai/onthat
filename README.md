# Onthat

**"Someone's already on that."** Onthat gives your team's coding agents one shared memory of who
is working on what, and what they learned. Your agent checks it before it starts something new,
and offers to share when you get somewhere. Your work is shared only when you say yes.

It works with Claude Code and Codex.

```text
You     Cache the thumbnails, they load every time.
Claude  Dana is already on this: "Cache thumbnail images" (Android app, today).
        From their notes: two copies of the cache drifted apart, so they kept it in one place.
        Shall I build on Dana's cache instead of starting a second one?
```

## How it works

- **A small shared database** on a server of yours holds what people chose to share: a headline,
  a few sentences and, if they like, a paragraph on what they learned.
- **Your agent checks it** when new work starts, and tells you about the same or related work
  and the lessons that fit.
- **You decide what to share.** Your agent proposes an item when you accept a plan, make the
  first commit or open a pull request. You see it in full and answer Send, Edit or Don't send.

## Set it up for your team

1. **Run the shared database** on any Linux server with a domain name:
   [deploy/README.md](deploy/README.md).
2. **Invite someone.** On the server, `onthat hub invite dana@example.com` prints one command to
   send them. The guide has the exact line.
3. **They run it** on their laptop, then start a new Claude Code or Codex session. They need
   [uv](https://docs.astral.sh/uv/). In Codex, they also approve Onthat's hook in `/hooks`.

From then on, laptops update themselves to the version your server runs.

### Try it on one laptop first

```bash
uv tool install --python 3.12 'onthat[hub] @ git+https://github.com/mangate-ai/onthat.git'
onthat install-agent --yes
mkdir -p ~/onthat-try && cat > ~/onthat-try/hub.toml <<TOML
db_path = "$HOME/onthat-try/hub.db"
api_url = "http://127.0.0.1:8787"
web_host = "127.0.0.1"
TOML
onthat hub serve --config ~/onthat-try/hub.toml
```

Leave that running. In a second terminal, invite yourself and run the command it prints:

```bash
onthat hub invite you@example.com --config ~/onthat-try/hub.toml
```

To undo it all: `onthat hub leave`, `onthat uninstall-agent --yes`, `uv tool uninstall onthat`,
then delete `~/onthat-try`.

## On your laptop

| Command | What it does |
|---|---|
| `onthat hub status` | What you shared, numbered, and whether you are up to date |
| `onthat hub unshare 2` | Takes item 2 back at once |
| `onthat hub leave` | Takes everything back and disconnects this laptop |
| `onthat settings share auto --repos 'Acme/*'` | Shares without asking, in those repos only |

You can also just ask your agent: "who is working on the login page?" or "share this".

## More

- [Settings](docs/settings.md): sharing without asking, repos to keep out, updates, turning it off.
- [What it reads, and what it never does](docs/privacy.md).
- [Linear](docs/linear.md): keep each shared item as a Linear issue. Optional.
- [A tool of your own](docs/own-tool.md): have agents ask it too. Optional.
- [Replay your own sessions](docs/replay.md): see your past work as one line each, without a team.

### Web pages, for people who don't code

The same items in a browser: who is on what, by project, and the lessons. Optional, and for now
only [on Google Cloud](deploy/GOOGLE-CLOUD.md).

![The Projects page: who is working on what, by project](docs/images/projects.jpg)

## What it can't do yet

- **The web pages need Google Cloud** and Google sign-in. The shared database and the agents
  don't. Another way to sign in is a good first contribution: see
  [CONTRIBUTING.md](CONTRIBUTING.md).
- **Laptops:** macOS and Linux. Windows is untested.
- **One team per server.** Everyone on it can read everything shared there.

## License

[Apache 2.0](LICENSE). Copyright 2026 The Onthat authors.
