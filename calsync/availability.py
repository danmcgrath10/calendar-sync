"""Expand cached calendars into concrete busy intervals (phase 2 foundation).

Read-only: used by the week view now and the scheduler later. Recurring masters
are expanded locally with dateutil (copies stay mirrored series; nothing here writes).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, tzinfo

from dateutil import rrule
from dateutil import tz as dtz

from .eligibility import eligibility
from .model import Calendar
from .tagging import is_managed, parse_time

log = logging.getLogger(__name__)

# Shown as busy in the view even though they aren't copied to other calendars.
VIEW_BUSY_REASONS = {"ok", "type:focusTime", "type:outOfOffice"}


@dataclass(frozen=True)
class Busy:
    start: datetime
    end: datetime
    calendar_id: int
    summary: str
    all_day: bool = False
    kind: str = "event"  # event | focus | ooo


def _kind(e: dict) -> str:
    return {"focusTime": "focus", "outOfOffice": "ooo"}.get(e.get("eventType", ""), "event")


def _start_end(e: dict, display_tz: tzinfo) -> tuple[datetime, datetime, bool] | None:
    s, en = e.get("start") or {}, e.get("end") or {}
    if "date" in s:
        sd, ed = date.fromisoformat(s["date"]), date.fromisoformat(en.get("date", s["date"]))
        return datetime.combine(sd, time(), display_tz), datetime.combine(ed, time(), display_tz), True
    st, et = parse_time(s), parse_time(en)
    if st is None or et is None:
        return None
    return st, et, False


def _occurrences(master: dict, window_start: datetime, window_end: datetime, display_tz: tzinfo):
    """Yield (original_start_key, start, end, all_day) for a recurring master within the window."""
    se = _start_end(master, display_tz)
    if se is None:
        return
    start, end, all_day = se
    dur = end - start
    lines = "\n".join(master.get("recurrence") or [])
    if all_day:
        dtstart = datetime.combine(start.date(), time())  # naive; all-day RRULEs use date UNTIL
        rs = rrule.rrulestr(lines, dtstart=dtstart, forceset=True)
        lo = window_start.replace(tzinfo=None) - dur
        for occ in rs.between(lo, window_end.replace(tzinfo=None), inc=True):
            occ = occ.replace(tzinfo=display_tz)
            yield occ.strftime("%Y%m%d"), occ, occ + dur, True
        return
    zone = dtz.gettz((master.get("start") or {}).get("timeZone") or "") or start.tzinfo
    dtstart = start.astimezone(zone)
    try:
        rs = rrule.rrulestr(lines, dtstart=dtstart, forceset=True)
        occs = rs.between(window_start - dur, window_end, inc=True)
    except (ValueError, TypeError):
        # e.g. a floating UNTIL with a zoned DTSTART: expand in wall time, then re-zone.
        rs = rrule.rrulestr(lines, dtstart=dtstart.replace(tzinfo=None), forceset=True, ignoretz=True)
        occs = [o.replace(tzinfo=zone) for o in rs.between((window_start - dur).astimezone(zone).replace(tzinfo=None),
                                                            window_end.astimezone(zone).replace(tzinfo=None), inc=True)]
    for occ in occs:
        yield occ.astimezone(dtz.UTC).strftime("%Y%m%dT%H%M%SZ"), occ, occ + dur, False


def _orig_key(original_start: dict) -> str:
    if "dateTime" in original_start:
        return parse_time(original_start).astimezone(dtz.UTC).strftime("%Y%m%dT%H%M%SZ")
    return original_start["date"].replace("-", "")


def busy_intervals(calendars: list[Calendar], events: dict[int, list[dict]], window_start: datetime,
                   window_end: datetime, display_tz: tzinfo) -> list[Busy]:
    out: list[Busy] = []
    for cal in calendars:
        if not cal.enabled:
            continue
        view_cal = replace(cal, skip_all_day=False)
        evs = [e for e in events.get(cal.id, []) if not is_managed(e)]
        exceptions: dict[str, dict[str, dict]] = {}
        for e in evs:
            if e.get("recurringEventId") and e.get("originalStartTime"):
                exceptions.setdefault(e["recurringEventId"], {})[_orig_key(e["originalStartTime"])] = e

        def add(e: dict, s: datetime, en: datetime, all_day: bool) -> None:
            if en > window_start and s < window_end:
                out.append(Busy(s, en, cal.id, e.get("summary") or "(busy)", all_day, _kind(e)))

        for e in evs:
            if e.get("status") == "cancelled":
                continue
            ok = eligibility(e, view_cal, window_start)[1] in VIEW_BUSY_REASONS
            if e.get("recurrence"):
                if not ok:
                    continue  # e.g. declined series; accepted single instances still appear below
                try:
                    for key, s, en, all_day in _occurrences(e, window_start, window_end, display_tz):
                        if key in exceptions.get(e["id"], {}):
                            continue  # replaced by an exception (moved or cancelled)
                        add(e, s, en, all_day)
                except Exception:
                    log.warning("could not expand recurring event %s", e.get("id"), exc_info=True)
            elif ok:
                # One-off events, and exceptions (moved/modified instances) of any series.
                se = _start_end(e, display_tz)
                if se:
                    add(e, *se)
    out.sort(key=lambda b: (b.start, b.end))
    return out


def free_windows(busy: list[Busy], day: date, display_tz: tzinfo, *, day_start: time = time(8),
                 day_end: time = time(20), min_minutes: int = 30,
                 not_before: datetime | None = None) -> list[tuple[datetime, datetime]]:
    """Gaps of at least min_minutes between day_start and day_end, ignoring all-day items."""
    lo = datetime.combine(day, day_start, display_tz)
    if not_before is not None:
        lo = max(lo, not_before)
    hi = datetime.combine(day, day_end, display_tz)
    cursor, gaps = lo, []
    for b in sorted((b for b in busy if not b.all_day and b.end > lo and b.start < hi), key=lambda b: b.start):
        if b.start > cursor and b.start - cursor >= timedelta(minutes=min_minutes):
            gaps.append((cursor, b.start))
        cursor = max(cursor, b.end)
    if hi > cursor and hi - cursor >= timedelta(minutes=min_minutes):
        gaps.append((cursor, hi))
    return gaps
