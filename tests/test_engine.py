from dataclasses import replace

from calsync.engine import copy_body, plan_sync
from calsync.model import Calendar, CancelInstance, Delete, Insert, PatchInstance, Update
from calsync.tagging import copy_event_id, instance_id
from conftest import INSTALL, NOW, ev

A = Calendar(id=1, account_id=1, provider_cal_id="a")
B = Calendar(id=2, account_id=1, provider_cal_id="b")
C = Calendar(id=3, account_id=2, provider_cal_id="c")
CALS = [A, B, C]


def plan(events, cals=CALS):
    return plan_sync(INSTALL, cals, events, NOW)


def written(p):
    """Apply inserts as if Google stored them verbatim."""
    out = {}
    for a in p.actions:
        if isinstance(a, (Insert, Update)):
            out.setdefault(a.calendar_id, []).append(dict(a.body))
    return out


def test_single_event_fans_out_to_other_calendars():
    p = plan({1: [ev("e1")]})
    assert p.summary()["insert"] == 2
    assert {a.calendar_id for a in p.actions} == {2, 3}
    body = p.actions[0].body
    assert body["summary"] == "Busy" and body["visibility"] == "private" and body["transparency"] == "opaque"
    assert body["reminders"] == {"useDefault": False, "overrides": []}
    assert "attendees" not in body and "location" not in body and "description" not in body
    assert body["extendedProperties"]["private"] == {"calsync": "1", "calsync_owner": INSTALL, "calsync_src": "1", "calsync_evt": "e1"}


def test_converged_state_plans_nothing_and_copies_are_not_sources():
    src = {1: [ev("e1")], 2: [ev("e2")], 3: []}
    w = written(plan(src))
    state = {k: src.get(k, []) + w.get(k, []) for k in (1, 2, 3)}
    assert len(plan(state)) == 0


def test_moved_event_updates_and_cancel_deletes():
    src = {1: [ev("e1")]}
    w = written(plan(src))
    moved = {1: [ev("e1", start="2026-12-16T17:00:00Z", end="2026-12-16T18:00:00Z")], **w}
    p = plan(moved)
    assert p.summary() == {"insert": 0, "update": 2, "patch_instance": 0, "cancel_instance": 0, "delete": 0}
    gone = {1: [ev("e1", status="cancelled")], **w}
    p = plan(gone)
    assert p.deletes == 2 and all(isinstance(a, Delete) for a in p.actions)


def test_hand_deleted_copy_is_recreated_and_edited_copy_reset():
    src = {1: [ev("e1")]}
    w = written(plan(src))
    w[2][0]["status"] = "cancelled"
    w[3][0]["summary"] = "Dentist"
    p = plan({**src, **w})
    assert p.summary()["insert"] == 1 and p.summary()["update"] == 1


def test_past_copies_untouched():
    old = ev("old", start="2026-12-01T10:00:00Z", end="2026-12-01T11:00:00Z")
    stale_copy = copy_body(INSTALL, A, old, B)
    p = plan({1: [], 2: [stale_copy]})
    assert len(p) == 0


def test_orphan_future_copy_deleted_but_foreign_copies_untouched():
    orphan = copy_body(INSTALL, A, ev("gone"), B)
    foreign = copy_body("other-install", A, ev("x"), B)
    p = plan({1: [], 2: [orphan, foreign]})
    assert [(a.calendar_id, a.event_id) for a in p.actions] == [(2, orphan["id"])]


def test_read_only_calendar_is_source_only_and_disabled_target_cleaned():
    ro = replace(C, access_role="reader")
    p = plan({1: [ev("e1")]}, [A, B, ro])
    assert {a.calendar_id for a in p.actions} == {2}
    copy_on_c = copy_body(INSTALL, A, ev("e1"), C)
    disabled = replace(C, enabled=False)
    p = plan({1: [ev("e1")], 3: [copy_on_c]}, [A, B, disabled])
    assert any(isinstance(a, Delete) and a.calendar_id == 3 for a in p.actions)


def test_same_meeting_dedupe_by_ical_uid():
    on_a = ev("e1", iCalUID="meeting@x")
    on_b = ev("e9", iCalUID="meeting@x")  # same invite already on B
    p = plan({1: [on_a], 2: [on_b]})
    assert {a.calendar_id for a in p.actions} == {3}


