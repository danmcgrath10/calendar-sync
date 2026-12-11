"""Copy identity and loop-prevention markers.

Loop prevention (spec §5): an event is never a source if
  1. it carries extendedProperties.private.calsync (any owner), or
  2. its id has our deterministic-id shape (prefix + length + base32hex), or
  3. it is an instance of a managed series (recurringEventId is managed).
"""
from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone

from dateutil import parser as dtparser

ID_PREFIX = "cs00"
ID_HASH_LEN = 32
_ID_RE = re.compile(rf"^{ID_PREFIX}[0-9a-v]{{{ID_HASH_LEN}}}$")

TAG = "calsync"
TAG_OWNER = "calsync_owner"
TAG_SRC = "calsync_src"
TAG_EVT = "calsync_evt"


def copy_event_id(install: str, src_cal: int, src_evt: str, target_cal: int) -> str:
    digest = hashlib.sha256(f"{install}|{src_cal}|{src_evt}|{target_cal}".encode()).digest()
    b32 = base64.b32hexencode(digest).decode().rstrip("=").lower()
    return ID_PREFIX + b32[:ID_HASH_LEN]


def looks_like_copy_id(event_id: str | None) -> bool:
    if not event_id:
        return False
    master = event_id.split("_", 1)[0]  # instance ids are "<master>_<suffix>"
    return bool(_ID_RE.match(master))


def private_props(event: dict) -> dict:
    return (event.get("extendedProperties") or {}).get("private") or {}


def is_managed(event: dict) -> bool:
    """True if this event was written by calsync (any install). Never a source."""
    if private_props(event).get(TAG):
        return True
    if looks_like_copy_id(event.get("id")):
        return True
    if looks_like_copy_id(event.get("recurringEventId")):
        return True
    return False


def is_ours(event: dict, install: str) -> bool:
    """True if *this* install owns the event (safe to modify or delete)."""
    props = private_props(event)
    if props.get(TAG_OWNER) == install:
        return True
    return False


def tags(install: str, src_cal: int, src_evt: str) -> dict:
    return {TAG: "1", TAG_OWNER: install, TAG_SRC: str(src_cal), TAG_EVT: src_evt}


def instance_suffix(original_start: dict) -> str:
    """Google instance-id suffix for an originalStartTime."""
    if "dateTime" in original_start:
        dt = dtparser.isoparse(original_start["dateTime"]).astimezone(timezone.utc)
        return dt.strftime("%Y%m%dT%H%M%SZ")
    return original_start["date"].replace("-", "")


def instance_id(master_id: str, original_start: dict) -> str:
    return f"{master_id}_{instance_suffix(original_start)}"


def parse_time(t: dict | None) -> datetime | None:
    """Event start/end dict -> aware datetime (all-day -> midnight UTC)."""
    if not t:
        return None
    if "dateTime" in t:
        return dtparser.isoparse(t["dateTime"])
    if "date" in t:
        return datetime.fromisoformat(t["date"]).replace(tzinfo=timezone.utc)
    return None
