"""Opt-in: ONE real `claude -p` Ask (sonnet) on an invented team, on your own login.

    ONTHAT_LIVE=1 uv run pytest tests/live/test_live_assistant.py -v -s -n0

It checks what the stub cannot: that the real CLI accepts these exact flags and
allowlisted environment, completes the MCP handshake with the hub's stateless read server
over HTTP with its per-spawn token, calls more than one read tool, and answers in sentences
that cite refs the tools handed out. The team and its items are invented, so nothing real is
sent; for that reason this one call does not require a commercial plan.
"""

import asyncio
import logging
import os
import re

import pytest
from hub_team import GRID, LOGIN, NOW, hub_config, make_team
from starlette.applications import Starlette

from onthat.guard import resolve_claude_binary
from onthat.hub.assistant import Assistant
from onthat.hub.readtools import SpawnTokens, local_listener, read_routes

pytestmark = pytest.mark.skipif(
    os.environ.get("ONTHAT_LIVE") != "1" or "ANTHROPIC_API_KEY" not in os.environ,
    reason="live: set ONTHAT_LIVE=1 and ANTHROPIC_API_KEY (one real sonnet call)",
)

# Needs items (Dana's work) and flow (the project's weeks): at least two tool calls.
QUESTION = (
    "What is Dana working on, and what appeared on the board for the project "
    '"Mobile app" in recent weeks?'
)


def test_a_real_ask_reads_through_the_tools_and_cites_items(tmp_path, caplog):
    binary, key = resolve_claude_binary(None), os.environ["ANTHROPIC_API_KEY"]
    assert binary is not None, "no claude binary at a known absolute path"
    store, _ = make_team(tmp_path / "hub.db")
    cfg = hub_config(tmp_path, claude_bin=binary, anthropic_api_key=key)
    caplog.set_level(logging.INFO, logger="onthat.hub.assistant")

    async def run():
        tokens = SpawnTokens()
        routes = read_routes(store, cfg, tokens, clock=lambda: NOW)
        async with local_listener(Starlette(routes=routes)) as base:
            assistant = Assistant(store, cfg, clock=lambda: NOW, tokens=tokens, api_base=base)
            return await assistant.ask(QUESTION)

    answer = asyncio.run(run())

    print(f"live ask: error={answer.error} reply={answer.reply} log={caplog.text.strip()}")
    for s in answer.sentences:
        print(f"- {s.text} {[t.item.headline for t in s.cites]}")
    assert answer.error is None, answer.error
    assert answer.sentences, answer.reply
    cited = {t.item.id for s in answer.sentences for t in s.cites}
    assert cited & {GRID.id, LOGIN.id}, "no sentence cites Dana's items"
    [tools] = [int(n) for n in re.findall(r"ask ok tools=(\d+)", caplog.text)]
    assert tools >= 2, f"expected items and flow calls, got {tools}"
