"""Core value types shared by the engine, executor and store."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Union

WRITABLE_ROLES = frozenset({"owner", "writer"})


@dataclass(frozen=True)
class Calendar:
    id: int  # our row id (stable, opaque; used in tags)
    account_id: int
    provider_cal_id: str
    name: str = ""
    access_role: str = "owner"  # from calendarList: owner|writer|reader|freeBusyReader
    role: str = "both"  # source|target|both
    enabled: bool = True
    skip_all_day: bool = True
    # When an event has no attendees we only copy it if the authenticated user
    # created it, unless the calendar is trusted (e.g. your own primary calendar).
    trust_all_events: bool = False
    # Email of the account this calendar was added through. Google leaves out
    # creator.self / attendee.self on secondary and shared calendars, so
    # eligibility also matches on this address.
    account_email: str = ""
    # Shown on copies made *from* this calendar: "Busy (<label>)". Empty -> "Busy".
    label: str = ""
    color: str = ""  # Google calendar colour (#rrggbb), for the UI only

    @property
    def writable(self) -> bool:
        return self.access_role in WRITABLE_ROLES

    @property
    def is_source(self) -> bool:
        return self.enabled and self.role in ("source", "both")

    @property
    def is_target(self) -> bool:
        return self.enabled and self.role in ("target", "both") and self.writable


@dataclass(frozen=True)
class SourceRef:
    calendar_id: int
    event_id: str


@dataclass(frozen=True)
class Insert:
    calendar_id: int
    body: dict
    source: SourceRef

    @property
    def event_id(self) -> str:
        return self.body["id"]


@dataclass(frozen=True)
class Update:
    calendar_id: int
    event_id: str
    body: dict
    source: SourceRef


@dataclass(frozen=True)
class PatchInstance:
    calendar_id: int
    event_id: str  # instance id on the target copy series
    start: dict
    end: dict
    source: SourceRef


@dataclass(frozen=True)
class CancelInstance:
    calendar_id: int
    event_id: str
    source: SourceRef


@dataclass(frozen=True)
class Delete:
    calendar_id: int
    event_id: str
    reason: str = ""


Action = Union[Insert, Update, PatchInstance, CancelInstance, Delete]


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)

    def count(self, kind: type) -> int:
        return sum(1 for a in self.actions if isinstance(a, kind))

    @property
    def creates(self) -> int:
        return self.count(Insert)

    @property
    def deletes(self) -> int:
        return self.count(Delete)

    def summary(self) -> dict[str, int]:
        return {
            "insert": self.count(Insert),
            "update": self.count(Update),
            "patch_instance": self.count(PatchInstance),
            "cancel_instance": self.count(CancelInstance),
            "delete": self.count(Delete),
        }

    def __len__(self) -> int:
        return len(self.actions)
