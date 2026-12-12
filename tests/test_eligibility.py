from dataclasses import replace

from calsync.eligibility import eligibility
from conftest import NOW, ev


def check(e, cal):
    return eligibility(e, cal, NOW)


def test_plain_event_ok(cal):
    assert check(ev("a"), cal) == (True, "ok")


def test_declined_skipped_tentative_and_needsaction_copied(cal):
    for status, ok in [("declined", False), ("tentative", True), ("needsAction", True), ("accepted", True)]:
        e = ev("a", attendees=[{"email": "me", "self": True, "responseStatus": status}, {"email": "x"}])
        assert check(e, cal)[0] is ok, status


def test_transparent_skipped(cal):
    assert check(ev("a", transparency="transparent"), cal) == (False, "free")


def test_special_event_types_skipped(cal):
    for t in ["outOfOffice", "focusTime", "workingLocation", "birthday"]:
        assert check(ev("a", eventType=t), cal) == (False, f"type:{t}")
    assert check(ev("a", eventType="fromGmail"), cal)[0]


def test_all_day_configurable(cal):
    e = ev("a")
    e["start"], e["end"] = {"date": "2026-12-15"}, {"date": "2026-12-16"}
    assert check(e, cal) == (False, "all_day")
    assert check(e, replace(cal, skip_all_day=False)) == (True, "ok")


def test_others_events_on_shared_calendar(cal):
    mine = ev("a")
    theirs = ev("b", creator={"email": "mom"})
    theirs_meeting = ev("c", creator={"email": "mom"}, attendees=[{"email": "sis"}])
    assert check(mine, cal)[0]
    assert check(theirs, cal) == (False, "not_mine")
    assert check(theirs_meeting, cal) == (False, "not_mine")
    assert check(theirs, replace(cal, trust_all_events=True))[0]


def test_ended_and_cancelled(cal):
    assert check(ev("a", start="2026-12-01T10:00:00Z", end="2026-12-01T11:00:00Z"), cal) == (False, "ended")
    assert check(ev("a", status="cancelled"), cal) == (False, "cancelled")


def test_recurring_series_end(cal):
    infinite = ev("r", start="2026-01-05T17:00:00Z", end="2026-01-05T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"])
    finished = dict(infinite, recurrence=["RRULE:FREQ=WEEKLY;UNTIL=20260301T000000Z"])
    counted = dict(infinite, recurrence=["RRULE:FREQ=WEEKLY;COUNT=100"])
    assert check(infinite, cal)[0]
    assert check(finished, cal) == (False, "ended")
    assert check(counted, cal)[0]


def test_copies_never_sources(cal):
    e = ev("a", extendedProperties={"private": {"calsync": "1"}})
    assert check(e, cal) == (False, "managed")


# Google omits creator.self / attendee.self on secondary and shared calendars.
def test_creator_matched_by_account_email(cal):
    sec = replace(cal, account_email="Me@Gmail.com")
    assert eligibility(ev("a", creator={"email": "me@gmail.com"}), sec, NOW) == (True, "ok")
    assert eligibility(ev("b", creator={"email": "mom@gmail.com"}), sec, NOW) == (False, "not_mine")


def test_attendee_matched_by_account_email(cal):
    sec = replace(cal, account_email="me@gmail.com")
    acc = ev("a", creator={"email": "mom@gmail.com"}, attendees=[{"email": "ME@gmail.com", "responseStatus": "accepted"}])
    dec = ev("b", creator={"email": "mom@gmail.com"}, attendees=[{"email": "me@gmail.com", "responseStatus": "declined"}])
    assert eligibility(acc, sec, NOW) == (True, "ok")
    assert eligibility(dec, sec, NOW) == (False, "declined")


def test_no_account_email_keeps_old_behaviour(cal):
    assert eligibility(ev("a", creator={"email": "me@gmail.com"}), cal, NOW) == (False, "not_mine")
