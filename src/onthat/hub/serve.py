"""`onthat hub serve`: the hub's two listeners in one process.

The laptop API listens on 127.0.0.1 (Caddy fronts it); the web listens for the IAP load
balancer. Without `iap_audience` nobody can be identified on the web, so it serves only
/healthz; `--dev` serves the pages on 127.0.0.1 alone, with the dev identity header.
A maintenance task expires old items, devices and history once a day, and refreshes the
assistant's overlaps; in `hub+linear` mode it also writes pending items to Linear, and a push
wakes it for that. It wakes every hour, or with Linear tickets on every ten minutes, so members'
open tickets stay that fresh. At startup, items held from a repo the config's never_share names
are deleted. On SIGINT or SIGTERM that task is cancelled, and a request still in
flight after a grace period is cancelled too: an assistant call (its `claude` child runs up to
120 s) is killed by that cancellation, never waited out.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from onthat.hub.config import HubConfig, load_config
from onthat.hub.store import Store

TICK_S = 3600  # how often maintenance wakes; expiry itself runs once per team-local day
GRACEFUL_SHUTDOWN_S = 10  # then uvicorn cancels the requests still running (an Ask in flight)
EXIT_BAD_CONFIG = 2

log = logging.getLogger("onthat.hub")


@dataclass(frozen=True)
class Listener:
    name: str  # "api" | "web" (the pages) | "healthz" (web port, health check only)
    host: str
    port: int


def plan_listeners(cfg: HubConfig) -> list[Listener]:
    """Which listeners to start, and where. Pure: nothing is bound here."""
    if cfg.dev:
        return [
            Listener("api", "127.0.0.1", cfg.api_port),
            Listener("web", "127.0.0.1", cfg.web_port),
        ]
    api = Listener("api", cfg.api_host, cfg.api_port)
    if not cfg.iap_audience:
        return [api, Listener("healthz", cfg.web_host, cfg.web_port)]
    return [api, Listener("web", cfg.web_host, cfg.web_port)]


def maintenance_tick(
    store: Store, cfg: HubConfig, now: datetime, last_day: date | None
) -> date | None:
    """Expire once per team-local day. Returns the last day covered (unchanged on failure,
    which is logged by exception type only and retried on the next tick)."""
    today = cfg.today(now)
    if today != last_day:
        try:
            store.expire(today, history_weeks=cfg.history_weeks)
        except Exception as exc:  # one bad tick must not end the loop; cancellation still stops it
            log.error("expire failed (%s)", type(exc).__name__)
            return last_day  # try again on the next tick
    return today


def _utcnow() -> datetime:
    return datetime.now(UTC)


DEPLOYED_REF = "refs/onthat/deployed"  # deploy.sh moves it once the restarted hub is healthy
COMMIT_EVERY = 60.0  # seconds a read of the ref is kept


def deployed_commit_reader(
    source: Path | None = None, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
) -> Callable[[], str | None]:
    """The commit deploy.sh last marked healthy in the checkout the hub runs from, read at most
    every COMMIT_EVERY: laptops update to it. Not HEAD, which a deploy moves before its tests
    pass. None outside a git checkout or before a first deploy."""
    root = source or Path(__file__).resolve().parents[3]
    kept: list = [None, -COMMIT_EVERY]

    def read() -> str | None:
        if time.monotonic() - kept[1] < COMMIT_EVERY:
            return kept[0]
        commit = None
        if (root / ".git").exists():
            try:
                argv = ["git", "-C", str(root), "rev-parse", "-q", "--verify"]
                done = run([*argv, f"{DEPLOYED_REF}^{{commit}}"], capture_output=True, timeout=10)
                out = done.stdout.decode().strip() if done.returncode == 0 else ""
                commit = out if re.fullmatch(r"[0-9a-f]{40}", out) else None
            except (OSError, subprocess.SubprocessError):
                commit = None
        kept[:] = [commit, time.monotonic()]
        return commit

    return read


def _healthz_app() -> Starlette:
    async def healthz(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/healthz", healthz)])


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # one handler in _run stops every listener together


class _TypeOnly(logging.Filter):
    """uvicorn logs an exception its app re-raised with the traceback, which quotes the
    message (log the exception type, never values). Keep the type, drop the rest."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info or record.exc_text or record.stack_info:
            exc_type = record.exc_info[0] if record.exc_info else None
            name = exc_type.__name__ if exc_type else "unknown"
            record.msg = f"{record.getMessage().rstrip()} ({name})"
            record.args = None
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def _log_config() -> dict:
    """uvicorn's loggers and the hub's own ("onthat": the assistant's outcomes, counts and
    durations, IAP rejections), to stderr, type-only. The filter sits on the handler, so it
    holds for every record that reaches it, a child logger's included, and on the loggers too.
    The hub's own loggers log at INFO; uvicorn's at WARNING."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {"type_only": {"()": _TypeOnly}},
        "formatters": {"plain": {"format": "%(levelname)s: %(name)s: %(message)s"}},
        "handlers": {
            "stderr": {
                "class": "logging.StreamHandler",
                "formatter": "plain",
                "stream": "ext://sys.stderr",
                "filters": ["type_only"],
            }
        },
        "loggers": {
            "uvicorn": {"handlers": ["stderr"], "level": "WARNING", "propagate": False},
            "uvicorn.error": {"level": "WARNING", "filters": ["type_only"]},
            "uvicorn.access": {"handlers": [], "level": "WARNING", "propagate": False},
            "onthat": {
                "handlers": ["stderr"],
                "level": "INFO",
                "propagate": False,
                "filters": ["type_only"],
            },
        },
    }


def _server(app: object, listener: Listener) -> _Server:
    config = uvicorn.Config(
        app,
        host=listener.host,
        port=listener.port,
        access_log=False,  # request lines can carry tokens
        lifespan="off",
        server_header=False,
        log_level="warning",
        log_config=_log_config(),
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
        # The dev identity header is trusted only from 127.0.0.1, and Caddy connects from
        # there: honouring X-Forwarded-For would let a remote request claim to be local.
        proxy_headers=False,
        forwarded_allow_ips="",
    )
    return _Server(config)


def serve(
    cfg: HubConfig, *, assistant_factory: Callable[[Store, HubConfig], object] | None = None
) -> int:
    from onthat.hub.api import build_api_app
    from onthat.hub.iap import IapVerifier
    from onthat.hub.linear import writer_for

    store = Store(cfg.db_path)
    clock = _utcnow
    pages = cfg.dev or cfg.iap_audience is not None  # the only place its answers show
    wanted = assistant_factory if cfg.assistant and pages else None
    assistant = wanted(store, cfg) if wanted else None
    writer = writer_for(store, cfg, clock=clock)
    wake = asyncio.Event()  # a push wakes maintenance, so Linear gets it without waiting a tick
    servers = []
    for listener in plan_listeners(cfg):
        if listener.name == "api":
            extra = list(getattr(assistant, "api_routes", []))
            app = build_api_app(
                store,
                cfg,
                clock=clock,
                extra_routes=extra,
                on_put=wake.set,
                onthat_commit=deployed_commit_reader(),
            )
        elif listener.name == "web":
            from onthat.hub.web import build_web_app

            verifier = IapVerifier(cfg.iap_audience, cfg.domains) if cfg.iap_audience else None
            app = build_web_app(store, cfg, clock=clock, verifier=verifier, assistant=assistant)
        else:
            print(
                "onthat hub serve: the shared database is up; the web pages are off "
                "(no iap_audience in the config)" + (", so the assistant is off" * cfg.assistant),
                file=sys.stderr,
            )
            app = _healthz_app()
        servers.append(_server(app, listener))
    # What is held from a repo never sent to Onthat goes before anything is served. Logged after
    # _server set up logging, the count only.
    if cfg.never_share and (purged := store.purge_repos(cfg.never_share)):
        log.info("never_share: deleted %d stored item(s)", purged)
    asyncio.run(_run(servers, store, cfg, clock, assistant, writer, wake))
    return 0


async def _run(
    servers: list,
    store: Store,
    cfg: HubConfig,
    clock: Callable[[], datetime],
    assistant: object,
    writer: object = None,
    wake: asyncio.Event | None = None,
) -> None:
    from onthat.hub.linear import TICKETS_EVERY

    stop = asyncio.Event()
    wake = wake or asyncio.Event()
    # with Linear tickets on, every TICKETS_EVERY, so members' open tickets are read in time
    tickets = writer is not None and cfg.linear is not None and cfg.linear.tickets
    tick_s = TICKETS_EVERY.total_seconds() if tickets else TICK_S
    loop = asyncio.get_running_loop()
    tasks: list[asyncio.Task] = []  # the maintenance task, once it exists

    def shut_down() -> None:
        stop.set()
        wake.set()
        for server in servers:
            server.should_exit = True
        for task in tasks:  # an overlaps run in flight: its cancellation kills the child
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shut_down)

    async def maintain() -> None:
        last_day = None
        while not stop.is_set():
            wake.clear()  # a push from here on wakes the next pass
            last_day = maintenance_tick(store, cfg, clock(), last_day)
            if writer is not None:  # hub+linear only
                try:
                    await asyncio.to_thread(writer.run)
                except Exception as exc:  # retried on the next tick
                    log.error("linear failed (%s)", type(exc).__name__)
            refresh = getattr(assistant, "refresh_overlaps", None)
            if refresh is not None:
                try:
                    await refresh()
                except Exception as exc:  # the core keeps running without the assistant
                    log.error("overlaps failed (%s)", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), tick_s)  # shut_down sets it too

    task = asyncio.create_task(maintain())
    tasks.append(task)
    try:
        await asyncio.gather(*(server.serve() for server in servers))
    finally:
        shut_down()
        await asyncio.wait({task})  # until the cancellation has run its course


def run_serve(
    args: argparse.Namespace,
    *,
    assistant_factory: Callable[[Store, HubConfig], object] | None = None,
) -> int:
    """`onthat hub serve --config PATH [--dev]`: load the config, then serve."""
    try:
        cfg = load_config(args.config, dev=args.dev)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        # load_config's own ValueErrors name the key, never its value
        why = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"onthat hub serve: cannot load {args.config} ({why})", file=sys.stderr)
        return EXIT_BAD_CONFIG
    return serve(cfg, assistant_factory=assistant_factory)
