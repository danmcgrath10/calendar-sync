"""Provider-neutral calendar API (Google now, Microsoft Graph later)."""
from __future__ import annotations

from typing import Protocol


class ProviderError(Exception):
    pass


class SyncTokenExpired(ProviderError):
    """HTTP 410: drop the token and do a full sync."""


class Conflict(ProviderError):
    """HTTP 409: an event with this id already exists (maybe cancelled)."""


class Provider(Protocol):
    def list_calendars(self) -> list[dict]:
        """calendarList entries: id, summary, accessRole, primary."""

    def list_changes(self, cal: str, sync_token: str | None) -> tuple[list[dict], str]:
        """All events (singleEvents=false, showDeleted=true) changed since token, plus next token."""

    def get(self, cal: str, event_id: str) -> dict | None: ...

    def insert(self, cal: str, body: dict) -> dict: ...

    def update(self, cal: str, event_id: str, body: dict) -> dict: ...

    def patch(self, cal: str, event_id: str, fields: dict) -> dict: ...

    def delete(self, cal: str, event_id: str) -> None:
        """Delete; already-gone (404/410) is not an error."""

    def list_tagged(self, cal: str, owner: str) -> list[dict]:
        """Events with private extended property calsync_owner=owner."""
