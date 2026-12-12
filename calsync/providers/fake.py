"""In-memory provider that mimics the Google Calendar semantics we rely on."""
from __future__ import annotations

import copy
import itertools
from datetime import datetime

from .base import Conflict, SyncTokenExpired


def _suffix_to_start(suffix: str) -> dict:
    if "T" in suffix:
        dt = datetime.strptime(suffix, "%Y%m%dT%H%M%SZ")
        return {"dateTime": dt.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {"date": f"{suffix[:4]}-{suffix[4:6]}-{suffix[6:]}"}


class FakeProvider:
    def __init__(self, calendars: dict[str, str] | None = None):
        # calendars: provider id -> accessRole
        self.roles = dict(calendars or {})
        self.events: dict[str, dict[str, dict]] = {c: {} for c in self.roles}
        self._seq = itertools.count(1)
        self._updated: dict[tuple[str, str], int] = {}
        self.writes: list[tuple] = []
        self.expire_tokens = False

    # --- test helpers -------------------------------------------------
    def put(self, cal: str, event: dict) -> None:
        """Simulate a human creating/editing an event in the Google UI."""
        self.events[cal][event["id"]] = copy.deepcopy(event)
        self._touch(cal, event["id"])

    def _touch(self, cal: str, eid: str) -> None:
        self._updated[(cal, eid)] = next(self._seq)

    def _check_writable(self, cal: str) -> None:
        if self.roles[cal] not in ("owner", "writer"):
            raise PermissionError(f"{cal} is read-only")

    # --- Provider -----------------------------------------------------
    def list_calendars(self) -> list[dict]:
        return [{"id": c, "summary": c, "accessRole": r} for c, r in self.roles.items()]

    def list_changes(self, cal: str, sync_token: str | None):
        if sync_token is not None and self.expire_tokens:
            self.expire_tokens = False
            raise SyncTokenExpired(cal)
        since = int(sync_token or 0)
        out = [copy.deepcopy(e) for eid, e in self.events[cal].items() if self._updated[(cal, eid)] > since]
        return out, str(max([since, *(v for (c, _), v in self._updated.items() if c == cal)]))

    def get(self, cal: str, event_id: str):
        e = self.events[cal].get(event_id)
        return copy.deepcopy(e) if e else None

    def insert(self, cal: str, body: dict) -> dict:
        self._check_writable(cal)
        body = dict(body)
        body.setdefault("id", f"g{next(self._seq):08d}")  # Google assigns ids when none is given
        body.setdefault("status", "confirmed")
        body.setdefault("creator", {"self": True})
        if body["id"] in self.events[cal]:
            raise Conflict(body["id"])
        self.writes.append(("insert", cal, body["id"]))
        self.events[cal][body["id"]] = copy.deepcopy(body)
        self._touch(cal, body["id"])
        return copy.deepcopy(body)

    def update(self, cal: str, event_id: str, body: dict) -> dict:
        self._check_writable(cal)
        self.writes.append(("update", cal, event_id))
        self.events[cal][event_id] = copy.deepcopy(body)
        self._touch(cal, event_id)
        return copy.deepcopy(body)

    def _materialize_instance(self, cal: str, event_id: str) -> dict:
        if event_id in self.events[cal]:
            return self.events[cal][event_id]
        master_id, suffix = event_id.rsplit("_", 1)
        master = self.events[cal][master_id]
        inst = {
            "id": event_id,
            "recurringEventId": master_id,
            "originalStartTime": _suffix_to_start(suffix),
            "status": "confirmed",
            "summary": master.get("summary"),
            "creator": copy.deepcopy(master.get("creator")),
            "iCalUID": master.get("iCalUID"),
            # Deliberately untagged: the engine must not rely on tag inheritance.
        }
        self.events[cal][event_id] = inst
        return inst

    def patch(self, cal: str, event_id: str, fields: dict) -> dict:
        self._check_writable(cal)
        self.writes.append(("patch", cal, event_id))
        e = self._materialize_instance(cal, event_id)
        e.update(copy.deepcopy(fields))
        self._touch(cal, event_id)
        return copy.deepcopy(e)

    def delete(self, cal: str, event_id: str) -> None:
        self._check_writable(cal)
        self.writes.append(("delete", cal, event_id))
        if event_id not in self.events[cal] and "_" in event_id:
            self._materialize_instance(cal, event_id)
        e = self.events[cal].get(event_id)
        if e is None or e.get("status") == "cancelled":
            return
        e["status"] = "cancelled"
        self._touch(cal, event_id)

    def list_tagged(self, cal: str, owner: str) -> list[dict]:
        return [
            copy.deepcopy(e) for e in self.events[cal].values()
            if e.get("status") != "cancelled" and not e.get("recurringEventId")
            and ((e.get("extendedProperties") or {}).get("private") or {}).get("calsync_owner") == owner
        ]
