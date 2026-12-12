"""One sync run: refresh calendars -> pull changes -> plan -> execute -> record."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable

from .config import Settings
from .engine import plan_sync
from .executor import BreakerTripped, Limits, LoopDetected, RunResult, WriteGuard, execute
from .model import Plan, SourceRef
from .notify import maybe_alert
from .providers.base import Provider, SyncTokenExpired
from .store import Store, utcnow

log = logging.getLogger(__name__)

ProviderFactory = Callable[[int], Provider]  # account id -> provider


def refresh_calendars(store: Store, providers: ProviderFactory) -> None:
    by_account: dict[int, dict[str, dict]] = {}
    for acct in store.accounts():
        try:
            by_account[acct["id"]] = {c["id"]: c for c in providers(acct["id"]).list_calendars()}
            store.set_account_status(acct["id"], "ok")
        except Exception as exc:
            store.set_account_status(acct["id"], "error", str(exc))
    for cal in store.calendars():
        entry = by_account.get(cal.account_id, {}).get(cal.provider_cal_id)
        if cal.account_id in by_account and entry is None:
            store.update_calendar(cal.id, access_role="none", last_error="calendar no longer visible to account")
        elif entry is not None:
            changes = {}
            if entry.get("accessRole") != cal.access_role:
                changes["access_role"] = entry["accessRole"]
            if entry.get("backgroundColor") and entry["backgroundColor"] != cal.color:
                changes["color"] = entry["backgroundColor"]
            if changes:
                store.update_calendar(cal.id, **changes)


def pull(store: Store, providers: ProviderFactory) -> None:
    for row in store.calendar_rows():
        if row["access_role"] == "none":
            continue
        provider = providers(row["account_id"])
        token = row["sync_token"]
        try:
            try:
                events, next_token = provider.list_changes(row["provider_cal_id"], token)
            except SyncTokenExpired:
                store.clear_events(row["id"])
                events, next_token = provider.list_changes(row["provider_cal_id"], None)
            # Safe to persist immediately: planning is state-based, so failed writes are re-planned.
            store.upsert_events(row["id"], events)
            store.update_calendar(row["id"], sync_token=next_token, last_synced_at=utcnow(), last_error=None)
        except Exception as exc:
            log.exception("pull failed for %s", row["provider_cal_id"])
            store.update_calendar(row["id"], last_error=str(exc))


def make_guard(store: Store, providers: ProviderFactory, settings: Settings, dry_run: bool) -> WriteGuard:
    cals = store.calendars()
    return WriteGuard({c.id: providers(c.account_id) for c in cals}, {c.id: c.provider_cal_id for c in cals},
                      dry_run=dry_run, allowlist=settings.write_allowlist)


def current_plan(store: Store, now: datetime | None = None) -> Plan:
    return plan_sync(store.install_id, store.calendars(), store.events_by_calendar(), now or datetime.now(timezone.utc))


def run_once(store: Store, providers: ProviderFactory, settings: Settings, *, dry_run: bool | None = None,
             allow_bulk: bool = False, now: datetime | None = None) -> RunResult:
    dry = store.dry_run if dry_run is None else dry_run
    halted = store.get_setting("halted")
    if halted:
        r = RunResult(dry_run=dry, planned={}, errors=[f"halted: {halted} (clear it in the UI after investigating)"])
        maybe_alert(store, settings.ntfy_url, "halted", r.errors)
        return r
    run_id = store.start_run(dry)
    refresh_calendars(store, providers)
    pull(store, providers)
    plan = current_plan(store, now)
    guard = make_guard(store, providers, settings, dry)
    limits = Limits(settings.max_creates, settings.max_deletes)
    status = "ok"
    try:
        result = execute(plan, guard, install=store.install_id, limits=limits, allow_bulk=allow_bulk,
                         source_lookup=lambda ref: store.get_event(ref.calendar_id, ref.event_id))
    except BreakerTripped as exc:
        result = RunResult(dry_run=dry, planned=plan.summary(), errors=[f"breaker: {exc}"])
        status = "breaker"
    except LoopDetected as exc:
        store.set_setting("halted", f"loop detected: {exc}")
        result = RunResult(dry_run=dry, planned=plan.summary(), errors=[f"LOOP DETECTED, sync halted: {exc}"])
        status = "halted"
    for cal_id, stored in result.written:
        store.upsert_events(cal_id, [stored])
    if status == "ok" and result.errors:
        status = "partial"
    store.finish_run(run_id, planned=result.planned, applied=result.applied, errors=result.errors, status=status, log=result.log)
    maybe_alert(store, settings.ntfy_url, status, result.errors)
    return result
