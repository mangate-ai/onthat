import asyncio
import contextlib
import http.client
import logging
import os
import signal
import socket
import threading
import time
from datetime import UTC, date, datetime, timedelta

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from onthat.hub import linear
from onthat.hub import serve as serve_module
from onthat.hub.config import HubConfig, LinearConfig
from onthat.hub.serve import _run, maintenance_tick, serve

IAP = "/projects/1/global/backendServices/2"
SECRET = "ont_secret-value-that-must-not-be-logged"


@pytest.fixture(autouse=True)
def restore_logging():
    """Building a uvicorn config reconfigures the uvicorn and onthat loggers: undo it."""
    names = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi", "onthat")
    saved = {n: (lg.handlers[:], lg.filters[:], lg.level, lg.propagate, lg.disabled)
             for n in names if (lg := logging.getLogger(n))}  # fmt: skip
    yield
    for name, (handlers, filters, level, propagate, disabled) in saved.items():
        lg = logging.getLogger(name)
        lg.handlers[:], lg.filters[:] = handlers, filters
        lg.level, lg.propagate, lg.disabled = level, propagate, disabled


class ExpiryLog:
    def __init__(self, fail_first=False):
        self.calls, self.fail_first = [], fail_first

    def expire(self, today, *, history_weeks):
        if self.fail_first:
            self.fail_first = False
            raise RuntimeError(f"cannot use {SECRET}")
        self.calls.append((today, history_weeks))


class Assistant:
    def __init__(self, fail_first=False, block=False):
        self.refreshed, self.fail_first, self.block = 0, fail_first, block
        self.refreshing, self.asking = threading.Event(), threading.Event()
        self.cancelled = self.ask_cancelled = False

        async def ask(request: Request) -> PlainTextResponse:
            self.asking.set()
            try:
                await asyncio.sleep(30 if block else 0)  # an Ask whose `claude` takes 120 s
            except asyncio.CancelledError:
                self.ask_cancelled = True
                raise
            return PlainTextResponse("from the assistant")

        self.api_routes = [Route("/ask", ask)]

    async def refresh_overlaps(self):
        self.refreshed += 1
        self.refreshing.set()
        if self.fail_first and self.refreshed == 1:
            raise RuntimeError(f"cannot use {SECRET}")
        try:
            # an Overlaps run's `claude`; 30 s, so a shutdown that waits fails, never hangs
            await asyncio.sleep(30 if self.block else 0)
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def test_expiry_runs_once_per_team_local_day(tmp_path):
    cfg = HubConfig(db_path=tmp_path / "hub.db", history_weeks=8, timezone="Europe/Athens")  # +3
    store, day = ExpiryLog(), None
    for hour in (9, 20, 22):
        day = maintenance_tick(store, cfg, datetime(2026, 10, 5, hour, 0, tzinfo=UTC), day)
    assert store.calls == [(date(2026, 10, 5), 8), (date(2026, 10, 6), 8)]


class Writer:  # the Linear writer: its first pass fails, unless told otherwise
    def __init__(self, fail_first=True):
        self.runs, self.fail_first = 0, fail_first

    def run(self):
        self.runs += 1
        if self.fail_first and self.runs == 1:
            raise RuntimeError(f"cannot use {SECRET}")


