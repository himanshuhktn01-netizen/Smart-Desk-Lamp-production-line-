"""Unit tests for core production-line enums and dataclasses."""

from datetime import datetime, timezone

import pytest

from lampline.core.models import (
    Component,
    ComponentType,
    Fault,
    FaultSeverity,
    LampVariant,
    Machine,
    MachineState,
    ProductionItem,
)


def test_machine_state_members() -> None:
    assert [state.value for state in MachineState] == [
        "Idle",
        "Running",
        "Blocked/Waiting",
        "Fault",
        "Maintenance",
        "Stopped",
        "Paused",
    ]


def test_lamp_variant_and_component_members() -> None:
    assert LampVariant.BASIC.value == "Basic"
    assert LampVariant.SMART.value == "Smart"
    assert LampVariant.PREMIUM.value == "Premium"
    assert [component.value for component in ComponentType] == [
        "Aluminium Base",
        "Adjustable Arm",
        "Plastic Housing",
        "LED Module",
    ]
    assert Component is ComponentType


def test_fault_severity_members() -> None:
    assert [severity.value for severity in FaultSeverity] == [
        "Information",
        "Warning",
        "Critical",
        "Emergency",
    ]


def test_machine_defaults_and_aliases() -> None:
    machine = Machine(name="Assembly Unit")

    assert machine.name == "Assembly Unit"
    assert machine.state is MachineState.IDLE
    assert machine.id == machine.machine_id
    assert machine.machine_id


def test_production_item_defaults_and_timezone() -> None:
    item = ProductionItem(variant=LampVariant.PREMIUM)

    assert item.variant is LampVariant.PREMIUM
    assert item.lamp_variant is LampVariant.PREMIUM
    assert item.id == item.item_id
    assert item.created_at.tzinfo is not None
    assert item.created_at.utcoffset() is not None


def test_production_item_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ProductionItem(created_at=datetime(2026, 1, 1, 12, 0, 0))


def test_fault_defaults_and_timezone() -> None:
    fault = Fault(severity=FaultSeverity.CRITICAL, description="Motor stalled")

    assert fault.severity is FaultSeverity.CRITICAL
    assert fault.description == "Motor stalled"
    assert fault.id == fault.fault_id
    assert fault.timestamp.tzinfo is timezone.utc


def test_fault_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Fault(timestamp=datetime(2026, 1, 1, 12, 0, 0))

