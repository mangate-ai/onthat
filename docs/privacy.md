# What it reads, what it sends, and who can read it

## What leaves your laptop

- **Only the items you approve,** one at a time: a headline, up to three sentences of details, an
  optional paragraph on what you learned, the project, the repo name, the day, the stage (plan,
  commit or PR) and, if you link it, a teammate's item id.
- **Never** prompts, transcripts, file contents, paths, branches or links.
- **Beyond items:** this laptop's label when you join; the team's group names and project names,
  when you ask your agent to group projects; and a project's name, when you ask how it moved.
- Onthat refuses an item that looks like it holds a secret, an email address or a sensitive
  topic. Those checks are a net, not a guarantee: read each item before you approve it.

**Who shows you the item.** In a terminal, Onthat asks you itself, outside your agent. The Claude
and Codex desktop apps, Remote Control and Orca can't show that dialog, so there your agent shows
you the item and passes on your answer. In those you rely on your agent to send what it showed.

## Who can read what you share

- Everyone on your team's hub, and whoever runs its server. Backups keep what you take back
  until the backup is deleted.
- **If your hub keeps items in [Linear](linear.md):** everyone in that Linear workspace.
- **If your hub's assistant is on** (web pages only): Anthropic, through the hub's own API key.

## What it reads on your laptop

- `~/.claude/projects/*/*.jsonl` (top-level sessions only), `~/.codex/sessions/**/rollout-*.jsonl`
  and `~/.codex/session_index.jsonl`, opened read-only.
- Of those, only the prompts you typed: no assistant text, no tool output, no injected context.
- Your own agent may re-read your own session to draft what you learned.

It never prints prompt or transcript text: the terminal shows counts, ids and reasons.

[Replaying your own past sessions](replay.md) is separate, and only runs when you start it. It
makes short `claude -p` or `codex exec` calls on the login you already use, up to 90 seconds
each: one for each piece of work, and one for the project's name. They count toward your plan.
Its output in `~/.onthat/out/` holds text made from your prompts, so don't commit or share it.
