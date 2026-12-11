"""Delete everything this install created (spec §10). Independent of the event cache."""
from __future__ import annotations

from .config import Settings
from .store import Store
from .sync import ProviderFactory, make_guard
from .tagging import TAG_SRC, is_ours, private_props


def purge(store: Store, providers: ProviderFactory, settings: Settings, *, calendar_id: int | None = None,
          dry_run: bool = True) -> list[tuple[int, str]]:
    """Delete owner-tagged events. With calendar_id: copies ON that calendar plus copies FROM it everywhere."""
    install = store.install_id
    guard = make_guard(store, providers, settings, dry_run)
    victims: list[tuple[int, str]] = []
    for cal in store.calendars():
        if not cal.writable:
            continue
        for e in providers(cal.account_id).list_tagged(cal.provider_cal_id, install):
            if not is_ours(e, install):
                continue
            if calendar_id is None or cal.id == calendar_id or private_props(e).get(TAG_SRC) == str(calendar_id):
                victims.append((cal.id, e["id"]))
    for cal_id, eid in victims:
        guard.write("delete", cal_id, eid)
        if not dry_run:
            cached = store.get_event(cal_id, eid)
            if cached:
                cached["status"] = "cancelled"
                store.upsert_events(cal_id, [cached])
    return victims