def test_maintenance_retries_a_failed_expiry_and_survives_a_failed_overlaps_run(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(serve_module, "TICK_S", 0.01)
    cfg = HubConfig(db_path=tmp_path / "hub.db")
    store, assistant = ExpiryLog(fail_first=True), Assistant(fail_first=True)
    writer = Writer()

    class Server:
        should_exit = False

        async def serve(self):
            while assistant.refreshed < 3:
                await asyncio.sleep(0.005)

    clock = lambda: datetime(2026, 10, 5, 9, 0, tzinfo=UTC)  # noqa: E731
    with caplog.at_level(logging.ERROR, logger="onthat.hub"):
        asyncio.run(asyncio.wait_for(_run([Server()], store, cfg, clock, assistant, writer), 10))

    assert store.calls == [(date(2026, 10, 5), cfg.history_weeks)]  # retried, then once a day
    assert writer.runs >= 2 and "linear failed (RuntimeError)" in caplog.text
    assert "expire failed (RuntimeError)" in caplog.text
    assert "overlaps failed (RuntimeError)" in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize("tickets", [True, False])
def test_with_linear_tickets_on_maintenance_runs_every_ten_minutes_else_hourly(
    tmp_path, monkeypatch, tickets
):
    monkeypatch.setattr(linear, "TICKETS_EVERY", timedelta(seconds=0.01))  # stands for 10 min
    app = LinearConfig("", "ENG", client_id="id", client_secret="secret", tickets=tickets)
    cfg = HubConfig(db_path=tmp_path / "hub.db", record="hub+linear", linear=app)
    writer = Writer(fail_first=False)

    class Server:
        should_exit = False

        async def serve(self):  # until the writer's third pass, or half a second
            for _ in range(100):
                if writer.runs >= 3:
                    return
                await asyncio.sleep(0.005)

    clock = lambda: datetime(2026, 10, 5, 9, 0, tzinfo=UTC)  # noqa: E731
    asyncio.run(asyncio.wait_for(_run([Server()], ExpiryLog(), cfg, clock, None, writer), 10))
    if tickets:
        assert writer.runs >= 3  # every TICKETS_EVERY, so members' open tickets stay that fresh
    else:
        assert writer.runs == 1  # TICK_S, an hour, as without tickets: no second pass yet


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(port: int, path: str) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        return response.status, response.read().decode()
    finally:
        conn.close()


@pytest.mark.parametrize(("wanted", "pages"), [(True, True), (True, False), (False, True)])
def test_serve_builds_the_assistant_only_when_on_with_web_pages_and_a_sigterm_stops_it_all(
    tmp_path, monkeypatch, wanted, pages
):
    on = wanted and pages  # its answers show on the web pages only
    monkeypatch.setattr(serve_module, "GRACEFUL_SHUTDOWN_S", 0.3)
    api_port, web_port = _free_port(), _free_port()
    cfg = HubConfig(db_path=tmp_path / "hub.db", api_port=api_port, web_host="127.0.0.1",
                    web_port=web_port, assistant=wanted, domain="example.com",
                    iap_audience=IAP if pages else None)  # fmt: skip
    assistant, built, seen, sent, made = Assistant(block=True), [], [], [], []
    real = serve_module._server
    monkeypatch.setattr(serve_module, "_server", lambda *a: made.append(real(*a)) or made[-1])

    def ask():
        with contextlib.suppress(OSError, http.client.HTTPException):
            seen.append(_get(api_port, "/ask")[0])

    def drive():
        try:
            for _ in range(400):
                with contextlib.suppress(OSError):
                    seen.append(_get(web_port, "/healthz"))
                    break
                time.sleep(0.05)
            seen.append(_get(api_port, "/v1/items")[0])  # the core API serves either way
            threading.Thread(target=ask, daemon=True).start()
            if on:
                assistant.asking.wait(10)
                assistant.refreshing.wait(10)
            time.sleep(0.2)
        finally:
            sent.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(8)  # a listener the SIGTERM missed fails the test below, never hangs it
            for server in made:
                server.should_exit = True

    threading.Thread(target=drive, daemon=True).start()
    code = serve(cfg, assistant_factory=lambda store, cfg: built.append(cfg) or assistant)

    assert code == 0 and time.monotonic() - sent[0] < 5
    assert seen[:2] == [(200, "ok"), 401] and (404 in seen) is not on
    assert built == ([cfg] if on else [])
    # an overlaps run and an Ask in flight are both cancelled: their children are killed there
    assert assistant.cancelled is assistant.ask_cancelled is on