def test_recurring_exceptions():
    master = ev("r", start="2026-12-07T17:00:00Z", end="2026-12-07T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"])
    moved = ev("r_20261221T170000Z", start="2026-12-21T19:00:00Z", end="2026-12-21T20:00:00Z",
               recurringEventId="r", originalStartTime={"dateTime": "2026-12-21T17:00:00Z"})
    declined = ev("r_20261228T170000Z", start="2026-12-28T17:00:00Z", end="2026-12-28T18:00:00Z",
                  recurringEventId="r", originalStartTime={"dateTime": "2026-12-28T17:00:00Z"},
                  attendees=[{"email": "me", "self": True, "responseStatus": "declined"}])
    cancelled = {"id": "r_20270104T170000Z", "status": "cancelled", "recurringEventId": "r",
                 "originalStartTime": {"dateTime": "2027-01-04T17:00:00Z"}}
    past = ev("r_20261207T170000Z", start="2026-12-07T19:00:00Z", end="2026-12-07T20:00:00Z",
              recurringEventId="r", originalStartTime={"dateTime": "2026-12-07T17:00:00Z"})
    p = plan({1: [master, moved, declined, cancelled, past]}, [A, B])
    mid = copy_event_id(INSTALL, 1, "r", 2)
    ins = [a for a in p.actions if isinstance(a, Insert)]
    assert len(ins) == 1 and ins[0].body["id"] == mid and ins[0].body["recurrence"] == ["RRULE:FREQ=WEEKLY"]
    patches = [a for a in p.actions if isinstance(a, PatchInstance)]
    assert [(a.event_id, a.start["dateTime"]) for a in patches] == [(instance_id(mid, {"dateTime": "2026-12-21T17:00:00Z"}), "2026-12-21T19:00:00Z")]
    cancels = sorted(a.event_id for a in p.actions if isinstance(a, CancelInstance))
    assert cancels == sorted([f"{mid}_20261228T170000Z", f"{mid}_20270104T170000Z"])
    # Actions are ordered: inserts before instance ops.
    assert isinstance(p.actions[0], Insert)


def test_declined_series_with_one_accepted_instance_becomes_standalone():
    me = lambda s: [{"email": "me", "self": True, "responseStatus": s}]
    master = ev("r", start="2026-12-07T17:00:00Z", end="2026-12-07T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"], attendees=me("declined"))
    accepted = ev("r_20261221T170000Z", start="2026-12-21T17:00:00Z", end="2026-12-21T18:00:00Z",
                  recurringEventId="r", originalStartTime={"dateTime": "2026-12-21T17:00:00Z"}, attendees=me("accepted"))
    p = plan({1: [master, accepted]}, [A, B])
    assert p.summary()["insert"] == 1
    assert p.actions[0].body["id"] == copy_event_id(INSTALL, 1, "r_20261221T170000Z", 2)
    assert "recurrence" not in p.actions[0].body


def test_unchanged_exception_patch_is_noop_once_applied():
    master = ev("r", start="2026-12-07T17:00:00Z", end="2026-12-07T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"])
    same_time = ev("r_20261221T170000Z", start="2026-12-21T17:00:00Z", end="2026-12-21T18:00:00Z",
                   recurringEventId="r", originalStartTime={"dateTime": "2026-12-21T17:00:00Z"})
    p = plan({1: [master, same_time]}, [A, B])
    assert p.summary()["patch_instance"] == 0


def test_untagged_instance_exceptions_of_our_series_still_converge():
    master = ev("r", start="2026-12-07T17:00:00Z", end="2026-12-07T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"])
    moved = ev("r_20261221T170000Z", start="2026-12-21T19:00:00Z", end="2026-12-21T20:00:00Z",
               recurringEventId="r", originalStartTime={"dateTime": "2026-12-21T17:00:00Z"})
    cancelled = {"id": "r_20270104T170000Z", "status": "cancelled", "recurringEventId": "r",
                 "originalStartTime": {"dateTime": "2027-01-04T17:00:00Z"}}
    series_copy = copy_body(INSTALL, A, master, B)
    mid = series_copy["id"]
    # What Google returns for our instance edits: no extendedProperties on either.
    patched = {"id": f"{mid}_20261221T170000Z", "status": "confirmed", "recurringEventId": mid,
               "start": {"dateTime": "2026-12-21T19:00:00Z"}, "end": {"dateTime": "2026-12-21T20:00:00Z"},
               "originalStartTime": {"dateTime": "2026-12-21T17:00:00Z"}}
    gone = {"id": f"{mid}_20270104T170000Z", "status": "cancelled", "recurringEventId": mid,
            "originalStartTime": {"dateTime": "2027-01-04T17:00:00Z"}}
    p = plan({1: [master, moved, cancelled], 2: [series_copy, patched, gone]}, [A, B])
    assert len(p) == 0, p.actions


def test_source_label_is_opt_in():
    labelled = replace(A, source_label="personal")
    p = plan({1: [ev("e1")]}, [labelled, B])
    assert p.actions[0].body["summary"] == "Busy · personal"
    p = plan({1: [ev("e1")]}, [A, B])
    assert p.actions[0].body["summary"] == "Busy"
    # Changing the label later updates existing copies in place.
    w = written(plan({1: [ev("e1")]}, [A, B]))
    p = plan({1: [ev("e1")], **w}, [labelled, B])
    assert p.summary()["update"] == 1 and p.summary()["insert"] == 0


def test_exceptions_of_a_deleted_series_are_not_resurrected():
    master = ev("r", status="cancelled", recurrence=["RRULE:FREQ=WEEKLY"])
    moved = ev("r_20261221T170000Z", start="2026-12-21T19:00:00Z", end="2026-12-21T20:00:00Z",
               recurringEventId="r", originalStartTime={"dateTime": "2026-12-21T17:00:00Z"})
    assert len(plan({1: [master, moved]}, [A, B])) == 0
