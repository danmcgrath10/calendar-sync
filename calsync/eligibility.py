"""Should a source event produce Busy copies? (spec §6)"""
from __future__ import annotations

from datetime import datetime, timezone

from dateutil import rrule

from .model import Calendar
from .tagging import is_managed, parse_time

COPYABLE_TYPES = frozenset({"default", "fromGmail"})


def is_all_day(event: dict) -> bool:
    return "date" in (event.get("start") or {})


def _self_attendee(event: dict) -> dict | None:
    for a in event.get("attendees") or []:
        if a.get("self"):
            return a
    return None


def series_last_end(event: dict) -> datetime | None:
    """End of the last occurrence of a recurring master, or None if unbounded/unknown."""
    lines = event.get("recurrence") or []
    rrules = [l for l in lines if l.upper().startswith("RRULE")]
    if any("UNTIL=" not in r.upper() and "COUNT=" not in r.upper() for r in rrules):
        return None
    start, end = event.get("start") or {}, event.get("end") or {}
    try:
        if "dateTime" in start:
            dtstart = parse_time(start)
            duration = parse_time(end) - dtstart
        else:
            dtstart = datetime.fromisoformat(start["date"])
            duration = datetime.fromisoformat(end["date"]) - dtstart
        rset = rrule.rrulestr("\n".join(lines), dtstart=dtstart, forceset=True)
        occurrences = list(rset)
        if not occurrences:
            return datetime.min.replace(tzinfo=timezone.utc)
        last = occurrences[-1] + duration
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return last
    except Exception:  # unparseable -> treat as ongoing (keeps copies; never deletes)
        return None


def has_ended(event: dict, now: datetime) -> bool:
    if event.get("recurrence"):
        last = series_last_end(event)
        return last is not None and last <= now
    end = parse_time(event.get("end"))
    return end is not None and end <= now


def eligibility(event: dict, cal: Calendar, now: datetime) -> tuple[bool, str]:
    """Return (eligible, reason). Reason is 'ok' when eligible."""
    if is_managed(event):
        return False, "managed"
    if event.get("status") == "cancelled":
        return False, "cancelled"
    if event.get("transparency") == "transparent":
        return False, "free"
    etype = event.get("eventType", "default")
    if etype not in COPYABLE_TYPES:
        return False, f"type:{etype}"
    if cal.skip_all_day and is_all_day(event):
        return False, "all_day"
    me = _self_attendee(event)
    if me is not None:
        if me.get("responseStatus") == "declined":
            return False, "declined"
    elif event.get("attendees"):
        # Others' meeting on a shared calendar that I'm not invited to.
        if not (event.get("creator") or {}).get("self"):
            return False, "not_mine"
    else:
        if not (cal.trust_all_events or (event.get("creator") or {}).get("self")):
            return False, "not_mine"
    if has_ended(event, now):
        return False, "ended"
    return True, "ok"
