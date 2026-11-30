"""Tests for deterministic component-batch manufacturing."""

import math

import pytest

from lampline.core.models import ComponentType
from lampline.production.components import (
    ComponentBatchStatus,
    ComponentManufacturer,
)
from lampline.production.stations import COMPONENT_ROUTES, PRODUCTION_CONFIGURATION


EXPECTED_COMPONENTS = {
    ComponentType.ALUMINIUM_BASE: (
        "M01",
        [("Loading", 4), ("CNC machining", 12), ("drilling", 8), ("deburring", 6), ("finishing", 10)],
        40,
    ),
    ComponentType.ADJUSTABLE_ARM: (
        "M02",
        [("Cutting", 8), ("drilling", 8), ("joint preparation", 10), ("finishing", 8)],
        34,
    ),
    ComponentType.PLASTIC_HOUSING: (
        "M03",
        [("Material preparation", 5), ("melting", 10), ("injection moulding", 8), ("cooling", 12), ("ejection", 5)],
        40,
    ),
    ComponentType.LED_MODULE: (
        "M04",
        [("PCB preparation", 6), ("component placement", 8), ("soldering", 10), ("electrical test", 7), ("LED test", 5)],
        36,
    ),
}


def test_batch_uses_configured_route_sequence_and_cycle_time():
    manufacturer = ComponentManufacturer()

    for component, (machine_id, expected_operations, cycle_time) in EXPECTED_COMPONENTS.items():
        batch = manufacturer.create_batch(component)

        assert batch.machine_id == machine_id
        assert [
            (operation.name, operation.duration_seconds)
            for operation in batch.operations
        ] == expected_operations
        assert sum(operation.duration_seconds for operation in batch.operations) == cycle_time
        assert batch.current_operation == batch.operations[0]
        assert batch.completed_operations == ()


def test_batches_receive_unique_ids_and_match_component_routes():
    manufacturer = ComponentManufacturer()
    batches = [manufacturer.create_batch(component) for component in ComponentType]

    assert len({batch.batch_id for batch in batches}) == len(ComponentType)
    assert {
        batch.component: batch.machine_id for batch in batches
    } == {
        route.component: route.machine_id for route in COMPONENT_ROUTES
    }


def test_partial_progress_does_not_finish_or_advance_an_operation():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)

    assert manufacturer.advance(batch, 3) == 3
    assert batch.current_operation.name == "Loading"
    assert batch.current_operation_elapsed_seconds == 3
    assert batch.completed_operations == ()
    assert batch.elapsed_processing_seconds == 3
    assert not batch.manufactured
    assert batch.status is ComponentBatchStatus.IN_PROCESS


def test_operation_transitions_only_after_required_duration():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)

    manufacturer.advance(batch, 3.5)
    assert batch.current_operation.name == "Loading"
    assert batch.current_operation_elapsed_seconds == 3.5

    consumed = manufacturer.advance(batch, 0.5)
    assert consumed == 0.5
    assert batch.completed_operations == (batch.operations[0],)
    assert batch.current_operation.name == "CNC machining"
    assert batch.current_operation_elapsed_seconds == 0
    assert batch.elapsed_processing_seconds == 4


def test_elapsed_time_advances_across_operations_deterministically():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)

    consumed = manufacturer.advance(batch, 20)
    assert consumed == 20
    assert [operation.name for operation in batch.completed_operations] == [
        "Loading",
        "CNC machining",
    ]
    assert batch.current_operation.name == "drilling"
    assert batch.current_operation_elapsed_seconds == 4
    assert batch.elapsed_processing_seconds == 20


@pytest.mark.parametrize("component", tuple(EXPECTED_COMPONENTS))
def test_all_component_batches_finish_after_their_configured_cycle(component):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(component)
    expected_cycle_time = EXPECTED_COMPONENTS[component][2]

    consumed = manufacturer.advance(batch, expected_cycle_time)

    assert consumed == expected_cycle_time
    assert batch.manufactured
    assert batch.current_operation is None
    assert len(batch.completed_operations) == len(batch.operations)
    assert batch.elapsed_processing_seconds == expected_cycle_time
    assert batch.ready_for_quality_inspection
    assert batch.status is ComponentBatchStatus.READY_FOR_QUALITY_INSPECTION


def test_excess_elapsed_time_is_not_counted_or_routed_to_another_batch():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ADJUSTABLE_ARM)

    consumed = manufacturer.advance(batch, 100)

    assert consumed == 34
    assert batch.elapsed_processing_seconds == 34
    assert batch.ready_for_quality_inspection
    assert not hasattr(batch, "approved_bin")


def test_component_cannot_become_approved_without_quality_inspection():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.LED_MODULE)

    with pytest.raises(AttributeError):
        batch.status = "APPROVED"
    assert "APPROVED" not in ComponentBatchStatus.__members__


def test_incomplete_batch_cannot_be_marked_manufactured():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.PLASTIC_HOUSING)
    manufacturer.advance(batch, 39)

    assert not batch.manufactured
    assert not batch.ready_for_quality_inspection
    with pytest.raises(AttributeError):
        batch.manufactured = True


@pytest.mark.parametrize("elapsed", [-1, math.nan, math.inf, -math.inf, "1", True])
def test_invalid_elapsed_times_are_rejected(elapsed):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)

    with pytest.raises(ValueError, match="elapsed_seconds"):
        manufacturer.advance(batch, elapsed)
    assert batch.elapsed_processing_seconds == 0


def test_invalid_component_and_operation_configuration_are_rejected():
    manufacturer = ComponentManufacturer()

    with pytest.raises(ValueError, match="unsupported component"):
        manufacturer.create_batch("Unknown component")

    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)
    batch.operations = ()
    with pytest.raises(ValueError, match="do not match"):
        manufacturer.advance(batch, 1)


def test_manufactured_batch_cannot_be_processed_again():
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ADJUSTABLE_ARM)
    manufacturer.advance(batch, PRODUCTION_CONFIGURATION.station("M02").cycle_time_seconds)

    with pytest.raises(ValueError, match="manufactured batch"):
        manufacturer.advance(batch, 1)

