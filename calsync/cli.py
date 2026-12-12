"""calsync command line."""
from __future__ import annotations

import argparse
import json
import logging
import sys

from .context import build
from .purge import purge
from .sync import current_plan, pull, refresh_calendars


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="calsync")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="web UI + scheduler on 127.0.0.1")
    r = sub.add_parser("run", help="one sync run now")
    g = r.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="force dry-run for this run")
    g.add_argument("--live", action="store_true", help="force live for this run (still subject to allowlist/breaker)")
    r.add_argument("--allow-bulk", action="store_true", help="bypass the circuit breaker for this run")
    sub.add_parser("plan", help="pull changes and print the plan without writing")
    pg = sub.add_parser("purge", help="delete everything this install created")
    pg.add_argument("--calendar", type=int, help="only copies on/from this calendar row id")
    pg.add_argument("--yes", action="store_true", help="actually delete (default is a dry-run listing)")
    sub.add_parser("status", help="mode, calendars, last runs")
    sub.add_parser("clear-halt", help="resume after a loop-detection halt")
    sub.add_parser("notify-test", help="send a test alert to CALSYNC_NTFY_URL")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ctx = build()

    if args.cmd == "serve":
        import uvicorn

        from .web.app import create_app

        # proxy_headers=False: tailscale serve connects from loopback with X-Forwarded-For;
        # the loopback check must see the real peer, and identity comes from Tailscale-User-Login.
        uvicorn.run(create_app(ctx), host="127.0.0.1", port=ctx.settings.port, log_level="info", proxy_headers=False)
        return 0
    if args.cmd == "run":
        dry = True if args.dry_run else False if args.live else None
        res = ctx.run(dry_run=dry, allow_bulk=args.allow_bulk)
        print(json.dumps({"dry_run": res.dry_run, "planned": res.planned, "applied": res.applied, "errors": res.errors}, indent=2))
        return 1 if res.errors else 0
    if args.cmd == "plan":
        refresh_calendars(ctx.store, ctx.provider)
        pull(ctx.store, ctx.provider)
        plan = current_plan(ctx.store)
        names = {c.id: c.name for c in ctx.store.calendars()}
        for a in plan.actions:
            print(f"{type(a).__name__:15} {names.get(a.calendar_id, a.calendar_id):25} {a.event_id}")
        print(json.dumps(plan.summary()))
        return 0
    if args.cmd == "purge":
        victims = purge(ctx.store, ctx.provider, ctx.settings, calendar_id=args.calendar, dry_run=not args.yes)
        names = {c.id: c.name for c in ctx.store.calendars()}
        for cal_id, eid in victims:
            print(f"{'deleted' if args.yes else 'would delete'} {names.get(cal_id, cal_id)} {eid}")
        print(f"{len(victims)} event(s)")
        if args.yes:
            ctx.store.set_setting("dry_run", "1")
            print("mode set to dry-run so copies are not recreated")
        return 0
    if args.cmd == "status":
        print(f"install: {ctx.store.install_id}\nmode: {'dry-run' if ctx.store.dry_run else 'LIVE'}\nhalted: {ctx.store.get_setting('halted')}")
        print(f"write allowlist: {ctx.settings.write_allowlist}")
        for c in ctx.store.calendar_rows():
            print(f"  [{c['id']}] {c['name']} ({c['account_email']}) access={c['access_role']} role={c['role']} enabled={bool(c['enabled'])} err={c['last_error']}")
        for r in ctx.store.recent_runs(5):
            print(f"  run {r['id']} {r['started_at']} {'dry' if r['dry_run'] else 'live'} {r['status']} planned={r['planned']} errors={r['errors']}")
        return 0
    if args.cmd == "notify-test":
        if not ctx.settings.ntfy_url:
            print("CALSYNC_NTFY_URL is not set")
            return 2
        from .notify import send
        send(ctx.settings.ntfy_url, "calsync test alert", "Alerts are working. You'll get one when a sync run fails, pauses or halts.", tags="calendar")
        print("sent")
        return 0
    if args.cmd == "clear-halt":
        ctx.store.set_setting("halted", None)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
