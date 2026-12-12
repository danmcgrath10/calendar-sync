"""Account-email ownership on secondary calendars, copy labels, and failure alerts."""
from dataclasses import replace

import pytest

from calsync import notify
from calsync.eligibility import eligibility
from calsync.engine import copy_body, copy_title
from calsync.store import Store
from conftest import INSTALL, NOW, ev


@pytest.fixture
def secondary(cal):
    # Google omits creator.self / attendee.self on secondary and shared calendars.
    return replace(cal, account_email="Me@Gmail.com")


def test_creator_matched_by_account_email(secondary):
    e = ev("a", creator={"email": "me@gmail.com"})
    assert eligibility(e, secondary, NOW) == (True, "ok")
    assert eligibility(ev("b", creator={"email": "mom@gmail.com"}), secondary, NOW) == (False, "not_mine")


def test_attendee_matched_by_account_email(secondary):
    accepted = ev("a", creator={"email": "mom@gmail.com"}, attendees=[{"email": "me@gmail.com", "responseStatus": "accepted"}])
    declined = ev("b", creator={"email": "mom@gmail.com"}, attendees=[{"email": "me@gmail.com", "responseStatus": "declined"}])
    assert eligibility(accepted, secondary, NOW) == (True, "ok")
    assert eligibility(declined, secondary, NOW) == (False, "declined")


def test_no_account_email_keeps_old_behaviour(cal):
    assert eligibility(ev("a", creator={"email": "me@gmail.com"}), cal, NOW) == (False, "not_mine")


def test_copy_title_uses_source_label(cal):
    assert copy_title(cal) == "Busy"
    assert copy_title(replace(cal, label="  personal ")) == "Busy (personal)"
    assert copy_body(INSTALL, replace(cal, label="work"), ev("a"), replace(cal, id=2))["summary"] == "Busy (work)"


def test_label_column_round_trips_and_migrates(tmp_path):
    db = tmp_path / "c.db"
    s = Store(db)
    s.db.execute("ALTER TABLE calendars DROP COLUMN label")  # simulate a pre-label database
    s = Store(db)
    a = s.upsert_account("google", "me@gmail.com")
    cid = s.add_calendar(a, "me@gmail.com", "Personal", "owner")
    s.update_calendar(cid, label="personal")
    c = s.calendars()[0]
    assert (c.label, c.account_email) == ("personal", "me@gmail.com")


def test_alerts_only_on_state_change(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send", lambda url, title, msg, **kw: sent.append(title))
    s = Store(":memory:")
    url = "https://ntfy.example/topic"
    assert not notify.maybe_alert(s, url, "ok", [])          # ok -> ok: quiet
    assert notify.maybe_alert(s, url, "partial", ["x"])      # ok -> errors
    assert not notify.maybe_alert(s, url, "partial", ["y"])  # still errors: quiet
    assert notify.maybe_alert(s, url, "halted", [])          # errors -> halted
    assert notify.maybe_alert(s, url, "ok", [])              # recovered
    assert sent == ["calsync run had errors", "calsync halted", "calsync recovered"]


def test_alert_messages_carry_no_event_details():
    errs = ["Insert cs00abc: HttpError 500 for 'Dentist appointment'"]
    for state in ("errors", "breaker", "halted", "ok"):
        title, msg, _ = notify.describe(state, errs)
        assert "Dentist" not in title + msg and "cs00" not in title + msg


def test_alert_failure_never_raises(monkeypatch):
    def boom(*a, **k):
        raise OSError("network down")
    monkeypatch.setattr(notify, "send", boom)
    assert notify.maybe_alert(Store(":memory:"), "https://ntfy.example/t", "breaker", []) is False


def test_no_url_records_state_without_sending(monkeypatch):
    monkeypatch.setattr(notify, "send", lambda *a, **k: pytest.fail("should not send"))
    s = Store(":memory:")
    assert notify.maybe_alert(s, None, "breaker", []) is False
    assert s.get_setting(notify.STATE_KEY) == "breaker"
