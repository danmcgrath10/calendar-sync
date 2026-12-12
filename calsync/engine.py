"""Pure sync planner: cached calendar state -> Plan (spec §7.3).

Desired managed events are keyed by deterministic id, so the plan is a diff of
desired vs. the *actual* managed events found in the cache. No mapping table
can drift, and hand-deleted/edited copies are repaired on the next run.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .eligibility import eligibility, has_ended
from .model import (
    Calendar,
    CancelInstance,
    Delete,
    Insert,
    PatchInstance,
    Plan,
    SourceRef,
    Update,
)
from .tagging import copy_event_id, instance_id, is_managed, is_ours, parse_time, private_props, tags

BUSY = "Busy"


def _time(t: dict) -> dict:
    return {k: t[k] for k in ("dateTime", "date", "timeZone") if k in t}


def copy_title(src_cal: Calendar) -> str:
    label = (src_cal.label or "").strip()
    return f"{BUSY} ({label})" if label else BUSY


def copy_body(install: str, src_cal: Calendar, src: dict, target: Calendar) -> dict:
    body = {
        "id": copy_event_id(install, src_cal.id, src["id"], target.id),
        "summary": copy_title(src_cal),
        "visibility": "private",
        "transparency": "opaque",
        "status": "confirmed",
        "reminders": {"useDefault": False, "overrides": []},
        "start": _time(src["start"]),
        "end": _time(src["end"]),
        "extendedProperties": {"private": tags(install, src_cal.id, src["id"])},
    }
    if src.get("recurrence"):
        body["recurrence"] = list(src["recurrence"])
    return body


def _same_time(a: dict | None, b: dict | None, *, check_tz: bool = False) -> bool:
    if not a or not b:
        return a == b
    if ("date" in a) != ("date" in b):
        return False
    if "date" in a:
        return a["date"] == b["date"]
    if parse_time(a) != parse_time(b):
        return False
    return not check_tz or a.get("timeZone") == b.get("timeZone")


def differs(actual: dict, body: dict) -> bool:
    recurring = bool(body.get("recurrence"))
    if actual.get("status", "confirmed") != "confirmed":
        return True
    for k in ("summary", "visibility", "transparency"):
        if actual.get(k, _defaults.get(k)) != body[k]:
            return True
    if not _same_time(actual.get("start"), body["start"], check_tz=recurring):
        return True
    if not _same_time(actual.get("end"), body["end"], check_tz=recurring):
        return True
    if list(actual.get("recurrence") or []) != list(body.get("recurrence") or []):
        return True
    if actual.get("attendees") or actual.get("location") or actual.get("description"):
        return True
    props = private_props(actual)
    return any(props.get(k) != v for k, v in body["extendedProperties"]["private"].items())


_defaults = {"visibility": "default", "transparency": "opaque"}


@dataclass
class _Desired:
    kind: str  # event | patch | cancel
    source: SourceRef
    body: dict | None = None
    start: dict | None = None
    end: dict | None = None
    original: tuple[dict, dict] | None = None  # series slot times, for patch no-op detection


def _original_slot(master: dict, original_start: dict) -> tuple[dict, dict]:
    if "date" in original_start:
        ms = datetime.fromisoformat(master["start"]["date"])
        me = datetime.fromisoformat(master["end"]["date"])
        os_ = datetime.fromisoformat(original_start["date"])
        return {"date": original_start["date"]}, {"date": (os_ + (me - ms)).date().isoformat()}
    dur = parse_time(master["end"]) - parse_time(master["start"])
    os_ = parse_time(original_start)
    return {"dateTime": original_start["dateTime"]}, {"dateTime": (os_ + dur).isoformat()}


def plan_sync(install: str, calendars: list[Calendar], events: dict[int, list[dict]], now: datetime) -> Plan:
    cal_by_id = {c.id: c for c in calendars}
    targets = [c for c in calendars if c.is_target]

    # iCalUIDs of real (non-managed) events per calendar, for same-meeting dedupe.
    real_uids: dict[int, set[str]] = {
        c.id: {e["iCalUID"] for e in events.get(c.id, []) if e.get("iCalUID") and e.get("status") != "cancelled" and not is_managed(e)}
        for c in calendars
    }

    desired: dict[tuple[int, str], _Desired] = {}

    for src_cal in calendars:
        if not src_cal.is_source:
            continue
        evs = events.get(src_cal.id, [])
        masters = {e["id"]: e for e in evs if e.get("recurrence") and not is_managed(e)}

        def fan_out(src: dict) -> list[Calendar]:
            uid = src.get("iCalUID")
            return [t for t in targets if t.id != src_cal.id and not (uid and uid in real_uids.get(t.id, set()))]

        for e in evs:
            if is_managed(e):
                continue
            ref = SourceRef(src_cal.id, e["id"])
            rid = e.get("recurringEventId")
            if not rid:
                if eligibility(e, src_cal, now)[0]:
                    for t in fan_out(e):
                        body = copy_body(install, src_cal, e, t)
                        desired[(t.id, body["id"])] = _Desired("event", ref, body=body)
                continue

            # Exception (modified or cancelled instance) of a recurring series.
            orig = e.get("originalStartTime")
            if not orig:
                continue
            slot_end = parse_time(e.get("end")) or parse_time(orig)
            if slot_end is not None and slot_end <= now and (parse_time(orig) or now) <= now:
                continue  # past instance: leave alone
            master = masters.get(rid)
            master_ok = master is not None and eligibility(master, src_cal, now)[0]
            inst_ok = e.get("status") != "cancelled" and eligibility(e, src_cal, now)[0]
            if master_ok:
                for t in fan_out(master):
                    mid = copy_event_id(install, src_cal.id, master["id"], t.id)
                    iid = instance_id(mid, orig)
                    if inst_ok:
                        desired[(t.id, iid)] = _Desired(
                            "patch", ref, start=_time(e["start"]), end=_time(e["end"]),
                            original=_original_slot(master, orig),
                        )
                    else:
                        desired[(t.id, iid)] = _Desired("cancel", ref)
            elif inst_ok and master is not None and master.get("status") != "cancelled":
                # Series not copied (e.g. declined) but this one instance is: standalone copy.
                # (A deleted series takes its exceptions with it, even if Google still lists them.)
                for t in fan_out(e):
                    body = copy_body(install, src_cal, e, t)
                    body.pop("recurrence", None)
                    desired[(t.id, body["id"])] = _Desired("event", ref, body=body)

    # Actual managed events owned by this install.
    actual: dict[tuple[int, str], dict] = {}
    for c in calendars:
        evs = events.get(c.id, [])
        our_ids = {e["id"] for e in evs if is_ours(e, install)}
        for e in evs:
            # Instance exceptions of our copy series may come back without our tags
            # (cancelled instances are minimal), so attribute them via their master.
            if e["id"] in our_ids or e.get("recurringEventId") in our_ids:
                actual[(c.id, e["id"])] = e

    inserts, updates, instances, deletes = [], [], [], []
    for (cal_id, eid), d in desired.items():
        a = actual.get((cal_id, eid))
        if d.kind == "event":
            if a is None or a.get("status") == "cancelled":
                inserts.append(Insert(cal_id, d.body, d.source))
            elif differs(a, d.body):
                updates.append(Update(cal_id, eid, d.body, d.source))
        elif d.kind == "patch":
            if a is None or a.get("status") == "cancelled":
                if not (_same_time(d.start, d.original[0]) and _same_time(d.end, d.original[1])) or a is not None:
                    instances.append(PatchInstance(cal_id, eid, d.start, d.end, d.source))
            elif not (_same_time(a.get("start"), d.start) and _same_time(a.get("end"), d.end)):
                instances.append(PatchInstance(cal_id, eid, d.start, d.end, d.source))
        elif d.kind == "cancel":
            if a is None or a.get("status") != "cancelled":
                instances.append(CancelInstance(cal_id, eid, d.source))

    for (cal_id, eid), a in actual.items():
        if (cal_id, eid) in desired or a.get("status") == "cancelled" or a.get("recurringEventId"):
            continue
        cal = cal_by_id[cal_id]
        if not cal.writable or has_ended(a, now):
            continue  # can't touch, or a past copy we deliberately keep
        deletes.append(Delete(cal_id, eid, reason="not desired"))

    return Plan(actions=[*inserts, *updates, *instances, *deletes])
