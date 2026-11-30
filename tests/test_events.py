"""Unit tests for factory event records."""

from datetime import datetime, timezone
from uuid import UUID

import pytest

from lampline.core.events import Event, FactoryEvent


def test_factory_event_has_unique_id_and_aware_timestamp() -> None:
    first = FactoryEvent(event_type="machine_started")
    second = FactoryEvent(event_type="machine_started")

    assert first.event_id != second.event_id
    UUID(first.event_id)
    assert first.timestamp.tzinfo is not None
    assert first.timestamp.utcoffset() is not None
    assert first.timestamp.tzinfo is timezone.utc


def test_factory_event_preserves_details() -> None:
    event = FactoryEvent(
        event_type="lamp_completed",
        details={"item_id": "lamp-001", "variant": "Premium"},
    )

    assert event.event_type == "lamp_completed"
    assert event.details["item_id"] == "lamp-001"
    assert event.data == event.details
    assert event.id == event.event_id
    assert Event is FactoryEvent


def test_factory_event_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FactoryEvent(timestamp=datetime(2026, 1, 1, 12, 0, 0))
