"""Push alerts to your phone via ntfy (https://ntfy.sh or self-hosted).

Only health information is sent: run status, counts and error class. Never event
titles, attendees or times — an ntfy topic is only as private as its name.
"""
from __future__ import annotations

import hashlib
import logging
import urllib.request

log = logging.getLogger(__name__)

BAD_STATUSES = {"partial", "breaker", "halted"}


class Notifier:
    def __init__(self, url: str | None, *, timeout: float = 10):
        self.url = url
        self.timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def send(self, title: str, message: str, *, priority: str = "default", tags: str = "calendar") -> bool:
        if not self.url:
            return False
        req = urllib.request.Request(self.url, data=message.encode(), method="POST",
                                     headers={"Title": title, "Priority": priority, "Tags": tags})
        try:
            urllib.request.urlopen(req, timeout=self.timeout).close()
            return True
        except Exception as exc:  # alerts must never break a sync run
            log.warning("ntfy send failed: %s", exc)
            return False


def health_problems(status: str, errors: list[str], accounts: list, calendars: list) -> list[str]:
    problems = []
    if status == "halted":
        problems.append("Sync HALTED (loop guard tripped). Nothing will run until you clear it.")
    elif status == "breaker":
        problems.append("Safety cap tripped: this run would change too many events. Review the plan, then run with bulk allowed.")
    elif status == "partial":
        problems.append(f"{len(errors)} action(s) failed in the last run.")
    for a in accounts:
        if a["status"] != "ok":
            problems.append(f"Account {a['email']}: {a['last_error'] or a['status']} (reconnect it in Calendars).")
    for c in calendars:
        if c["last_error"]:
            problems.append(f"Calendar {c['name']}: {c['last_error']}")
    return problems


def alert_on_change(store, notifier: Notifier, problems: list[str], base_url: str = "") -> None:
    """Alert when the set of problems changes; send one 'recovered' when it clears."""
    key = hashlib.sha256("\n".join(sorted(problems)).encode()).hexdigest()[:16] if problems else ""
    last = store.get_setting("last_alert_key") or ""
    if key == last:
        return
    if problems:
        body = "\n".join(f"• {p}" for p in problems[:8]) + (f"\n{base_url}" if base_url else "")
        sent = notifier.send("calsync needs attention", body, priority="high", tags="warning")
    else:
        sent = notifier.send("calsync recovered", "Sync is healthy again.", tags="white_check_mark")
    if sent or not notifier.enabled:
        store.set_setting("last_alert_key", key or None)
