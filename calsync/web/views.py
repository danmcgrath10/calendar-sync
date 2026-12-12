"""Turn plans, runs and audit rows into plain-language view models for the templates.

Everything here is read-only and local: event titles are shown only in this
private UI, never written to copies or sent anywhere.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo

from ..model import CancelInstance, Calendar, Delete, Insert, PatchInstance, Plan, Update
from ..tagging import TAG_SRC, is_ours, parse_time, private_props

VERBS = {Insert: "Add", Update: "Update", PatchInstance: "Move one occurrence", CancelInstance: "Remove one occurrence", Delete: "Remove"}
AUDIT_VERBS = {"Insert": "added", "Update": "updated", "PatchInstance": "moved (one occurrence)",
               "CancelInstance": "removed (one occurrence)", "Delete": "removed"}


# time formatting ---------------------------------------------------------
def _clock(d: datetime) -> str:
    h = d.hour % 12 or 12
    return f"{h}" if d.minute == 0 else f"{h}:{d.minute:02d}"


def _ampm(d: datetime) -> str:
    return "AM" if d.hour < 12 else "PM"


def fmt_range(start: datetime, end: datetime, zone: tzinfo) -> str:
    s, e = start.astimezone(zone), end.astimezone(zone)
    day = f"{s:%a} {s:%b} {s.day}"
    if s.date() != e.date() and (e - s) >= timedelta(hours=20):
        return f"{day} – {e:%a} {e:%b} {e.day}"
    if _ampm(s) == _ampm(e):
        return f"{day}, {_clock(s)}–{_clock(e)} {_ampm(e)}"
    return f"{day}, {_clock(s)} {_ampm(s)}–{_clock(e)} {_ampm(e)}"


def fmt_when(event: dict | None, zone: tzinfo, start: dict | None = None, end: dict | None = None) -> str:
    """'Tue Dec 15, 2–3 PM', 'All day Sat Dec 19', with 'Repeats from …' for series."""
    if event is None and start is None:
        return ""
    start = start or (event or {}).get("start") or {}
    end = end or (event or {}).get("end") or {}
    if "date" in start:
        d = datetime.fromisoformat(start["date"])
        text = f"All day {d:%a} {d:%b} {d.day}"
    else:
        s, e = parse_time(start), parse_time(end)
        if s is None:
            return ""
        text = fmt_range(s, e or s, zone)
    if event and event.get("recurrence"):
        text = "Repeats from " + text
    return text


def ago(when: datetime, now: datetime) -> str:
    secs = (now - when).total_seconds()
    if secs < 0:
        secs = -secs
        if secs < 90:
            return "in a minute"
        return f"in {round(secs / 60)} min" if secs < 3600 else f"in {round(secs / 3600)} h"
    if secs < 90:
        return "just now"
    if secs < 3600:
        return f"{round(secs / 60)} min ago"
    if secs < 86400:
        return f"{round(secs / 3600)} h ago"
    return f"{round(secs / 86400)} days ago"


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# plan ----------------------------------------------------------------------
@dataclass
class Item:
    verb: str
    title: str
    when: str
    origin: str  # source calendar name, or a reason for deletes


@dataclass
class Group:
    target: str
    items: list[Item] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)


def describe_plan(plan: Plan, events: dict[int, list[dict]], cals: list[Calendar], zone: tzinfo) -> list[Group]:
    names = {c.id: c.name for c in cals}
    index = {(cid, e["id"]): e for cid, evs in events.items() for e in evs}
    groups: dict[int, Group] = {}
    for a in plan.actions:
        g = groups.setdefault(a.calendar_id, Group(names.get(a.calendar_id, f"calendar {a.calendar_id}")))
        verb = VERBS[type(a)]
        g.counts[verb] += 1
        if isinstance(a, Delete):
            copy = index.get((a.calendar_id, a.event_id))
            g.items.append(Item(verb, "Busy copy", fmt_when(copy, zone), a.reason or "source gone"))
            continue
        src = index.get((a.source.calendar_id, a.source.event_id))
        title = ((src or {}).get("summary") or "(no title)").strip()
        when = fmt_when(src, zone, a.start, a.end) if isinstance(a, PatchInstance) else fmt_when(src, zone)
        g.items.append(Item(verb, title, when, names.get(a.source.calendar_id, "")))
    return sorted(groups.values(), key=lambda g: g.target.lower())


def golive_preview(plan: Plan, cals: list[Calendar], allowlist: set[str] | None) -> list[dict]:
    """What switching to live would write, per target calendar."""
    by_cal = {c.id: c for c in cals}
    out = []
    per: dict[int, Counter] = defaultdict(Counter)
    for a in plan.actions:
        per[a.calendar_id]["add" if isinstance(a, Insert) else "remove" if isinstance(a, Delete) else "change"] += 1
    for cid, cnt in sorted(per.items(), key=lambda kv: by_cal[kv[0]].name.lower() if kv[0] in by_cal else ""):
        c = by_cal.get(cid)
        blocked = bool(allowlist) and c is not None and c.provider_cal_id not in allowlist
        out.append({"name": c.name if c else f"calendar {cid}", "add": cnt["add"], "change": cnt["change"], "remove": cnt["remove"], "blocked": blocked})
    return out


# health + runs -------------------------------------------------------------
def copies_by_calendar(events: dict[int, list[dict]], install: str) -> dict[int, int]:
    """Live busy copies (series counted once) currently on each calendar."""
    out: dict[int, int] = {}
    for cid, evs in events.items():
        out[cid] = sum(1 for e in evs if e.get("status") != "cancelled" and not e.get("recurringEventId") and is_ours(e, install))
    return out


def health(runs: list, *, halted: str | None, dry_run: bool, pending: int, interval_min: int, now: datetime) -> dict:
    last = runs[0] if runs else None
    h = {"state": "ok", "headline": "", "detail": []}
    if halted:
        h.update(state="bad", headline="Sync halted")
        h["detail"].append(halted)
        return h
    if last is None:
        h.update(state="idle", headline="No runs yet")
        return h
    errs = _errors(last)
    if last["status"] not in ("ok", "running") or errs:
        h.update(state="bad", headline="Last run had problems")
    elif dry_run:
        h.update(state="dry", headline=f"Dry-run · {pending} change{'s' * (pending != 1)} waiting" if pending else "Dry-run · nothing to change")
    else:
        h.update(state="ok", headline="In sync" if not pending else f"{pending} change{'s' * (pending != 1)} queued for the next run")
    started = _dt(last["started_at"])
    if started:
        h["detail"].append(f"Last checked {ago(started, now)}")
        nxt = started + timedelta(minutes=interval_min)
        h["detail"].append("next check " + ("any moment" if nxt <= now else ago(nxt, now)))
    return h


def _errors(run) -> list:
    try:
        e = json.loads(run["errors"] or "[]")
    except ValueError:
        return [run["errors"]]
    return e if isinstance(e, list) else [e]


def _planned(run) -> dict:
    try:
        p = json.loads(run["planned"] or "{}")
    except ValueError:
        return {}
    return {k: v for k, v in (p or {}).items() if v} if isinstance(p, dict) else {}


def planned_text(planned: dict, dry: bool) -> str:
    if not planned:
        return "nothing to change"
    words = {"insert": "add", "update": "update", "patch_instance": "move", "cancel_instance": "cancel", "delete": "remove"}
    parts = [f"{words.get(k, k)} {v}" for k, v in planned.items()]
    return ("would " if dry else "") + ", ".join(parts)


def group_runs(runs: list) -> list[dict]:
    """Collapse back-to-back runs with the same outcome into one line."""
    out: list[dict] = []
    for r in runs:
        errs = _errors(r)
        planned = _planned(r)
        sig = (bool(r["dry_run"]), json.dumps(planned, sort_keys=True), r["status"], bool(errs), r["applied"] or 0)
        quiet = not errs and not (r["applied"] or 0) and r["status"] == "ok"
        if out and quiet and out[-1]["sig"] == sig:
            out[-1]["count"] += 1
            out[-1]["first"] = r["started_at"]
            continue
        out.append({"sig": sig, "count": 1, "first": r["started_at"], "last": r["started_at"], "dry": bool(r["dry_run"]),
                    "status": r["status"], "errors": errs, "applied": r["applied"] or 0,
                    "text": planned_text(planned, bool(r["dry_run"])), "id": r["id"]})
    return out


# activity ------------------------------------------------------------------
def describe_audit(rows: list, events: dict[int, list[dict]], cals: list[Calendar], zone: tzinfo) -> list[dict]:
    """Audit rows grouped by run, each as 'Busy copy of Standup added to X · Tue 2–3 PM'.

    Back-to-back dry runs that would do the same thing collapse into one group."""
    names = {c.id: c.name for c in cals}
    index = {(cid, e["id"]): e for cid, evs in events.items() for e in evs}
    by_id: dict[str, tuple[int, dict]] = {}
    for (cid, eid), e in index.items():
        by_id.setdefault(eid, (cid, e))
    runs: dict[int, dict] = {}
    for a in rows:
        g = runs.setdefault(a["run_id"], {"run_id": a["run_id"], "at": a["at"], "items": [], "dry": a["result"] == "dry-run",
                                          "bad": 0, "counts": Counter(), "repeats": 1})
        copy = index.get((a["calendar_id"], a["event_id"])) or index.get((a["calendar_id"], (a["event_id"] or "").split("_")[0]))
        src_cal, src = by_id.get(a["source"] or "", (None, None))
        verb = AUDIT_VERBS.get(a["action"], a["action"])
        res = a["result"] or ""
        bad = res.startswith("error") or res.startswith("loop")
        g["bad"] += bad
        g["counts"][verb] += 1
        what = f"Busy copy of {(src or {}).get('summary') or 'an event'}" if src else "Busy copy"
        target = names.get(a["calendar_id"], a["calendar_id"])
        g["items"].append({
            "text": f"{what} {'would be ' if g['dry'] else ''}{verb} {'from' if 'removed' in verb else 'on'} {target}",
            "when": fmt_when(src or copy, zone) if (src or copy) else "",
            "from": names.get(src_cal, "") if src_cal else "",
            "bad": bad, "result": res, "event_id": a["event_id"],
        })
    out: list[dict] = []
    for g in runs.values():
        prev = out[-1] if out else None
        if prev and prev["dry"] and g["dry"] and not g["bad"] and not prev["bad"] and prev["counts"] == g["counts"]:
            prev["repeats"] += 1
            continue
        out.append(g)
    return out


# calendars -----------------------------------------------------------------
def flows(cals: list[Calendar]) -> dict[int, dict]:
    """For each calendar: which calendars its events go to, and which it receives from."""
    live = [c for c in cals if c.enabled]
    out = {}
    for c in cals:
        to = [t.name for t in live if t.id != c.id and t.is_target] if c.enabled and c.is_source else []
        frm = [s.name for s in live if s.id != c.id and s.is_source] if c.enabled and c.is_target else []
        out[c.id] = {"to": to, "from": frm}
    return out
