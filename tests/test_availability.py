from datetime import date, datetime, timedelta, timezone

from dateutil import tz

from calsync.availability import busy_intervals, free_windows
from calsync.engine import copy_body
from calsync.model import Calendar
from conftest import INSTALL, ev

NY = tz.gettz("America/New_York")
A = Calendar(id=1, account_id=1, provider_cal_id="a", trust_all_events=True)
B = Calendar(id=2, account_id=1, provider_cal_id="b")
WEEK = (datetime(2026, 12, 14, tzinfo=NY), datetime(2026, 12, 21, tzinfo=NY))


def busy(events, cals=(A, B)):
    return busy_intervals(list(cals), events, *WEEK, NY)


def test_recurring_expansion_respects_dst_zone_exceptions_and_skips_copies():
    master = ev("r", start="2026-10-01T09:00:00-04:00", end="2026-10-01T09:30:00-04:00",
                recurrence=["RRULE:FREQ=DAILY;COUNT=120"], summary="Standup")
    master["start"]["timeZone"] = master["end"]["timeZone"] = "America/New_York"
    moved = ev("r_20261216T140000Z", start="2026-12-16T15:00:00-05:00", end="2026-12-16T15:30:00-05:00",
               recurringEventId="r", originalStartTime={"dateTime": "2026-12-16T09:00:00-05:00"}, summary="Standup (moved)")
    cancelled = {"id": "r_20261217T140000Z", "status": "cancelled", "recurringEventId": "r",
                 "originalStartTime": {"dateTime": "2026-12-17T09:00:00-05:00"}}
    copy = copy_body(INSTALL, A, ev("x"), B)
    out = busy({1: [master, moved, cancelled], 2: [copy]})
    standups = [b for b in out if b.summary == "Standup"]
    assert len(standups) == 5  # 7 days - moved - cancelled
    assert all(b.start.astimezone(NY).hour == 9 for b in standups)
    assert any(b.summary == "Standup (moved)" and b.start.astimezone(NY).hour == 15 for b in out)
    assert all(b.calendar_id == 1 for b in out)  # the Busy copy on B is not double counted


def test_filters_match_sync_rules_but_show_focus_time():
    out = busy({1: [ev("f", start="2026-12-15T15:00:00Z", end="2026-12-15T16:00:00Z", transparency="transparent"),
                    ev("d", start="2026-12-15T15:00:00Z", end="2026-12-15T16:00:00Z",
                       attendees=[{"email": "me", "self": True, "responseStatus": "declined"}]),
                    ev("ft", start="2026-12-15T17:00:00Z", end="2026-12-15T18:00:00Z", eventType="focusTime")],
                2: [ev("mom", start="2026-12-15T15:00:00Z", end="2026-12-15T16:00:00Z", creator={"email": "mom"})]})
    assert [(b.summary, b.kind) for b in out] == [(None or "(busy)", "focus")]


def test_all_day_and_free_windows():
    allday = ev("ad")
    allday["start"], allday["end"] = {"date": "2026-12-15"}, {"date": "2026-12-16"}
    meeting = ev("m", start="2026-12-15T10:00:00-05:00", end="2026-12-15T11:00:00-05:00")
    out = busy({1: [allday, meeting]})
    assert any(b.all_day for b in out)
    gaps = free_windows(out, date(2026, 12, 15), NY)
    assert [(g[0].hour, g[1].hour) for g in gaps] == [(8, 10), (11, 20)]


def test_free_windows_not_before_now():
    gaps = free_windows([], date(2026, 12, 15), NY, not_before=datetime(2026, 12, 15, 13, 0, tzinfo=NY))
    assert [(g[0].hour, g[1].hour) for g in gaps] == [(13, 20)]
    assert free_windows([], date(2026, 12, 15), NY, not_before=datetime(2026, 12, 15, 21, 0, tzinfo=NY)) == []
