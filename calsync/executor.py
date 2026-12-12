"""Applies a Plan through a WriteGuard (spec §3, §5)."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable

from .model import CancelInstance, Delete, Insert, PatchInstance, Plan, SourceRef, Update
from .providers.base import Conflict, Provider
from .tagging import is_managed, is_ours, looks_like_copy_id

log = logging.getLogger(__name__)


class BreakerTripped(Exception):
    pass


class LoopDetected(Exception):
    pass


class WriteRefused(Exception):
    pass


@dataclass(frozen=True)
class Limits:
    max_creates: int = 150
    max_deletes: int = 50


@dataclass
class RunResult:
    dry_run: bool
    planned: dict[str, int]
    applied: int = 0
    errors: list[str] = field(default_factory=list)
    log: list[dict] = field(default_factory=list)
    written: list[tuple[int, dict]] = field(default_factory=list)  # (calendar row id, event as stored)
    status: str = ""


class WriteGuard:
    """The only path to mutating provider calls. Dry-run and allowlist are enforced here."""

    def __init__(self, providers: dict[int, Provider], cal_pids: dict[int, str], *, dry_run: bool,
                 allowlist: set[str] | None = None):
        self.providers = providers  # calendar row id -> provider for its account
        self.cal_pids = cal_pids  # calendar row id -> provider calendar id
        self.dry_run = dry_run
        self.allowlist = allowlist

    def _target(self, cal_id: int) -> tuple[Provider, str]:
        pid = self.cal_pids[cal_id]
        if self.allowlist is not None and pid not in self.allowlist:
            raise WriteRefused(f"calendar {pid} not in CALSYNC_WRITE_ALLOWLIST")
        return self.providers[cal_id], pid

    def get(self, cal_id: int, event_id: str) -> dict | None:
        return self.providers[cal_id].get(self.cal_pids[cal_id], event_id)

    def write(self, op: str, cal_id: int, *args):
        provider, pid = self._target(cal_id)
        if self.dry_run:
            return None
        return getattr(provider, op)(pid, *args)


def execute(plan: Plan, guard: WriteGuard, *, install: str, source_lookup: Callable[[SourceRef], dict | None],
            limits: Limits = Limits(), allow_bulk: bool = False) -> RunResult:
    result = RunResult(dry_run=guard.dry_run, planned=plan.summary())
    if not allow_bulk and (plan.creates > limits.max_creates or plan.deletes > limits.max_deletes):
        raise BreakerTripped(
            f"plan has {plan.creates} creates / {plan.deletes} deletes "
            f"(limits {limits.max_creates}/{limits.max_deletes}); re-run with allow_bulk after review"
        )

    for action in plan.actions:
        entry = {"action": type(action).__name__, "calendar_id": action.calendar_id, "event_id": action.event_id,
                 "source": getattr(getattr(action, "source", None), "event_id", None), "result": "dry-run" if guard.dry_run else "ok"}
        try:
            stored = _apply(action, guard, install, source_lookup)
            if stored is not None:
                result.written.append((action.calendar_id, stored))
            result.applied += 0 if guard.dry_run else 1
        except LoopDetected:
            entry["result"] = "loop-detected"
            result.log.append(entry)
            raise
        except Exception as exc:  # one bad action must not stop the run
            log.warning("action failed: %s %s", entry, exc)
            entry["result"] = f"error: {exc}"
            result.errors.append(f"{entry['action']} {entry['event_id']}: {exc}")
        result.log.append(entry)
    return result


def _apply(action, guard: WriteGuard, install: str, source_lookup) -> dict | None:
    if isinstance(action, (Insert, Update)):
        src = source_lookup(action.source)
        # Invariant (spec §5): never write a copy whose source is itself managed.
        if src is None or is_managed(src):
            raise LoopDetected(f"refusing to copy managed/unknown source {action.source}")
    if isinstance(action, Insert):
        try:
            return guard.write("insert", action.calendar_id, action.body)
        except Conflict:
            existing = guard.get(action.calendar_id, action.event_id)
            if existing is None or not is_ours(existing, install):
                raise WriteRefused(f"id collision with an event we don't own: {action.event_id}")
            return guard.write("update", action.calendar_id, action.event_id, action.body)
    if isinstance(action, Update):
        return guard.write("update", action.calendar_id, action.event_id, action.body)
    if isinstance(action, PatchInstance):
        if not looks_like_copy_id(action.event_id):
            raise WriteRefused(f"not a managed instance id: {action.event_id}")
        return guard.write("patch", action.calendar_id, action.event_id, {"start": action.start, "end": action.end, "status": "confirmed"})
    if isinstance(action, CancelInstance):
        if not looks_like_copy_id(action.event_id):
            raise WriteRefused(f"not a managed instance id: {action.event_id}")
        guard.write("delete", action.calendar_id, action.event_id)
        return None
    if isinstance(action, Delete):
        existing = guard.get(action.calendar_id, action.event_id)
        if existing is not None and not is_ours(existing, install):
            raise WriteRefused(f"refusing to delete event not owned by this install: {action.event_id}")
        guard.write("delete", action.calendar_id, action.event_id)
        return None
    raise TypeError(action)
