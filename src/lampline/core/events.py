"""Factory event data model.

Factory events are immutable records of domain observations.  Each event
receives a unique identifier and a timezone-aware UTC timestamp.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4


def _utc_now() -> datetime:
    """Return the current time as an aware UTC datetime."""

    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class FactoryEvent:
    """A timestamped record of a factory event."""

    event_id: str = field(default_factory=lambda: str(uuid4()))
    timestamp: datetime = field(default_factory=_utc_now)
    event_type: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")

    @property
    def id(self) -> str:
        """Return the event identifier."""

        return self.event_id

    @property
    def data(self) -> dict[str, Any]:
        """Return event details using the shorter data alias."""

        return self.details


Event = FactoryEvent
