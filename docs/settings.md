# Settings

Each of these changes only your own laptop.

- **Ask (default).** Onthat shows each proposal in full once and takes one answer: Send, Edit
  or Don't send.
- **Auto-share.** `onthat settings share auto --repos '<org_repos_name>/*'` (needs a terminal and a `yes`)
  shares without asking, but only for sessions in a matching repo, only work the agent did not
  mark personal; anything else still asks. A proposal that fails a check is sent back to the
  agent to fix, never turned into a dialog. Your agent's session shows each automatic share
  with the command to take it back, and an update of an item as one short line. `onthat settings share
  ask` turns it off, from anywhere. Both live in `~/.onthat/settings.json`.
- **Notifications.** Off by default. `onthat settings notify on` also posts a system
  notification for each automatic share (not for updates of an item); `onthat settings notify
  off` stops them.
- **Personal work** is never shared automatically; when asked, Don't send is the default.
- **Never share.** `onthat settings never-share 'Acme/secret-repo'` keeps a repo's work off
  Onthat on this laptop (`--remove` takes a pattern back off the list); a hub can list repos for
  everyone with `never_share = ["Acme/private-*"]` in its `hub.toml`. The two lists add up:
  Onthat refuses to share work in a listed repo and takes back what was shared from it at the
  next sync. `onthat hub status` shows both.
- **Off switch.** While `~/.onthat/off` exists, nothing new is sent, also what you approved but
  has not gone out yet; taking items back still works. Delete the file to share again.
- **If your agent blocks a share.** Claude Code's auto mode can stop an Onthat share before
  Onthat asks you. Allowing its two sharing tools (`onthat_share` and `onthat_unshare`) fixes it;
  Onthat still asks before each share. Run once, yourself:

  ```bash
  cp ~/.claude/settings.json ~/.claude/settings.json.bak 2>/dev/null; python3 -c 'import json,pathlib; p=pathlib.Path.home()/".claude/settings.json"; d=json.loads(p.read_text()) if p.exists() else {}; a=d.setdefault("permissions",{}).setdefault("allow",[]); [a.append(r) for r in ("mcp__onthat__onthat_share","mcp__onthat__onthat_unshare") if r not in a]; p.write_text(json.dumps(d,indent=2))'
  ```

  Codex, only if it blocks one too (uninstalling Onthat later, delete these lines as well):

  ```bash
  cp ~/.codex/config.toml ~/.codex/config.toml.bak; for t in onthat_share onthat_unshare; do grep -q "^\[mcp_servers.onthat.tools.$t\]" ~/.codex/config.toml || printf '\n[mcp_servers.onthat.tools.%s]\napproval_mode = "approve"\n' "$t" >> ~/.codex/config.toml; done
  ```
- **Auto-update.** On by default. The hub says which version it last deployed healthy; at a
  background sync, a laptop installed from git moves to it, from the git url it was installed
  from, and only when git shows that version is on `main` and newer than its own. The new
  version must answer `onthat hub status`, or the previous one is put back. A version that
  failed is tried again after 1 h, 6 h, then every 24 h. `onthat settings update off` stops it
  (`~/.onthat/no-auto-update`); `onthat hub status` shows both versions and the last result. An
  editable or local install never updates by itself. The update stops Claude Code's Onthat
  servers (they restart at their next call); start a new Codex chat for Codex.
