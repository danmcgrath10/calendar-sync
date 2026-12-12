from datetime import datetime, timezone

import pytest

from calsync.config import Settings
from calsync.executor import BreakerTripped, Limits, WriteGuard, execute
from calsync.model import Delete, Plan
from calsync.providers.fake import FakeProvider
from calsync.purge import purge
from calsync.store import Store
from calsync.sync import current_plan, run_once
from conftest import NOW, ev


@pytest.fixture
def env(tmp_path):
    store = Store(":memory:")
    personal = FakeProvider({"me@gmail.com": "owner", "family": "writer", "test-a": "owner"})
    friends = FakeProvider({"friends": "owner", "readonly": "reader"})
    a1 = store.upsert_account("google", "me@gmail.com")
    a2 = store.upsert_account("google", "me2@gmail.com")
    ids = {
        "me": store.add_calendar(a1, "me@gmail.com", "Personal", "owner", trust_all_events=True),
        "family": store.add_calendar(a1, "family", "Mom & sister", "writer"),
        "friends": store.add_calendar(a2, "friends", "Friends", "owner"),
        "readonly": store.add_calendar(a2, "readonly", "RO", "reader"),
    }
    store.set_setting("dry_run", "0")
    provs = {a1: personal, a2: friends}
    settings = Settings(write_allowlist=None)
    return store, provs, settings, ids, personal, friends


def run(env, **kw):
    store, provs, settings, *_ = env
    return run_once(store, provs.__getitem__, settings, now=NOW, **kw)


def total_writes(*ps):
    return sum(len(p.writes) for p in ps)


def test_convergence_two_runs_zero_actions(env):
    store, provs, settings, ids, personal, friends = env
    personal.put("me@gmail.com", ev("p1"))
    personal.put("me@gmail.com", ev("p2", start="2026-12-07T17:00:00Z", end="2026-12-07T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"]))
    friends.put("friends", ev("f1", start="2026-12-16T10:00:00Z", end="2026-12-16T11:00:00Z"))
    friends.put("readonly", ev("ro1", start="2026-12-17T10:00:00Z", end="2026-12-17T11:00:00Z"))
    r1 = run(env)
    assert not r1.errors
    # p1, p2 -> family, friends ; f1 -> me, family ; ro1 -> me, family, friends
    assert r1.planned["insert"] == 2 + 2 + 2 + 3
    for i in range(3):
        before = total_writes(personal, friends)
        r = run(env)
        assert sum(r.planned.values()) == 0, (i, r.planned, r.log)
        assert total_writes(personal, friends) == before
    # Nothing ever lands on the read-only calendar.
    assert all(w[1] != "readonly" for w in friends.writes)


def test_edit_move_cancel_recurring_flow(env):
    store, provs, settings, ids, personal, friends = env
    personal.put("me@gmail.com", ev("r", start="2026-12-07T17:00:00Z", end="2026-12-07T18:00:00Z", recurrence=["RRULE:FREQ=WEEKLY"]))
    run(env)
    personal.put("me@gmail.com", ev("r_20261221T170000Z", start="2026-12-21T19:00:00Z", end="2026-12-21T20:00:00Z",
                                    recurringEventId="r", originalStartTime={"dateTime": "2026-12-21T17:00:00Z"}))
    personal.put("me@gmail.com", {"id": "r_20261228T170000Z", "status": "cancelled", "recurringEventId": "r",
                                  "originalStartTime": {"dateTime": "2026-12-28T17:00:00Z"}})
    r = run(env)
    assert r.planned["patch_instance"] == 2 and r.planned["cancel_instance"] == 2
    assert sum(run(env).planned.values()) == 0
    # Whole series cancelled -> series copies deleted.
    personal.put("me@gmail.com", ev("r", status="cancelled", recurrence=["RRULE:FREQ=WEEKLY"]))
    r = run(env)
    assert r.planned["delete"] == 2
    assert sum(run(env).planned.values()) == 0


def test_dry_run_never_writes(env):
    store, provs, settings, ids, personal, friends = env
    personal.put("me@gmail.com", ev("p1"))
    r = run(env, dry_run=True)
    assert r.planned["insert"] == 2 and r.applied == 0
    assert total_writes(personal, friends) == 0
    assert store.recent_runs()[0]["dry_run"] == 1


def test_allowlist_blocks_writes_to_real_calendars(env):
    store, provs, _, ids, personal, friends = env
    personal.put("me@gmail.com", ev("p1"))
    r = run_once(store, provs.__getitem__, Settings(write_allowlist={"test-a"}), now=NOW)
    assert total_writes(personal, friends) == 0
    assert len(r.errors) == 2 and all("ALLOWLIST" in e for e in r.errors)


