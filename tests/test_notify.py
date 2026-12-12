from calsync.config import Settings
from calsync.notify import Notifier
from calsync.providers.fake import FakeProvider
from calsync.store import Store
from calsync.sync import run_once
from conftest import NOW, ev


class Recorder(Notifier):
    def __init__(self):
        super().__init__("https://ntfy.example/topic")
        self.sent = []

    def send(self, title, message, **kw):
        self.sent.append((title, message))
        return True


def setup():
    store = Store(":memory:")
    prov = FakeProvider({"me": "owner", "fam": "writer"})
    a = store.upsert_account("google", "me")
    store.add_calendar(a, "me", "Personal", "owner", trust_all_events=True)
    store.add_calendar(a, "fam", "Family", "writer")
    store.set_setting("dry_run", "0")
    return store, prov


def test_alerts_once_per_problem_then_recovery_and_no_event_details():
    store, prov = setup()
    n = Recorder()
    for i in range(3):
        prov.put("me", ev(f"p{i}", summary=f"Secret meeting {i}"))
    tight = Settings(write_allowlist=None, max_creates=1)
    run_once(store, lambda _: prov, tight, now=NOW, notifier=n)
    run_once(store, lambda _: prov, tight, now=NOW, notifier=n)  # same problem: no repeat
    assert len(n.sent) == 1 and "Safety cap" in n.sent[0][1]
    assert "Secret" not in n.sent[0][1]
    run_once(store, lambda _: prov, Settings(write_allowlist=None), now=NOW, notifier=n, allow_bulk=True)
    assert n.sent[-1][0] == "calsync recovered" and len(n.sent) == 2
    run_once(store, lambda _: prov, Settings(write_allowlist=None), now=NOW, notifier=n)
    assert len(n.sent) == 2


def test_account_error_alerts():
    store, prov = setup()
    n = Recorder()

    class Broken(FakeProvider):
        def list_calendars(self):
            raise RuntimeError("invalid_grant: Token has been expired or revoked.")

    broken = Broken({"me": "owner", "fam": "writer"})
    run_once(store, lambda _: broken, Settings(write_allowlist=None), now=NOW, notifier=n)
    assert any("invalid_grant" in m for _, m in n.sent)


def test_disabled_notifier_is_silent():
    store, prov = setup()
    assert Notifier(None).send("t", "m") is False
    run_once(store, lambda _: prov, Settings(write_allowlist=None), now=NOW, notifier=Notifier(None))
