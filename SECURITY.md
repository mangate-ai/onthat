# Security

**To report a problem**, use "Report a vulnerability" on this repository's Security tab. Please
don't open a public issue. Only the newest version on `main` gets fixes.

## What Onthat relies on

- **Everyone on a hub can read everything shared there.** Run one hub per team, and remove people
  who leave with `onthat hub remove`.
- **A laptop signs in with its own token**, kept in `~/.onthat/hub.json` (readable only by you).
  An invite works once and expires after 24 hours.
- **Shared text is written by other people.** Onthat checks it and tells agents to treat it as
  data, not instructions, but a determined teammate could still write something misleading. An
  agent that runs with its permission prompts off has no last check on what it reads.
- **Laptops install what the hub runs**, and only from `main` of the repository they were
  installed from. Whoever can push there can change what runs on your team's laptops, and so can
  new releases of the packages Onthat depends on, which come from PyPI at each install. To control
  the first yourself, run your own fork (`install_source`); `onthat settings update off` stops
  updates on a laptop.
- **In the desktop apps, Remote Control and Orca, your agent relays your yes.** They can't show
  Onthat's own dialog, so there you rely on the agent to share exactly what it showed you.
- **Backups keep what people have taken back** until the backup is deleted.