def test_breaker_trips_before_any_write(env):
    store, provs, _, ids, personal, friends = env
    for i in range(5):
        personal.put("me@gmail.com", ev(f"p{i}"))
    r = run_once(store, provs.__getitem__, Settings(write_allowlist=None, max_creates=3), now=NOW)
    assert r.errors and r.errors[0].startswith("breaker")
    assert total_writes(personal, friends) == 0
    r = run_once(store, provs.__getitem__, Settings(write_allowlist=None, max_creates=3), now=NOW, allow_bulk=True)
    assert not r.errors and total_writes(personal, friends) == 10


def test_sync_token_expiry_triggers_full_resync(env):
    store, provs, settings, ids, personal, friends = env
    personal.put("me@gmail.com", ev("p1"))
    run(env)
    personal.expire_tokens = True
    r = run(env)
    assert not r.errors and sum(r.planned.values()) == 0


def test_conflict_restores_cancelled_copy(env):
    store, provs, settings, ids, personal, friends = env
    personal.put("me@gmail.com", ev("p1"))
    run(env)
    copy_id = next(e for e in personal.events["family"])
    # User deletes the copy by hand; the deterministic id stays reserved (409 on insert).
    personal.delete("family", copy_id)
    r = run(env)
    assert not r.errors and r.planned["insert"] == 1
    assert personal.events["family"][copy_id]["status"] == "confirmed"


def test_purge_only_touches_our_events(env):
    store, provs, settings, ids, personal, friends = env
    personal.put("me@gmail.com", ev("p1"))
    personal.put("family", ev("mom1", creator={"email": "mom"}))
    personal.put("family", {**ev("foreign"), "extendedProperties": {"private": {"calsync": "1", "calsync_owner": "someone-else"}}})
    run(env)
    preview = purge(store, provs.__getitem__, settings, dry_run=True)
    assert len(preview) == 2 and total_writes(personal, friends) == 2  # only the inserts so far
    done = purge(store, provs.__getitem__, settings, dry_run=False)
    assert sorted(done) == sorted(preview)
    assert personal.events["family"]["mom1"]["status"] == "confirmed"
    assert personal.events["family"]["foreign"]["status"] == "confirmed"


def test_loop_invariant_halts_sync(env):
    store, provs, settings, ids, personal, friends = env
    from calsync.model import Insert, SourceRef
    managed_src = {"id": "x", "extendedProperties": {"private": {"calsync": "1"}}}
    store.upsert_events(ids["me"], [managed_src])
    plan = Plan([Insert(ids["family"], {"id": "cs00" + "a" * 32}, SourceRef(ids["me"], "x"))])
    guard = WriteGuard({ids["family"]: personal}, {ids["family"]: "family"}, dry_run=False)
    from calsync.executor import LoopDetected
    with pytest.raises(LoopDetected):
        execute(plan, guard, install=store.install_id, source_lookup=lambda r: store.get_event(r.calendar_id, r.event_id))
    assert personal.writes == []


def test_store_migrates_source_label(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE calendars (id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, provider_cal_id TEXT NOT NULL,
      name TEXT NOT NULL DEFAULT '', access_role TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'both', enabled INTEGER NOT NULL DEFAULT 1,
      skip_all_day INTEGER NOT NULL DEFAULT 1, trust_all_events INTEGER NOT NULL DEFAULT 0, sync_token TEXT, last_synced_at TEXT,
      last_error TEXT, UNIQUE(account_id, provider_cal_id));""")
    con.close()
    s = Store(db)
    a = s.upsert_account("google", "x@y")
    cid = s.add_calendar(a, "c", "C", "owner")
    s.update_calendar(cid, source_label="work")
    assert s.calendars()[0].source_label == "work"


def test_interim_label_column_is_carried_over(tmp_path):
    import sqlite3
    db = tmp_path / "c.db"
    s = Store(db)
    a = s.upsert_account("google", "me@gmail.com")
    cid = s.add_calendar(a, "x@group.calendar.google.com", "Fam", "owner")
    s.db.execute("ALTER TABLE calendars DROP COLUMN source_label")
    s.db.execute("ALTER TABLE calendars ADD COLUMN label TEXT NOT NULL DEFAULT ''")
    s.db.execute("UPDATE calendars SET label='family'")
    s.db.commit()
    c = Store(db).calendars()[0]
    assert c.source_label == "family" and c.account_email == "me@gmail.com"
