"""Live end-to-end test against real Google, confined to two throwaway calendars.

Usage (on the Mac, with CALSYNC_WRITE_ALLOWLIST set to exactly the two test calendar ids):
    .venv/bin/python scripts/live_e2e.py --source <row id of calsync-test-1> --target <row id of calsync-test-2>

Refuses to run unless:
  * the write allowlist is exactly {source, target} provider ids, and
  * no other enabled calendar is a sync target (so test events can only ever land on --target).
Every event it creates on --source is deleted again at the end (and their copies are then removed by sync).
"""
from __future__ import annotations

import argparse
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from calsync.context import build
from calsync.sync import run_once
from calsync.tagging import copy_event_id, instance_id

RESULTS: list[tuple[str, bool, str]] = []


def _inst(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  — ' + detail) if detail else ''}", flush=True)
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", type=int, required=True)
    ap.add_argument("--target", type=int, required=True)
    args = ap.parse_args()

    ctx = build()
    cals = {c.id: c for c in ctx.store.calendars()}
    src, tgt = cals[args.source], cals[args.target]
    allow = ctx.settings.write_allowlist or set()
    if allow != {src.provider_cal_id, tgt.provider_cal_id}:
        sys.exit(f"refusing: CALSYNC_WRITE_ALLOWLIST must be exactly the two test calendars, got {allow}")
    other_targets = [c.name for c in cals.values() if c.is_target and c.id not in (src.id, tgt.id)]
    if other_targets:
        sys.exit(f"refusing: other calendars are sync targets: {other_targets} (set them to source-only)")
    if not (src.is_source and tgt.is_target):
        sys.exit("refusing: --source must be a source and --target a target")

    p = ctx.provider(src.account_id)
    pt = ctx.provider(tgt.account_id)
    install = ctx.store.install_id
    tag = uuid.uuid4().hex[:6]
    created: list[str] = []

    def sync(label: str, **kw):
        r = run_once(ctx.store, ctx.provider, ctx.settings, dry_run=False, **kw)
        print(f"      sync[{label}] planned={r.planned} applied={r.applied} errors={r.errors}", flush=True)
        return r

    def copy_of(src_event_id: str) -> dict | None:
        return pt.get(tgt.provider_cal_id, copy_event_id(install, src.id, src_event_id, tgt.id))

    def at(days: int, hour: int) -> str:
        base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(days=days)
        return base.replace(hour=hour).isoformat().replace("+00:00", "Z")

    def mk(summary: str, start: str, end: str, **extra) -> dict:
        body = {"summary": f"e2e-{tag} {summary}", "start": {"dateTime": start, "timeZone": "UTC"},
                "end": {"dateTime": end, "timeZone": "UTC"}, **extra}
        e = p.insert(src.provider_cal_id, body)
        created.append(e["id"])
        return e

    sync("baseline")  # converge anything pre-existing first
    try:
        # 1. create single + recurring
        single = mk("single", at(3, 15), at(3, 16))
        rec_start = at(4, 14)
        rec = mk("weekly", rec_start, at(4, 15), recurrence=["RRULE:FREQ=WEEKLY;COUNT=6"])
        r = sync("create")
        check("create: 2 inserts, no errors", r.planned.get("insert") == 2 and not r.errors, str(r.planned))
        c = copy_of(single["id"])
        check("single copy exists and is private Busy", bool(c) and c.get("summary") == "Busy" and c.get("visibility") == "private"
              and not c.get("attendees") and not c.get("description"))
        cs = copy_of(rec["id"])
        check("recurring copy is a series with same RRULE", bool(cs) and cs.get("recurrence") == ["RRULE:FREQ=WEEKLY;COUNT=6"])

        # 2. move the single, move one instance, cancel another
        p.patch(src.provider_cal_id, single["id"], {"start": {"dateTime": at(3, 18), "timeZone": "UTC"},
                                                     "end": {"dateTime": at(3, 19), "timeZone": "UTC"}})
        orig2 = (datetime.fromisoformat(rec_start.replace("Z", "+00:00")) + timedelta(weeks=1)).isoformat().replace("+00:00", "Z")
        orig4 = (datetime.fromisoformat(rec_start.replace("Z", "+00:00")) + timedelta(weeks=3)).isoformat().replace("+00:00", "Z")
        moved_start = (datetime.fromisoformat(orig2.replace("Z", "+00:00")) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        moved_end = (datetime.fromisoformat(orig2.replace("Z", "+00:00")) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
        src_inst2 = instance_id(rec["id"], {"dateTime": orig2})
        p.patch(src.provider_cal_id, src_inst2, {"start": {"dateTime": moved_start, "timeZone": "UTC"},
                                                 "end": {"dateTime": moved_end, "timeZone": "UTC"}})
        created.append(src_inst2)  # make sure cleanup also removes the exception
        p.delete(src.provider_cal_id, instance_id(rec["id"], {"dateTime": orig4}))
        r = sync("edit")
        check("edit: 1 update, 1 patch, 1 cancel", (r.planned.get("update"), r.planned.get("patch_instance"), r.planned.get("cancel_instance")) == (1, 1, 1) and not r.errors, str(r.planned))
        c = copy_of(single["id"])
        check("moved single copy has new start", bool(c) and _inst(c["start"]["dateTime"]) == _inst(at(3, 18)), c and c["start"].get("dateTime"))
        cmid = copy_event_id(install, src.id, rec["id"], tgt.id)
        i2 = pt.get(tgt.provider_cal_id, instance_id(cmid, {"dateTime": orig2}))
        check("moved instance copy follows", bool(i2) and i2.get("status") == "confirmed"
              and _inst(i2["start"]["dateTime"]) == _inst(moved_start),
              i2 and i2["start"].get("dateTime"))
        i4 = pt.get(tgt.provider_cal_id, instance_id(cmid, {"dateTime": orig4}))
        check("cancelled instance copy is cancelled", i4 is None or i4.get("status") == "cancelled", i4 and i4.get("status"))
        r = sync("converge-1")
        check("converges after edits", sum(r.planned.values()) == 0 and not r.errors, str(r.planned))

        # 3. hand-deleted copy is restored (409 path)
        pt.delete(tgt.provider_cal_id, copy_event_id(install, src.id, single["id"], tgt.id))
        r = sync("restore")
        c = copy_of(single["id"])
        check("hand-deleted copy restored", r.planned.get("insert") == 1 and not r.errors and bool(c) and c.get("status") == "confirmed", str(r.planned))

        # 4. free/transparent -> copy removed
        p.patch(src.provider_cal_id, single["id"], {"transparency": "transparent"})
        r = sync("transparent")
        c = copy_of(single["id"])
        check("marking free deletes the copy", r.planned.get("delete") == 1 and (c is None or c.get("status") == "cancelled"), str(r.planned))

        # 5. loop guard: an event that looks like a copy (any owner) is never copied
        fake = mk("foreign-copy", at(5, 15), at(5, 16), extendedProperties={"private": {"calsync": "1", "calsync_owner": "someone-else"}})
        r = sync("loop-guard")
        check("tagged event is not copied", sum(r.planned.values()) == 0 and copy_of(fake["id"]) is None, str(r.planned))

        # 6. breaker: 3 creates with a cap of 1 -> nothing written
        bs = [mk(f"bulk{i}", at(6, 13 + i), at(6, 14 + i)) for i in range(3)]
        r = run_once(ctx.store, ctx.provider, replace(ctx.settings, max_creates=1), dry_run=False)
        print(f"      sync[breaker] planned={r.planned} applied={r.applied} errors={r.errors}")
        check("breaker blocks the run before writing", r.applied == 0 and any("breaker" in e for e in r.errors) and all(copy_of(b["id"]) is None for b in bs))
        r = sync("bulk", allow_bulk=True)
        check("allow_bulk then applies", r.planned.get("insert") == 3 and not r.errors, str(r.planned))

        # 7. whole series deleted -> series copy deleted
        p.delete(src.provider_cal_id, rec["id"])
        r = sync("delete-series")
        cs = copy_of(rec["id"])
        check("deleting the series deletes its copy", r.planned.get("delete", 0) >= 1 and (cs is None or cs.get("status") == "cancelled"), str(r.planned))
    finally:
        for eid in created:
            try:
                p.delete(src.provider_cal_id, eid)
            except Exception as exc:
                print(f"cleanup: could not delete {eid}: {exc}")
        time.sleep(2)
        r = sync("cleanup", allow_bulk=True)
        r = sync("final")
        check("final run converges to zero", sum(r.planned.values()) == 0 and not r.errors, str(r.planned))
        left = [e for e in pt.list_tagged(tgt.provider_cal_id, install)
                if (e.get("extendedProperties") or {}).get("private", {}).get("calsync_evt") in set(created)]
        check("no test copies left on target", not left, f"{len(left)} left")

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed" + (f"; FAILED: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
