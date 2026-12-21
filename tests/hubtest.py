"""A local hub for client tests: the hub's laptop API (build_api_app) behind Starlette's
TestClient, reached through a hubclient Transport, with a clock the test can move."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from starlette.testclient import TestClient

from onthat.hub.api import build_api_app
from onthat.hub.config import HubConfig
from onthat.hub.store import Store
from onthat.hubclient import HubHTTP, HubLocal, save_hub

NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)

WEBHOOKS = "Retry failed webhooks in the queue worker"
KEPT_PACK = "Kept retries in the worker."


def wire(item_id: str, headline: str = WEBHOOKS, **more) -> dict:
    """An item as a push sends it; with who and mine, as GET /v1/items returns it."""
    return {"id": item_id, "headline": headline, "details": "", "project": "Billing",
            "repo": "acme/mobile", "active_on": "2026-10-04"} | more  # fmt: skip


def kept(item_id: str, **more) -> dict:
    """Dana's kept pack as GET /v1/items returns it under "packs"."""
    found = wire(item_id, active_on="2026-07-01", pack=KEPT_PACK, who="Dana", mine=False)
    return {"item_id": found.pop("id"), **found, "left_on": "2026-07-10"} | more


class Hub:
    def __init__(self, tmp: Path, **cfg_overrides) -> None:
        self.now = NOW
        self.store = Store(tmp / "hub.db")
        cfg = HubConfig(db_path=tmp / "hub.db", dev=True, **cfg_overrides)
        self.client = TestClient(build_api_app(self.store, cfg, clock=lambda: self.now))

    def transport(
        self, method: str, path: str, body: dict | None, headers: dict[str, str]
    ) -> tuple[int, dict, dict[str, str]]:
        r = self.client.request(method, path, json=body, headers=headers)
        return r.status_code, (r.json() if r.content else {}), dict(r.headers)

    def join(self, home: Path | None, email: str, name: str) -> HubHTTP:
        """A new device for `email` (made a member if needed). With `home`, that HOME is
        joined the way `onthat hub join` leaves it."""
        member = self.store.member_by_email(email) or self.store.add_member(
            email, name, read_only=False, today=self.now.date()
        )
        code = self.store.create_join_code(member.id, self.now)
        joined = HubHTTP(self.transport).join(code, "machine 1")
        if home is not None:
            local = HubLocal("http://testserver", joined["token"], "machine 1", joined["name"])
            save_hub(home, local)
        return HubHTTP(self.transport, joined["token"])

    def tick(self, seconds: int = 31) -> None:
        """Move the hub's clock past its one-push-per-30-s limit."""
        self.now += timedelta(seconds=seconds)
