import pytest
from fastapi.testclient import TestClient

from calsync.config import Settings
from calsync.context import Context
from calsync.providers.fake import FakeProvider
from calsync.store import Store
from calsync.web.app import create_app
from conftest import ev


@pytest.fixture
def client(tmp_path):
    store = Store(":memory:")
    prov = FakeProvider({"me@gmail.com": "owner", "family": "writer"})
    a = store.upsert_account("google", "me@gmail.com")
    store.add_calendar(a, "me@gmail.com", "Personal", "owner", trust_all_events=True)
    store.add_calendar(a, "family", "Family", "writer")
    prov.put("me@gmail.com", ev("p1", start="2030-01-01T10:00:00Z", end="2030-01-01T11:00:00Z"))
    ctx = Context(settings=Settings(data_dir=tmp_path, allowed_users={"danny@github"}, write_allowlist=None), store=store, factory=lambda _: prov)
    app = create_app(ctx, start_scheduler=False, trusted_clients={"testclient"})
    return TestClient(app, base_url="http://localhost"), ctx, prov


def test_web_auth(client):
    c, *_ = client
    assert c.get("/").status_code == 200
    # Over the tailnet: identity header must be allowlisted.
    assert c.get("/", headers={"host": "mac.tail1.ts.net", "tailscale-user-login": "danny@github"}).status_code == 200
    assert c.get("/", headers={"host": "mac.tail1.ts.net", "tailscale-user-login": "eve@github"}).status_code == 403
    assert c.get("/", headers={"host": "mac.tail1.ts.net"}).status_code == 403


def test_post_requires_same_origin(client):
    c, ctx, _ = client
    assert c.post("/mode", data={"mode": "dry"}).status_code == 403
    r = c.post("/mode", data={"mode": "dry"}, headers={"origin": "http://evil.example"})
    assert r.status_code == 403


def test_run_now_is_dry_by_default_and_live_needs_confirmation(client):
    c, ctx, prov = client
    h = {"origin": "http://localhost"}
    r = c.post("/run", headers=h, follow_redirects=False)
    assert r.status_code == 303 and prov.writes == []
    page = c.get("/").text
    assert "would add" in page and "Going live will write" in page
    c.post("/mode", data={"mode": "live", "confirm": "nope"}, headers=h)
    assert ctx.store.dry_run
    c.post("/mode", data={"mode": "live", "confirm": "LIVE"}, headers=h)
    assert not ctx.store.dry_run
    c.post("/run", headers=h)
    assert [w[0] for w in prov.writes] == ["insert"]


def test_purge_page_and_confirm(client):
    c, ctx, prov = client
    h = {"origin": "http://localhost"}
    ctx.store.set_setting("dry_run", "0")
    c.post("/run", headers=h)
    assert "Found <strong>1</strong>" in c.get("/purge").text
    c.post("/purge", data={"confirm": "x"}, headers=h)
    assert prov.writes[-1][0] == "insert"
    c.post("/purge", data={"confirm": "DELETE"}, headers=h)
    assert prov.writes[-1][0] == "delete" and ctx.store.dry_run


def test_calendars_page_renders_and_saves(client):
    c, ctx, _ = client
    assert "Family" in c.get("/calendars").text
    cal_id = ctx.store.calendars()[1].id
    c.post(f"/calendars/{cal_id}", data={"role": "source", "enabled": "1"}, headers={"origin": "http://localhost"})
    assert ctx.store.calendars()[1].role == "source" and not ctx.store.calendars()[1].skip_all_day


def test_oauth_redirect_follows_access_host(client, monkeypatch):
    c, ctx, _ = client
    from calsync import auth

    seen = []
    monkeypatch.setattr(auth, "start_flow", lambda settings, base: (seen.append(base), ("https://accounts.google.com/x", "st", None))[1])
    object.__setattr__(ctx.settings, "public_url", "https://studio.tail1.ts.net")
    c.get("/accounts/connect", follow_redirects=False)
    c.get("/accounts/connect", headers={"host": "studio.tail1.ts.net", "tailscale-user-login": "danny@github"}, follow_redirects=False)
    assert seen == ["http://localhost:8787", "https://studio.tail1.ts.net"]


def test_pages_render_mobile_friendly(client):
    c, ctx, prov = client
    h = {"origin": "http://localhost"}
    c.post("/run", headers=h)
    for path in ("/", "/calendars", "/activity", "/purge", "/calendars/1/remove", "/accounts/1/pick"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert 'name="viewport"' in r.text
    # Audit log shows calendar names, not internal ids; run history decodes the planned summary.
    assert "Family" in c.get("/activity").text
    assert "would add 1" in c.get("/").text


def test_week_view_renders(client):
    c, ctx, prov = client
    from datetime import datetime, timedelta, timezone
    soon = datetime.now(timezone.utc) + timedelta(days=1)
    prov.put("me@gmail.com", ev("wk", start=soon.strftime("%Y-%m-%dT15:00:00Z"), end=soon.strftime("%Y-%m-%dT16:00:00Z"), summary="Dentist"))
    c.post("/run", headers={"origin": "http://localhost"})
    r = c.get("/week")
    assert r.status_code == 200 and "Dentist" in r.text and "free" in r.text
    assert c.get("/week?offset=1").status_code == 200


def test_alert_test_button_without_config(client):
    c, ctx, _ = client
    r = c.post("/alerts/test", headers={"origin": "http://localhost"})
    assert "Alerts are off" in r.text


def test_ui_speaks_plainly_and_escapes_names(client):
    c, ctx, prov = client
    h = {"origin": "http://localhost"}
    cid = ctx.store.calendars()[0].id
    ctx.store.update_calendar(cid, name="<b>Fam</b>")
    c.post("/run", headers=h)
    home = c.get("/").text
    assert "cs00" not in home  # no raw copy ids on the status page
    assert "Dry-run" in home and "Check now" in home
    cals = c.get("/calendars").text
    assert "<b>Fam</b>" not in cals and "&lt;b&gt;Fam&lt;/b&gt;" in cals
    assert "Both ways" in cals and "busy on" in cals
    act = c.get("/activity").text
    assert "would be added on" in act


def test_quiet_runs_collapse(client):
    c, ctx, prov = client
    h = {"origin": "http://localhost"}
    c.post("/run", headers=h)
    ctx.store.set_setting("dry_run", "0")
    for _ in range(3):
        c.post("/run", headers=h, data={"allow_bulk": "1"})
    assert "2 checks since" in c.get("/").text


def test_home_screen_app_assets(client):
    c, _, _ = client
    m = c.get("/manifest.webmanifest")
    assert m.status_code == 200 and m.json()["display"] == "standalone"
    assert c.get("/icon-180.png").headers["content-type"] == "image/png"
    assert c.get("/evil.png").status_code == 404
