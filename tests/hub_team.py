"""A synthetic team in a hub store, for the assistant tests: invented names and work only."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

from onthat.hub.config import HubConfig
from onthat.hub.store import Device, Store
from onthat.shared import Item

NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
TODAY = date(2026, 10, 5)
APP = "Mobile app"
# fmt: off
LOGIN = Item("a2a2a2a2a2a2a2a2", "Fix the login loop in the admin console", "", "Admin console",
             None, "2026-10-02")
GRID = Item("a1a1a1a1a1a1a1a1", "Cache thumbnail images in the asset grid",
            "Adds an LRU cache in the asset API so the grid stops refetching thumbnails on scroll.",
            APP, "acme/mobile", "2026-10-05")
THUMBS = Item("b1b1b1b1b1b1b1b1", "Add an in-memory cache for asset thumbnails",
              "Keeps decoded thumbnails in memory for the gallery grid.", APP,
              "acme/mobile", "2026-10-04")
EARLIER = Item("e1e1e1e1e1e1e1e1", "Retry failed webhooks in the queue worker", "", APP,
               "acme/mobile", "2026-09-20",
               pack="Kept retries in the queue worker: the API-side version double-charged.")
# fmt: on
TEAM = (("dana@example.test", "Dana", [GRID, LOGIN]), ("ben@example.test", "Ben", [THUMBS]))


def hub_config(tmp_path: Path, **overrides) -> HubConfig:
    defaults = {
        "timezone": "UTC",
        "assistant_workdir": tmp_path / "assistant",
        "anthropic_api_key": "hub-key",
    }
    return HubConfig(db_path=tmp_path / "hub.db", **(defaults | overrides))


def make_team(db: Path) -> tuple[Store, dict[str, Device]]:
    """Dana shares GRID and LOGIN, Ben shares THUMBS; returns the store and their devices."""
    store = Store(db)
    devices = {}
    for email, name, items in TEAM:
        member = store.add_member(email, name, read_only=False, today=TODAY)
        token, _ = store.redeem_join_code(store.create_join_code(member.id, NOW), "machine 1", NOW)
        devices[name] = store.device_for_token(token, TODAY)
        store.put_items(devices[name], items, [], TODAY)
    return store, devices
