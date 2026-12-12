"""Local web UI (spec §9). Bind to 127.0.0.1; expose with `tailscale serve`."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import auth
from ..context import Context
from ..lock import Busy
from ..purge import purge
from ..sync import current_plan
from . import views

log = logging.getLogger(__name__)
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _fromjson(value):
    """Template helper: decode a JSON column, falling back to the raw value."""
    try:
        return json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return value


TEMPLATES.env.filters["fromjson"] = _fromjson
TEMPLATES.env.globals["phrase"] = views.plan_phrase
TEMPLATES.env.globals["plan_text"] = views.target_phrase
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def create_app(ctx: Context, *, start_scheduler: bool = True, trusted_clients: set[str] = LOOPBACK) -> FastAPI:
    pending_oauth: dict[str, tuple[str, str | None]] = {}

    def base_url(request: Request) -> str:
        """OAuth redirect base: localhost when used on the Mac itself, else the public (tailnet) URL."""
        host = urlsplit("//" + (request.headers.get("host") or "")).hostname or ""
        if host in LOCAL_HOSTS:
            return f"http://localhost:{ctx.settings.port}"
        return ctx.settings.public_url

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        sched = None
        if start_scheduler:
            from apscheduler.schedulers.background import BackgroundScheduler

            def tick():
                try:
                    ctx.run()
                except Busy:
                    log.info("skip tick: run in progress")
                except Exception:
                    log.exception("scheduled run failed")

            sched = BackgroundScheduler()
            sched.add_job(tick, "interval", minutes=ctx.settings.interval_minutes, id="sync", max_instances=1, coalesce=True)
            sched.start()
        yield
        if sched:
            sched.shutdown(wait=False)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        client = request.client.host if request.client else ""
        if client not in trusted_clients:
            return HTMLResponse("forbidden: not loopback", status_code=403)
        host = urlsplit("//" + (request.headers.get("host") or "")).hostname or ""
        ts_user = request.headers.get("tailscale-user-login")
        if ts_user is not None:
            if ts_user not in ctx.settings.allowed_users:
                return HTMLResponse("forbidden: tailscale user not allowed", status_code=403)
        elif host not in LOCAL_HOSTS:
            return HTMLResponse("forbidden: missing tailscale identity", status_code=403)
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            if urlsplit(origin).netloc != request.headers.get("host"):
                return HTMLResponse("forbidden: cross-origin POST", status_code=403)
        return await call_next(request)

    def render(request: Request, name: str, **kw):
        return TEMPLATES.TemplateResponse(request, name, {"dry_run": ctx.store.dry_run, "halted": ctx.store.get_setting("halted"), **kw})

    def back(path: str = "/", msg: str | None = None):
        from urllib.parse import quote

        return RedirectResponse(path + (f"?msg={quote(msg)}" if msg else ""), status_code=303)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, msg: str | None = None):
        store = ctx.store
        plan = current_plan(store)
        runs = store.recent_runs(60)
        cals = store.calendars()
        next_check = None
        if runs:
            try:
                started = datetime.fromisoformat(runs[0]["started_at"])
                next_check = (started + timedelta(minutes=ctx.settings.interval_minutes)).isoformat()
            except (TypeError, ValueError):
                pass
        hour_marks = [(round((h - views.DAY_START_HOUR) / (views.DAY_END_HOUR - views.DAY_START_HOUR) * 100, 2),
                       f"{h % 12 or 12}{'a' if h < 12 else 'p'}") for h in (9, 12, 15, 18, 21)]
        def shown(c):
            return {"id": c.id, "name": c.name, "color": views.cal_color(c)}
        return render(request, "index.html", plan=plan, runs=runs, groups=views.run_groups(runs)[:12], msg=msg,
                      interval=ctx.settings.interval_minutes, next_check=next_check,
                      week=views.week(store), week_height=420, hour_marks=hour_marks,
                      sources=[shown(c) for c in cals if c.is_source], targets=[shown(c) for c in cals if c.is_target],
                      preview=views.golive(store, ctx.settings.write_allowlist),
                      allowlist_on=ctx.settings.write_allowlist is not None,
                      max_creates=ctx.settings.max_creates, max_deletes=ctx.settings.max_deletes)

    @app.post("/run")
    async def run_now(allow_bulk: str = Form("")):
        try:
            r = await run_in_threadpool(ctx.run, allow_bulk=bool(allow_bulk))
        except Busy:
            return back("/", "A run is already in progress.")
        label = "Dry run" if r.dry_run else "Run"
        return back("/", f"{label} done: planned {r.planned}, applied {r.applied}, errors {len(r.errors)}" + (f" — {r.errors[0]}" if r.errors else ""))

    @app.post("/mode")
    def set_mode(mode: str = Form(...), confirm: str = Form("")):
        if mode == "live":
            if confirm.strip() != "LIVE":
                return back("/", "Type LIVE to switch to live mode.")
            ctx.store.set_setting("dry_run", "0")
        else:
            ctx.store.set_setting("dry_run", "1")
        return back("/", f"Mode set to {mode}.")

    @app.post("/halt/clear")
    def clear_halt():
        ctx.store.set_setting("halted", None)
        return back("/", "Halt cleared.")

    # calendars --------------------------------------------------------
    @app.get("/calendars", response_class=HTMLResponse)
    def calendars(request: Request, msg: str | None = None):
        cals = ctx.store.calendars()
        rows = [dict(r) | {"color": views.cal_color(c)} for r, c in zip(ctx.store.calendar_rows(), cals)]
        return render(request, "calendars.html", rows=rows, accounts=ctx.store.accounts(), msg=msg,
                      sources=[r for r, c in zip(rows, cals) if c.is_source], targets=[r for r, c in zip(rows, cals) if c.is_target],
                      counts=views.contributions(ctx.store))

    @app.post("/calendars/{cal_id}")
    def edit_calendar(cal_id: int, role: str = Form(...), enabled: str = Form(""), skip_all_day: str = Form(""),
                      trust_all_events: str = Form(""), label: str = Form("")):
        if role not in ("source", "target", "both"):
            raise HTTPException(400, "bad role")
        ctx.store.update_calendar(cal_id, role=role, enabled=int(bool(enabled)), skip_all_day=int(bool(skip_all_day)),
                                  trust_all_events=int(bool(trust_all_events)), label=label.strip()[:40])
        return back("/calendars", "Saved. Changes apply on the next run (preview on the dashboard).")

    @app.get("/calendars/{cal_id}/remove", response_class=HTMLResponse)
    def remove_preview(request: Request, cal_id: int):
        row = next((r for r in ctx.store.calendar_rows() if r["id"] == cal_id), None)
        if row is None:
            raise HTTPException(404)
        try:
            victims = purge(ctx.store, ctx.provider, ctx.settings, calendar_id=cal_id, dry_run=True)
            error = None
        except Exception as exc:
            victims, error = [], str(exc)
        return render(request, "remove.html", row=row, victims=victims, error=error)

    @app.post("/calendars/{cal_id}/remove")
    def remove(cal_id: int, confirm: str = Form("")):
        if confirm.strip() != "REMOVE":
            return back(f"/calendars/{cal_id}/remove", "Type REMOVE to confirm.")
        deleted = purge(ctx.store, ctx.provider, ctx.settings, calendar_id=cal_id, dry_run=ctx.store.dry_run)
        if ctx.store.dry_run:
            return back("/calendars", f"Dry-run mode: would delete {len(deleted)} copies; calendar kept. Switch to live to remove.")
        ctx.store.remove_calendar(cal_id)
        return back("/calendars", f"Removed calendar and deleted {len(deleted)} copies.")

    # OAuth ------------------------------------------------------------
    @app.get("/accounts/connect")
    def connect(request: Request):
        base = base_url(request)
        try:
            url, state, verifier = auth.start_flow(ctx.settings, base)
        except FileNotFoundError as exc:
            return back("/calendars", str(exc))
        pending_oauth[state] = (base, verifier)
        return RedirectResponse(url, status_code=303)

    @app.get("/oauth/callback")
    def oauth_callback(request: Request, state: str = "", error: str | None = None):
        if error:
            hint = " (your Workspace admin likely blocks third-party apps)" if error in ("admin_policy_enforced", "access_denied") else ""
            return back("/calendars", f"Google returned '{error}'{hint}.")
        if state not in pending_oauth:
            raise HTTPException(400, "unknown OAuth state")
        base, verifier = pending_oauth.pop(state)
        callback_url = auth.redirect_uri(base) + "?" + request.url.query
        creds = auth.finish_flow(ctx.settings, base, state, verifier, callback_url)
        if not creds.refresh_token:
            return back("/calendars", "Google returned no refresh token; remove the app's access at myaccount.google.com/permissions and retry.")
        from ..providers.google import GoogleProvider

        provider = GoogleProvider(creds)
        cal_list = provider.list_calendars()
        email = next((c["id"] for c in cal_list if c.get("primary")), None)
        if not email:
            return back("/calendars", "Could not determine the account's primary calendar.")
        ctx.tokens.set(email, creds.refresh_token)
        account_id = ctx.store.upsert_account("google", email)
        ctx.forget_provider(account_id)
        return back(f"/accounts/{account_id}/pick")

    @app.get("/accounts/{account_id}/pick", response_class=HTMLResponse)
    def pick(request: Request, account_id: int):
        existing = {r["provider_cal_id"] for r in ctx.store.calendar_rows() if r["account_id"] == account_id}
        cals = ctx.provider(account_id).list_calendars()
        return render(request, "pick.html", account_id=account_id, cals=cals, existing=existing)

    @app.post("/accounts/{account_id}/pick")
    async def pick_save(request: Request, account_id: int):
        form = await request.form()
        chosen = set(form.getlist("cal"))
        cals = {c["id"]: c for c in ctx.provider(account_id).list_calendars()}
        for pid in chosen & set(cals):
            c = cals[pid]
            writable = c.get("accessRole") in ("owner", "writer")
            ctx.store.add_calendar(account_id, pid, c.get("summaryOverride") or c.get("summary", pid), c.get("accessRole", "reader"),
                                   role="both" if writable else "source", trust_all_events=bool(c.get("primary")))
            if c.get("backgroundColor"):
                row = next(r for r in ctx.store.calendar_rows() if r["account_id"] == account_id and r["provider_cal_id"] == pid)
                ctx.store.update_calendar(row["id"], color=c["backgroundColor"])
        return back("/calendars", f"Added {len(chosen)} calendar(s). Preview the plan on the dashboard before the next run.")

    # activity / purge -------------------------------------------------
    @app.get("/activity", response_class=HTMLResponse)
    def activity(request: Request):
        return render(request, "activity.html", runs=views.activity(ctx.store, ctx.store.recent_audit(300)))

    @app.get("/purge", response_class=HTMLResponse)
    def purge_preview(request: Request, msg: str | None = None):
        try:
            victims, error = purge(ctx.store, ctx.provider, ctx.settings, dry_run=True), None
        except Exception as exc:
            victims, error = [], str(exc)
        from collections import Counter

        cals = ctx.store.calendars()
        names = {c.id: c.name for c in cals}
        by_cal = Counter(names.get(cal, f"calendar {cal}") for cal, _ in victims).most_common()
        return render(request, "purge.html", victims=victims, error=error, msg=msg, by_cal=by_cal,
                      colors={c.name: views.cal_color(c) for c in cals})

    @app.post("/purge")
    def purge_all(confirm: str = Form("")):
        if confirm.strip() != "DELETE":
            return back("/purge", "Type DELETE to confirm.")
        ctx.store.set_setting("dry_run", "1")  # stop syncing so copies don't come straight back
        deleted = purge(ctx.store, ctx.provider, ctx.settings, dry_run=False)
        return back("/", f"Purged {len(deleted)} copies. Mode switched to dry-run so they aren't recreated.")

    # home-screen app ---------------------------------------------------
    static = Path(__file__).parent / "static"

    @app.get("/manifest.webmanifest")
    def manifest():
        from fastapi.responses import JSONResponse

        return JSONResponse({"name": "calsync", "short_name": "calsync", "start_url": "/", "scope": "/", "display": "standalone",
                             "background_color": "#f2f5f8", "theme_color": "#0a66c2",
                             "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                                       {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}]},
                            media_type="application/manifest+json")

    @app.get("/{name}.png", include_in_schema=False)
    def icon(name: str):
        from fastapi.responses import FileResponse

        if name not in ("icon-180", "icon-192", "icon-512"):
            raise HTTPException(404)
        return FileResponse(static / f"{name}.png", media_type="image/png", headers={"Cache-Control": "max-age=86400"})

    return app
