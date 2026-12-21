# Contributing

Bug reports, ideas and pull requests are welcome. For anything large, open an issue first.

## Run it from source

```bash
git clone https://github.com/mangate-ai/onthat.git && cd onthat
uv sync --extra hub
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

- **Tests** use made-up people and data only. Never paste a real transcript into this repo.
- **Live tests** call real services and are off by default: `ONTHAT_LIVE=1 uv run pytest
  tests/live -v -s -n0`. They use your own login or API key and count toward its usage.
- `uv run pytest` also fails if a test file ran no test.

## Where things are

| Part | Where |
|---|---|
| What your agent talks to: tools, hooks, skill | `src/onthat/mcp_server.py`, `hook.py`, `skill/` |
| The laptop's side of the shared database | `src/onthat/hubclient.py`, `hubcli.py` |
| What may be shared, checked at every step | `src/onthat/shared.py`, `checks.py` |
| The shared database and its API | `src/onthat/hub/store.py`, `hub/api.py` |
| The web pages | `src/onthat/hub/web.py`, `hub/pages/` |

## Wanted: more ways to sign in to the web pages

Today the web pages trust only Google Cloud's sign-in. Adding another (OIDC, GitHub, an auth
proxy) takes a small class with one method, `email_of(request)`, that returns the signed-in
person's email or `None`: see `SignIn` in `src/onthat/hub/iap.py`. Then pick it from the config
in `src/onthat/hub/serve.py`. It must refuse anything it can't verify.

## License

By contributing, you agree that your work is licensed under [Apache 2.0](LICENSE).
