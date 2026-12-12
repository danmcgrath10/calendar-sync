from datetime import datetime, timezone

import pytest

from calsync.model import Calendar

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
INSTALL = "test-install"


def ev(id, start="2026-12-15T17:00:00Z", end="2026-12-15T18:00:00Z", **kw):
    e = {
        "id": id,
        "status": "confirmed",
        "iCalUID": f"{id}@google.com",
        "start": {"dateTime": start, "timeZone": "UTC"},
        "end": {"dateTime": end, "timeZone": "UTC"},
        "creator": {"self": True},
    }
    e.update(kw)
    return e


@pytest.fixture
def cal():
    return Calendar(id=1, account_id=1, provider_cal_id="me@example.com")
