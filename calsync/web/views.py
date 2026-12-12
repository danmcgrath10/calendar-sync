"""View models for the web UI: turn cached state into things a person reads.

Pure functions over the store so the templates stay dumb and testable.
Nothing here talks to a provider.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from dateutil import rrule

from ..eligibility import eligibility
from ..engine import plan_sync
from ..model import Calendar, CancelInstance, Delete, Insert, PatchInstance, Update
from ..store import Store
from ..tagging import copy_event_id, is_managed, parse_time

# Shown when Google gave us no colour for a calendar. Picked to stay distinct
# from each other and readable on both light and dark backgrounds.
FALLBACK_COLORS = ["#4f7fd9", "#2f9e7a", "#c2702f", "#9a62c9", "#c94f6d", "#6f8b2e", "#2c8fa8", "#a6832a"]

DAY_START_HOUR = 6   # week strip shows 6 AM ..
DAY_END_HOUR = 23    # .. 11 PM; events outside are clamped to the edge


def cal_color(cal: Calendar | dict) -> str:
    color = cal.get("color") if isinstance(cal, dict) else getattr(cal, "color", "")
    cid = cal["id"] if isinstance(cal, dict) else cal.id
    return color or FALLBACK_COLORS[(cid - 1) % len(FALLBACK_COLORS)]


def local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo


# ---------------------------------------------------------------- week strip
@dataclass
class TargetMark:
    name: str
    color: str
    placed: bool  # a copy exists on this calendar right now


@dataclass
class Block:
    start: datetime
    end: datetime
    source: str
    color: str
    targets: list[TargetMark]
    top: float = 0.0     # % of the day column
    height: float = 0.0

    @property
    def pending(self) -> int:
        return sum(1 for t in self.targets if not t.placed)


@dataclass
class Day:
    date: date
    blocks: list[Block] = field(default_factory=list)
    all_day: int = 0
    today: bool = False


def _tz_of(t: dict) -> tzinfo:
    try:
        return ZoneInfo(t["timeZone"]) if t.get("timeZone") else timezone.utc
    except Exception:
        return timezone.utc


def _occurrences(master: dict, start: datetime, end: datetime) -> list[tuple[dict, datetime, datetime]]:
    """Expand a recurring master's timed occurrences that overlap [start, end).
    Returns (originalStartTime dict, start, end) per occurrence."""
    s0 = parse_time(master["start"])
    e0 = parse_time(master["end"])
    if s0 is None or e0 is None or "dateTime" not in master["start"]:
        return []
    tz = _tz_of(master["start"])
    dtstart = s0.astimezone(tz)
    try:
        rs = rrule.rrulestr("\n".join(master.get("recurrence") or []), dtstart=dtstart, forceset=True)
    except (ValueError, TypeError):
        return []
    dur = e0 - s0
    out = []
    for occ in rs.between(start - dur, end, inc=True):
        out.append(({"dateTime": occ.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}, occ, occ + dur))
    return out


def _orig_key(orig: dict) -> str:
    t = parse_time(orig)
    return t.astimezone(timezone.utc).isoformat() if t else json.dumps(orig, sort_keys=True)


def week(store: Store, now: datetime | None = None, days: int = 7, tz: tzinfo | None = None) -> list[Day]:
    tz = tz or local_tz()
    now = now or datetime.now(timezone.utc)
    first = now.astimezone(tz).date()
    window_start = datetime.combine(first, time.min, tz)
    window_end = window_start + timedelta(days=days)
    out = [Day(first + timedelta(days=i), today=(i == 0)) for i in range(days)]

    cals = store.calendars()
    events = store.events_by_calendar()
    targets = [c for c in cals if c.is_target]
    live_ids: dict[int, set[str]] = {
        c.id: {e["id"] for e in events.get(c.id, []) if e.get("status") != "cancelled"} for c in cals
    }

    def marks(src: Calendar, copy_ids: dict[int, str]) -> list[TargetMark]:
        return [TargetMark(t.name, cal_color(t), copy_ids[t.id] in live_ids.get(t.id, set()))
                for t in targets if t.id != src.id]

    def place(start: datetime, end: datetime, src: Calendar, tmarks: list[TargetMark]):
        s, e = start.astimezone(tz), end.astimezone(tz)
        if e <= window_start or s >= window_end:
            return
        idx = (s.date() - first).days
        if not 0 <= idx < days:
            return
        lo, hi = DAY_START_HOUR * 60, DAY_END_HOUR * 60
        sm = min(max(s.hour * 60 + s.minute, lo), hi)
        em = e.hour * 60 + e.minute if e.date() == s.date() else hi
        em = min(max(em, sm + 20), hi)  # keep tiny events visible
        span = hi - lo
        out[idx].blocks.append(Block(s, e, src.name, cal_color(src), tmarks,
                                     top=round((sm - lo) / span * 100, 2), height=round((em - sm) / span * 100, 2)))

    for src in cals:
        if not src.is_source:
            continue
        evs = events.get(src.id, [])
        exceptions: dict[tuple[str, str], dict] = {}
        for e in evs:
            if e.get("recurringEventId") and e.get("originalStartTime") and not is_managed(e):
                exceptions[(e["recurringEventId"], _orig_key(e["originalStartTime"]))] = e
        for e in evs:
            if is_managed(e) or e.get("recurringEventId"):
                continue
            ok, reason = eligibility(e, src, now)
            if not ok:
                continue
            if "date" in e.get("start", {}):
                s = datetime.fromisoformat(e["start"]["date"]).date()
                idx = (s - first).days
                if 0 <= idx < days:
                    out[idx].all_day += 1
                continue
            copy_ids = {t.id: copy_event_id(store.install_id, src.id, e["id"], t.id) for t in targets}
            if not e.get("recurrence"):
                place(parse_time(e["start"]), parse_time(e["end"]), src, marks(src, copy_ids))
                continue
            for orig, s, en in _occurrences(e, window_start, window_end):
                ex = exceptions.get((e["id"], _orig_key(orig)))
                if ex is not None:
                    if ex.get("status") == "cancelled" or not eligibility(ex, src, now)[0]:
                        continue
                    # A moved occurrence counts as placed once the copy series exists;
                    # a pending patch still shows in the plan.
                    s, en = parse_time(ex["start"]), parse_time(ex["end"])
                place(s, en, src, marks(src, copy_ids))

    for d in out:
        d.blocks.sort(key=lambda b: b.start)
    return out


# ---------------------------------------------------------------- runs
@dataclass
class RunGroup:
    kind: str            # quiet | changed | problem
    first: object        # sqlite Row (oldest in the group)
    last: object         # newest
    count: int = 1
    planned: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)


def _loads(raw, default):
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
        return default if v is None else v
    except ValueError:
        return default


def _dry(r) -> bool:
    return bool(r["dry_run"]) if "dry_run" in r.keys() else False


def run_groups(runs) -> list[RunGroup]:
    """Collapse consecutive runs that changed nothing into one line. Input newest first."""
    groups: list[RunGroup] = []
    for r in runs:
        planned = {k: v for k, v in _loads(r["planned"], {}).items() if v} if r["planned"] else {}
        errors = _loads(r["errors"], [])
        if r["status"] == "running":
            kind = "running"
        elif r["status"] not in ("ok",) or errors:
            kind = "problem"
        elif planned or r["applied"]:
            kind = "changed"
        else:
            kind = "quiet"
        same = groups and groups[-1].kind == kind and groups[-1].planned == planned and not errors \
            and _dry(groups[-1].last) == _dry(r) and not r["applied"] and not groups[-1].last["applied"]
        if kind in ("quiet", "changed") and same:  # quiet runs, and dry runs that keep planning the same thing
            g = groups[-1]
            g.first = r
            g.count += 1
            continue
        groups.append(RunGroup(kind, r, r, 1, planned, errors))
    return groups


VERB = {"insert": "added", "update": "updated", "patch_instance": "moved one occurrence", "cancel_instance": "removed one occurrence", "delete": "removed"}


def _counts_phrase(add: int, change: int, remove: int, past: bool) -> str:
    words = (("added", "updated", "removed") if past else ("add", "update", "remove"))
    parts = [f"{w} {n}" for w, n in zip(words, (add, change, remove)) if n]
    if not parts:
        return "no changes"
    first_n = next(n for n in (add, change, remove) if n)
    parts[0] += " copy" if first_n == 1 else " copies"
    return ", ".join(parts)


def plan_phrase(planned: dict, past: bool = False) -> str:
    return _counts_phrase(planned.get("insert", 0), planned.get("update", 0) + planned.get("patch_instance", 0),
                          planned.get("delete", 0) + planned.get("cancel_instance", 0), past)


def target_phrase(t: "TargetPreview") -> str:
    return _counts_phrase(t.add, t.change, t.remove, past=False)


# ---------------------------------------------------------------- activity
ACTION_TEXT = {
    "Insert": "Busy copy added",
    "Update": "Busy copy updated",
    "PatchInstance": "One occurrence moved",
    "CancelInstance": "One occurrence removed",
    "Delete": "Busy copy removed",
}


@dataclass
class Entry:
    text: str
    calendar: str
    color: str
    when: str | None      # human time of the event, if known
    result: str
    ok: bool
    event_id: str


@dataclass
class RunActivity:
    run_id: int
    at: str
    entries: list[Entry]
    dry: bool


def fmt_span(start: datetime | None, end: datetime | None, tz: tzinfo) -> str | None:
    if start is None:
        return None
    s = start.astimezone(tz)
    day = s.strftime("%a %b ") + str(s.day)
    def hm(d: datetime) -> str:
        h = d.hour % 12 or 12
        return f"{h}:{d.minute:02d}" if d.minute else f"{h}"
    if end is None:
        return f"{day}, {hm(s)} {s.strftime('%p')}"
    e = end.astimezone(tz)
    if e.date() != s.date():
        return f"{day}, {hm(s)} {s.strftime('%p')} onward"
    sp, ep = s.strftime("%p"), e.strftime("%p")
    return f"{day}, {hm(s)}{'' if sp == ep else ' ' + sp}–{hm(e)} {ep}"


def activity(store: Store, audit_rows, tz: tzinfo | None = None) -> list[RunActivity]:
    tz = tz or local_tz()
    cals = {c.id: c for c in store.calendars()}
    dry_runs = {r["id"]: bool(r["dry_run"]) for r in store.recent_runs(500)}
    groups: dict[int, RunActivity] = {}
    order: list[int] = []
    for a in audit_rows:
        cal = cals.get(a["calendar_id"])
        ev = store.get_event(a["calendar_id"], a["event_id"]) if cal else None
        when = None
        if ev and ev.get("start"):
            if "date" in ev["start"]:
                when = datetime.fromisoformat(ev["start"]["date"]).strftime("%a %b ") + str(datetime.fromisoformat(ev["start"]["date"]).day) + ", all day"
            else:
                when = fmt_span(parse_time(ev["start"]), parse_time(ev.get("end")), tz)
            if ev.get("recurrence"):
                when = f"repeating, from {when}"
        result = a["result"] or ""
        ok = not (result.startswith("error") or result.startswith("loop"))
        entry = Entry(ACTION_TEXT.get(a["action"], a["action"]), cal.name if cal else f"calendar {a['calendar_id']}",
                      cal_color(cal) if cal else FALLBACK_COLORS[0], when, result, ok, a["event_id"])
        rid = a["run_id"]
        if rid not in groups:
            groups[rid] = RunActivity(rid, a["at"], [], dry_runs.get(rid, False))
            order.append(rid)
        groups[rid].entries.append(entry)
    return [groups[r] for r in order]


# ---------------------------------------------------------------- go-live preview
@dataclass
class TargetPreview:
    name: str
    color: str
    copies_now: int
    add: int
    change: int
    remove: int
    allowed: bool


def golive(store: Store, allowlist: set[str] | None, now: datetime | None = None) -> list[TargetPreview]:
    now = now or datetime.now(timezone.utc)
    cals = store.calendars()
    events = store.events_by_calendar()
    plan = plan_sync(store.install_id, cals, events, now)
    out = []
    for t in cals:
        if not t.is_target:
            continue
        mine = [e for e in events.get(t.id, []) if e.get("status") != "cancelled"
                and (e.get("extendedProperties") or {}).get("private", {}).get("calsync_owner") == store.install_id]
        acts = [a for a in plan.actions if a.calendar_id == t.id]
        out.append(TargetPreview(
            t.name, cal_color(t), len(mine),
            add=sum(isinstance(a, Insert) for a in acts),
            change=sum(isinstance(a, (Update, PatchInstance)) for a in acts),
            remove=sum(isinstance(a, (Delete, CancelInstance)) for a in acts),
            allowed=allowlist is None or t.provider_cal_id in allowlist,
        ))
    return out


def contributions(store: Store, now: datetime | None = None) -> dict[int, int]:
    """Upcoming events each source calendar contributes (series count once)."""
    now = now or datetime.now(timezone.utc)
    out: dict[int, int] = {}
    events = store.events_by_calendar()
    for c in store.calendars():
        if not c.is_source:
            continue
        out[c.id] = sum(1 for e in events.get(c.id, []) if not e.get("recurringEventId") and eligibility(e, c, now)[0])
    return out
