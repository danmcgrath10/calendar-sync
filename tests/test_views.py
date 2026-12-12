"""View models behind the redesigned UI."""
from datetime import datetime, timezone

from calsync.store import Store
from calsync.tagging import copy_event_id
from calsync.web import views
from conftest import ev

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)  # a Monday


def _store():
    s = Store(":memory:")
    a = s.upsert_account("google", "me@gmail.com")
    src = s.add_calendar(a, "me@gmail.com", "Personal", "owner", role="source", trust_all_events=True)
    tgt = s.add_calendar(a, "work", "Work", "owner", role="target")
    return s, src, tgt


def test_week_places_singles_and_marks_copies():
    s, src, tgt = _store()
    s.upsert_events(src, [ev("a", start="2026-12-15T15:00:00Z", end="2026-12-15T16:00:00Z")])
    w = views.week(s, NOW, tz=timezone.utc)
    blocks = [b for d in w for b in d.blocks]
    assert len(blocks) == 1 and blocks[0].targets[0].placed is False
    assert w[0].today and w[1].blocks  # Tuesday column
    s.upsert_events(tgt, [{"id": copy_event_id(s.install_id, src, "a", tgt), "status": "confirmed"}])
    assert views.week(s, NOW, tz=timezone.utc)[1].blocks[0].targets[0].placed is True


def test_week_expands_series_and_applies_exceptions():
    s, src, tgt = _store()
    master = ev("r", start="2026-12-14T14:00:00Z", end="2026-12-14T15:00:00Z", recurrence=["RRULE:FREQ=DAILY;COUNT=5"])
    cancelled = {"id": "r_20261215T140000Z", "recurringEventId": "r", "status": "cancelled",
                 "originalStartTime": {"dateTime": "2026-12-15T14:00:00Z"}}
    moved = ev("r_20261216T140000Z", start="2026-12-16T18:00:00Z", end="2026-12-16T19:00:00Z",
               recurringEventId="r", originalStartTime={"dateTime": "2026-12-16T14:00:00Z"})
    s.upsert_events(src, [master, cancelled, moved])
    w = views.week(s, NOW, tz=timezone.utc)
    per_day = [len(d.blocks) for d in w]
    assert per_day == [1, 0, 1, 1, 1, 0, 0]
    assert w[2].blocks[0].start.hour == 18


def test_run_groups_collapse_quiet_runs():
    rows = [
        {"status": "ok", "planned": '{"insert": 0}', "errors": "[]", "applied": 0, "started_at": "t5"},
        {"status": "ok", "planned": '{"insert": 0}', "errors": "[]", "applied": 0, "started_at": "t4"},
        {"status": "ok", "planned": '{"insert": 2}', "errors": "[]", "applied": 2, "started_at": "t3"},
        {"status": "breaker", "planned": '{"insert": 200}', "errors": '["breaker: x"]', "applied": 0, "started_at": "t2"},
        {"status": "ok", "planned": '{}', "errors": "[]", "applied": 0, "started_at": "t1"},
    ]
    g = views.run_groups(rows)
    assert [(x.kind, x.count) for x in g] == [("quiet", 2), ("changed", 1), ("problem", 1), ("quiet", 1)]
    assert g[0].first["started_at"] == "t4" and g[0].last["started_at"] == "t5"


def test_phrases_read_naturally():
    assert views.plan_phrase({"insert": 1}) == "add 1 copy"
    assert views.plan_phrase({"insert": 1, "delete": 2}, past=True) == "added 1 copy, removed 2"
    assert views.plan_phrase({}) == "no changes"
    s = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    assert views.fmt_span(s, s.replace(hour=15, minute=30), timezone.utc) == "Tue Dec 15, 2–3:30 PM"
    assert views.fmt_span(s.replace(hour=11), s, timezone.utc) == "Tue Dec 15, 11 AM–2 PM"


def test_golive_preview_respects_allowlist():
    s, src, tgt = _store()
    s.upsert_events(src, [ev("a", start="2026-12-15T15:00:00Z", end="2026-12-15T16:00:00Z")])
    (p,) = views.golive(s, {"something-else"}, NOW)
    assert (p.name, p.add, p.allowed) == ("Work", 1, False)
    (p,) = views.golive(s, None, NOW)
    assert p.allowed


def test_repeated_identical_dry_runs_collapse():
    from calsync.web.views import run_groups
    row = lambda i: {"id": i, "status": "ok", "planned": '{"insert": 8}', "errors": "[]", "applied": 0, "dry_run": 1, "started_at": f"2026-12-12T02:0{i}:00Z"}
    gs = run_groups([row(3), row(2), row(1)])
    assert len(gs) == 1 and gs[0].count == 3 and gs[0].kind == "changed"
