"""Static machine, station, and routing configuration.

This module describes the production line only. It does not execute operations
or manage runtime machine state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from lampline.core.models import ComponentType


MIN_MACHINE_CAPACITY = 1
MAX_MACHINE_CAPACITY = 4
DEFAULT_MACHINE_CAPACITY = 1
APPROVED_COMPONENT_BIN = "approved_bins"


@dataclass(frozen=True)
class OperationConfiguration:
    """A named station operation and its nominal duration in seconds."""

    name: str
    duration_seconds: int

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("operation name must not be empty")
        if self.duration_seconds <= 0:
            raise ValueError("operation duration must be positive")


@dataclass(frozen=True)
class StationConfiguration:
    """Static configuration for one machine and its ordered operations."""

    machine_id: str
    name: str
    operations: tuple[OperationConfiguration, ...]
    capacity: int = DEFAULT_MACHINE_CAPACITY

    def __post_init__(self) -> None:
        if not self.machine_id.strip():
            raise ValueError("machine ID must not be empty")
        if not self.name.strip():
            raise ValueError("machine name must not be empty")
        if not self.operations:
            raise ValueError("a station must define at least one operation")
        if not MIN_MACHINE_CAPACITY <= self.capacity <= MAX_MACHINE_CAPACITY:
            raise ValueError(
                f"machine capacity must be between {MIN_MACHINE_CAPACITY} "
                f"and {MAX_MACHINE_CAPACITY}"
            )

    @property
    def cycle_time_seconds(self) -> int:
        """Return the sum of operation durations for one cycle."""

        return sum(operation.duration_seconds for operation in self.operations)


@dataclass(frozen=True)
class ComponentProductionRoute:
    """Route one manufactured component to its independent station."""

    component: ComponentType
    machine_id: str

    def __post_init__(self) -> None:
        if not self.machine_id.strip():
            raise ValueError("route machine ID must not be empty")


@dataclass(frozen=True)
class ProductionConfiguration:
    """Complete static configuration for stations and finished-lamp flow."""

    stations: tuple[StationConfiguration, ...]
    component_routes: tuple[ComponentProductionRoute, ...]
    approved_bin: str
    assembly_machine_id: str
    testing_machine_id: str
    packaging_machine_id: str
    required_components: tuple[tuple[ComponentType, int], ...]

    def __post_init__(self) -> None:
        station_ids = tuple(station.machine_id for station in self.stations)
        if len(set(station_ids)) != len(station_ids):
            raise ValueError("station machine IDs must be unique")
        if not self.stations:
            raise ValueError("configuration must include at least one station")

        component_types = tuple(route.component for route in self.component_routes)
        if len(set(component_types)) != len(component_types):
            raise ValueError("each component must have exactly one production route")
        if set(component_types) != set(ComponentType):
            raise ValueError("each manufactured component must have a production route")
        route_machine_ids = tuple(route.machine_id for route in self.component_routes)
        if len(set(route_machine_ids)) != len(route_machine_ids):
            raise ValueError("component production routes must use independent stations")
        if any(route.machine_id not in station_ids for route in self.component_routes):
            raise ValueError("component routes must reference configured stations")

        if not self.approved_bin.strip():
            raise ValueError("approved component bin name must not be empty")
        downstream_ids = (
            self.assembly_machine_id,
            self.testing_machine_id,
            self.packaging_machine_id,
        )
        if len(set(downstream_ids)) != len(downstream_ids):
            raise ValueError("assembly, testing, and packaging stations must be distinct")
        if any(machine_id not in station_ids for machine_id in downstream_ids):
            raise ValueError("production flow must reference configured stations")
        if set(route_machine_ids) & set(downstream_ids):
            raise ValueError(
                "component production stations must be separate from downstream stations"
            )

        required = dict(self.required_components)
        if (
            len(required) != len(self.required_components)
            or required != {component: 1 for component in ComponentType}
        ):
            raise ValueError(
                "each finished lamp must require exactly one of every component"
            )

    @property
    def assembly_flow(self) -> tuple[str, ...]:
        """Return the approved-bin-to-packaging sequence of machine IDs."""

        return (
            self.approved_bin,
            self.assembly_machine_id,
            self.testing_machine_id,
            self.packaging_machine_id,
        )

    @property
    def production_flow(self) -> tuple[str, ...]:
        """Return the component-to-packaging production flow."""

        return ("component production", *self.assembly_flow)

    def station(self, machine_id: str) -> Optional[StationConfiguration]:
        """Find a station configuration by machine ID."""

        return next(
            (station for station in self.stations if station.machine_id == machine_id),
            None,
        )


def _operations(*steps: tuple[str, int]) -> tuple[OperationConfiguration, ...]:
    """Build an ordered immutable operation sequence from name-duration pairs."""

    return tuple(OperationConfiguration(name, duration) for name, duration in steps)


STATIONS: tuple[StationConfiguration, ...] = (
    StationConfiguration(
        machine_id="M01",
        name="Aluminium Base",
        operations=_operations(
            ("Loading", 4),
            ("CNC machining", 12),
            ("drilling", 8),
            ("deburring", 6),
            ("finishing", 10),
        ),
    ),
    StationConfiguration(
        machine_id="M02",
        name="Adjustable Arm",
        operations=_operations(
            ("Cutting", 8),
            ("drilling", 8),
            ("joint preparation", 10),
            ("finishing", 8),
        ),
    ),
    StationConfiguration(
        machine_id="M03",
        name="Plastic Housing",
        operations=_operations(
            ("Material preparation", 5),
            ("melting", 10),
            ("injection moulding", 8),
            ("cooling", 12),
            ("ejection", 5),
        ),
    ),
    StationConfiguration(
        machine_id="M04",
        name="LED Module",
        operations=_operations(
            ("PCB preparation", 6),
            ("component placement", 8),
            ("soldering", 10),
            ("electrical test", 7),
            ("LED test", 5),
        ),
    ),
    StationConfiguration(
        machine_id="M05",
        name="Final Assembly",
        operations=_operations(
            ("Base assembly", 12),
            ("arm assembly", 15),
            ("head assembly", 12),
            ("electrical connection", 20),
            ("integration", 10),
        ),
    ),
    StationConfiguration(
        machine_id="M06",
        name="Final Testing",
        operations=_operations(
            ("Power test", 5),
            ("brightness test", 8),
            ("stability test", 8),
            ("USB-C test", 7),
            ("appearance inspection", 7),
            ("variant-specific test", 10),
        ),
    ),
    StationConfiguration(
        machine_id="M07",
        name="Packaging",
        operations=_operations(
            ("Preparation", 6),
            ("lamp placement", 8),
            ("accessories", 5),
            ("sealing", 6),
            ("labelling", 5),
            ("shipping record", 5),
        ),
    ),
)

COMPONENT_ROUTES: tuple[ComponentProductionRoute, ...] = (
    ComponentProductionRoute(ComponentType.ALUMINIUM_BASE, "M01"),
    ComponentProductionRoute(ComponentType.ADJUSTABLE_ARM, "M02"),
    ComponentProductionRoute(ComponentType.PLASTIC_HOUSING, "M03"),
    ComponentProductionRoute(ComponentType.LED_MODULE, "M04"),
)

PRODUCTION_CONFIGURATION = ProductionConfiguration(
    stations=STATIONS,
    component_routes=COMPONENT_ROUTES,
    approved_bin=APPROVED_COMPONENT_BIN,
    assembly_machine_id="M05",
    testing_machine_id="M06",
    packaging_machine_id="M07",
    required_components=tuple((component, 1) for component in ComponentType),
)