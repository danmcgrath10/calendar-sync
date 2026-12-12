"""Push alerts when a sync run fails, trips the breaker or halts (ntfy).

Only the run status and counts are sent: never event titles, times or ids.
Alerts fire on a change of state (ok -> problem, problem -> different problem,
problem -> ok), so a failure that persists across runs alerts once, not every run.
"""
from __future__ import annotations

import logging
import urllib.request

from .store import Store

log = logging.getLogger(__name__)
STATE_KEY = "notify_last_state"


def send(url: str, title: str, message: str, *, priority: str = "default", tags: str = "", timeout: float = 10) -> None:
    req = urllib.request.Request(url, data=message.encode(), method="POST",
                                 headers={"Title": title, "Priority": priority, "Tags": tags})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (URL comes from our own config)
        resp.read()


def run_state(status: str, errors: list[str]) -> str:
    if status == "ok" and not errors:
        return "ok"
    if status == "halted":
        return "halted"
    if status == "breaker":
        return "breaker"
    return "errors"


def describe(state: str, errors: list[str]) -> tuple[str, str, str]:
    """-> (title, message, priority). Messages carry counts and kinds only."""
    if state == "halted":
        return "calsync halted", "Loop protection stopped syncing. Open the dashboard, investigate, then clear the halt.", "high"
    if state == "breaker":
        return "calsync paused a large change", "A run planned more creates/deletes than the limit and wrote nothing. Review the plan on the dashboard.", "high"
    if state == "errors":
        n = len(errors)
        return "calsync run had errors", f"{n} action(s) failed in the last run. Details are on the dashboard (Activity).", "default"
    return "calsync recovered", "The last run completed without errors.", "low"


def maybe_alert(store: Store, url: str | None, status: str, errors: list[str]) -> bool:
    """Send an alert if the run state changed. Returns True if one was sent."""
    state = run_state(status, errors)
    previous = store.get_setting(STATE_KEY) or "ok"
    if state == previous:
        return False
    store.set_setting(STATE_KEY, state)
    if not url:
        return False
    title, message, priority = describe(state, errors)
    try:
        send(url, title, message, priority=priority, tags="calendar")
        return True
    except Exception as exc:  # alerts must never break a sync run
        log.warning("ntfy alert failed: %s", exc)
        return False
