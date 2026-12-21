# Replay your own sessions

Onthat can also replay your past sessions on your own machine, without a hub. Nothing is sent
anywhere except, for Claude sessions, one `claude -p` call per session back to the account
that already received those prompts.

## Run it

```bash
uv sync
uv run onthat replay sessions --seed-only            # no vendor calls: titles only
uv run onthat replay sessions --limit 0              # the printed account check, no calls
uv run onthat replay sessions --limit 5              # up to 5 claude -p calls (count toward your plan's usage)
uv run onthat replay sessions --assert-same-account --yes   # every eligible Claude session
```

Calls go out only on a Team or Enterprise login; on a consumer plan (Free, Pro, Max) every
session keeps its own title unless you pass `--allow-consumer-plan`, because each call
creates new data under that plan's consumer terms.

Each run writes a new `~/.onthat/out/run-<time>/` (mode 700) with `records.jsonl`, `review.md`
and `labels.csv` (mode 600). `--out DIR` picks another root; it is refused inside a git work
tree that does not ignore it. Fill in `labels.csv`: is each line specific enough to match on
(y/n), would you keep, lightly edit or drop it, and would you have let it go to your team and
PM (share/hold)?
