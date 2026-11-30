"""Tests for static machine and production station configuration."""

import pytest

from lampline.core.models import ComponentType
from lampline.production.stations import (
    APPROVED_COMPONENT_BIN,
    COMPONENT_ROUTES,
    MAX_MACHINE_CAPACITY,
    MIN_MACHINE_CAPACITY,
    PRODUCTION_CONFIGURATION,
    STATIONS,
    ComponentProductionRoute,
    OperationConfiguration,
    ProductionConfiguration,
    StationConfiguration,
)


EXPECTED_STATIONS = {
    "M01": (
        "Aluminium Base",
        [
            ("Loading", 4),
            ("CNC machining", 12),
            ("drilling", 8),
            ("deburring", 6),
            ("finishing", 10),
        ],
        40,
    ),
    "M02": (
        "Adjustable Arm",
        [
            ("Cutting", 8),
            ("drilling", 8),
            ("joint preparation", 10),
            ("finishing", 8),
        ],
        34,
    ),
    "M03": (
        "Plastic Housing",
        [
            ("Material preparation", 5),
            ("melting", 10),
            ("injection moulding", 8),
            ("cooling", 12),
            ("ejection", 5),
        ],
        40,
    ),
    "M04": (
        "LED Module",
        [
            ("PCB preparation", 6),
            ("component placement", 8),
            ("soldering", 10),
            ("electrical test", 7),
            ("LED test", 5),
        ],
        36,
    ),
    "M05": (
        "Final Assembly",
        [
            ("Base assembly", 12),
            ("arm assembly", 15),
            ("head assembly", 12),
            ("electrical connection", 20),
            ("integration", 10),
        ],
        69,
    ),
    "M06": (
        "Final Testing",
        [
            ("Power test", 5),
            ("brightness test", 8),
            ("stability test", 8),
            ("USB-C test", 7),
            ("appearance inspection", 7),
            ("variant-specific test", 10),
        ],
        45,
    ),
    "M07": (
        "Packaging",
        [
            ("Preparation", 6),
            ("lamp placement", 8),
            ("accessories", 5),
            ("sealing", 6),
            ("labelling", 5),
            ("shipping record", 5),
        ],
        35,
    ),
}


def test_machine_ids_names_operation_sequences_and_cycle_times():
    assert len(STATIONS) == 7
    assert [station.machine_id for station in STATIONS] == list(EXPECTED_STATIONS)

    for station in STATIONS:
        expected_name, expected_operations, expected_cycle = EXPECTED_STATIONS[
            station.machine_id
        ]
        assert station.name == expected_name
        assert [
            (operation.name, operation.duration_seconds)
            for operation in station.operations
        ] == expected_operations
        assert station.cycle_time_seconds == expected_cycle


def test_component_routes_are_independent_and_match_component_stations():
    assert {
        route.component: route.machine_id for route in COMPONENT_ROUTES
    } == {
        ComponentType.ALUMINIUM_BASE: "M01",
        ComponentType.ADJUSTABLE_ARM: "M02",
        ComponentType.PLASTIC_HOUSING: "M03",
        ComponentType.LED_MODULE: "M04",
    }


def test_finished_lamp_flow_requires_all_components_and_orders_stations():
    config = PRODUCTION_CONFIGURATION

    assert config.production_flow == (
        "component production",
        APPROVED_COMPONENT_BIN,
        "M05",
        "M06",
        "M07",
    )
    assert dict(config.required_components) == {
        component: 1 for component in ComponentType
    }


def test_default_capacity_and_configurable_capacity_bounds():
    assert all(station.capacity == 1 for station in STATIONS)
    assert MIN_MACHINE_CAPACITY == 1
    assert MAX_MACHINE_CAPACITY == 4

    station = PRODUCTION_CONFIGURATION.station("M01")
    assert station is not None
    assert StationConfiguration(
        machine_id="M01-copy",
        name="Station",
        operations=(OperationConfiguration("Operation", 1),),
        capacity=4,
    ).capacity == 4

    with pytest.raises(ValueError, match="capacity"):
        StationConfiguration(
            machine_id="M-invalid",
            name="Station",
            operations=(OperationConfiguration("Operation", 1),),
            capacity=5,
        )
    with pytest.raises(ValueError, match="capacity"):
        StationConfiguration(
            machine_id="M-invalid",
            name="Station",
            operations=(OperationConfiguration("Operation", 1),),
            capacity=0,
        )


def test_invalid_operation_configuration_is_rejected():
    with pytest.raises(ValueError, match="duration"):
        OperationConfiguration("Invalid", 0)
    with pytest.raises(ValueError, match="name"):
        OperationConfiguration(" ", 1)


def test_production_configuration_rejects_missing_component_route():
    with pytest.raises(ValueError, match="each manufactured component"):
        ProductionConfiguration(
            stations=STATIONS,
            component_routes=COMPONENT_ROUTES[:-1],
            approved_bin=APPROVED_COMPONENT_BIN,
            assembly_machine_id="M05",
            testing_machine_id="M06",
            packaging_machine_id="M07",
            required_components=tuple((component, 1) for component in ComponentType),
        )


def test_production_configuration_requires_independent_component_stations():
    routes = (
        ComponentProductionRoute(ComponentType.ALUMINIUM_BASE, "M01"),
        ComponentProductionRoute(ComponentType.ADJUSTABLE_ARM, "M01"),
        *COMPONENT_ROUTES[2:],
    )
    with pytest.raises(ValueError, match="independent"):
        ProductionConfiguration(
            stations=STATIONS,
            component_routes=routes,
            approved_bin=APPROVED_COMPONENT_BIN,
            assembly_machine_id="M05",
            testing_machine_id="M06",
            packaging_machine_id="M07",
            required_components=tuple((component, 1) for component in ComponentType),
        )


def test_production_configuration_rejects_invalid_bill_of_materials():
    with pytest.raises(ValueError, match="exactly one"):
        ProductionConfiguration(
            stations=STATIONS,
            component_routes=COMPONENT_ROUTES,
            approved_bin=APPROVED_COMPONENT_BIN,
            assembly_machine_id="M05",
            testing_machine_id="M06",
            packaging_machine_id="M07",
            required_components=tuple(
                (component, 2 if component is ComponentType.LED_MODULE else 1)
                for component in ComponentType
            ),
        )
