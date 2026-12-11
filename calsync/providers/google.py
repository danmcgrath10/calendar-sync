"""Google Calendar v3 provider."""
from __future__ import annotations

import logging
import random
import time

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .base import Conflict, ProviderError, SyncTokenExpired

log = logging.getLogger(__name__)
_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}


def _reason(err: HttpError) -> str:
    try:
        return err.error_details[0].get("reason", "") if err.error_details else ""
    except Exception:
        return ""


class GoogleProvider:
    def __init__(self, credentials, *, max_retries: int = 6, write_interval: float = 0.2):
        self.svc = build("calendar", "v3", credentials=credentials, cache_discovery=False)
        self.max_retries = max_retries
        self.write_interval = write_interval  # ~5 writes/s, spec §8
        self._last_write = 0.0

    def _exec(self, request, *, write: bool = False):
        if write:
            wait = self._last_write + self.write_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_write = time.monotonic()
        for attempt in range(self.max_retries + 1):
            try:
                return request.execute(num_retries=0)
            except HttpError as err:
                status = err.resp.status
                retryable = status in (429, 500, 502, 503, 504) or (status == 403 and _reason(err) in _RATE_REASONS)
                if not retryable or attempt == self.max_retries:
                    raise
                delay = min(60, 2 ** attempt) + random.random()
                log.info("google %s (%s), retrying in %.1fs", status, _reason(err), delay)
                time.sleep(delay)

    def _pages(self, make_request):
        page_token = None
        while True:
            resp = self._exec(make_request(page_token))
            yield resp
            page_token = resp.get("nextPageToken")
            if not page_token:
                return

    def list_calendars(self) -> list[dict]:
        out = []
        for resp in self._pages(lambda pt: self.svc.calendarList().list(pageToken=pt, showHidden=True)):
            out += resp.get("items", [])
        return out

    def list_changes(self, cal: str, sync_token: str | None):
        events, next_token = [], None
        try:
            for resp in self._pages(lambda pt: self.svc.events().list(
                    calendarId=cal, singleEvents=False, showDeleted=True, maxResults=2500,
                    syncToken=sync_token, pageToken=pt)):
                events += resp.get("items", [])
                next_token = resp.get("nextSyncToken") or next_token
        except HttpError as err:
            if err.resp.status == 410:
                raise SyncTokenExpired(cal) from err
            raise
        if not next_token:
            raise ProviderError(f"no nextSyncToken for {cal}")
        return events, next_token

    def get(self, cal: str, event_id: str):
        try:
            return self._exec(self.svc.events().get(calendarId=cal, eventId=event_id))
        except HttpError as err:
            if err.resp.status in (404, 410):
                return None
            raise

    def insert(self, cal: str, body: dict) -> dict:
        try:
            return self._exec(self.svc.events().insert(calendarId=cal, body=body, sendUpdates="none"), write=True)
        except HttpError as err:
            if err.resp.status == 409:
                raise Conflict(body.get("id")) from err
            raise

    def update(self, cal: str, event_id: str, body: dict) -> dict:
        return self._exec(self.svc.events().update(calendarId=cal, eventId=event_id, body=body, sendUpdates="none"), write=True)

    def patch(self, cal: str, event_id: str, fields: dict) -> dict:
        return self._exec(self.svc.events().patch(calendarId=cal, eventId=event_id, body=fields, sendUpdates="none"), write=True)

    def delete(self, cal: str, event_id: str) -> None:
        try:
            self._exec(self.svc.events().delete(calendarId=cal, eventId=event_id, sendUpdates="none"), write=True)
        except HttpError as err:
            if err.resp.status not in (404, 410):
                raise

    def list_tagged(self, cal: str, owner: str) -> list[dict]:
        out = []
        for resp in self._pages(lambda pt: self.svc.events().list(
                calendarId=cal, privateExtendedProperty=f"calsync_owner={owner}",
                singleEvents=False, showDeleted=False, maxResults=2500, pageToken=pt)):
            out += resp.get("items", [])
        return out
