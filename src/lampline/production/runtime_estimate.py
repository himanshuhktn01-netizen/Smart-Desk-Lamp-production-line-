"""Pipeline-aware estimates based on configured production station throughput."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from numbers import Real

from lampline.production.pacing import DEFAULT_SIMULATION_SPEED
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)


@dataclass(frozen=True)
class ProductionRuntimeEstimate:
    """Expected production duration and its configured throughput limits."""

    quantity: int
    simulated_duration_seconds: float
    real_duration_seconds: float
    startup_overhead_seconds: float
    pipeline_overhead_seconds: float
    throughput_interval_seconds: float
    bottleneck_machine_id: str


def estimate_production_runtime(
    quantity: int,
    *,
    simulation_speed: Real = DEFAULT_SIMULATION_SPEED,
    configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
    release_interval_seconds: Real | None = None,
    machine_capacities: Mapping[str, int] | None = None,
) -> ProductionRuntimeEstimate:
    """Estimate duration using parallel component routes and downstream pipeline.

    The first assembly waits for every parallel component route. Steady-state
    output is then limited by the slowest station or M05's release gate, with
    the final lamp incurring the full M05–M07 processing pipeline.
    """

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    if (
        isinstance(simulation_speed, bool)
        or not isinstance(simulation_speed, Real)
        or not math.isfinite(float(simulation_speed))
        or float(simulation_speed) <= 0
    ):
        raise ValueError("simulation speed must be finite and positive")
    capacities = dict(machine_capacities or {})
    configured_machine_ids = {
        station.machine_id for station in configuration.stations
    }
    if set(capacities) - configured_machine_ids:
        raise ValueError("machine capacities include an unknown station")
    for capacity in capacities.values():
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise ValueError("machine capacities must be positive integers")

    def capacity_for(machine_id: str, configured_capacity: int) -> int:
        return capacities.get(machine_id, configured_capacity)

    m05 = configuration.station(configuration.assembly_machine_id)
    m06 = configuration.station(configuration.testing_machine_id)
    m07 = configuration.station(configuration.packaging_machine_id)
    if m05 is None or m06 is None or m07 is None:
        raise ValueError("assembly, testing, and packaging stations are required")

    configured_release_interval = (
        m05.cycle_time_seconds
        / capacity_for(m05.machine_id, m05.capacity)
        if release_interval_seconds is None
        else float(release_interval_seconds)
    )
    if (
        isinstance(release_interval_seconds, bool)
        or not math.isfinite(configured_release_interval)
        or configured_release_interval <= 0
    ):
        raise ValueError("release interval must be finite and positive")

    route_stations = [
        configuration.station(route.machine_id)
        for route in configuration.component_routes
    ]
    if any(station is None for station in route_stations):
        raise ValueError("every component route must reference a configured station")
    component_stations = [station for station in route_stations if station is not None]
    startup = max(station.cycle_time_seconds for station in component_stations)

    station_throughputs = [
        (
            station.cycle_time_seconds
            / capacity_for(station.machine_id, station.capacity),
            station.machine_id,
        )
        for station in (*component_stations, m05, m06, m07)
    ]
    station_interval, bottleneck_machine_id = max(station_throughputs)
    interval = max(station_interval, configured_release_interval)
    if configured_release_interval > station_interval:
        bottleneck_machine_id = "M05"

    pipeline = (
        m05.cycle_time_seconds
        + m06.cycle_time_seconds
        + m07.cycle_time_seconds
    )
    simulated_duration = startup + (quantity - 1) * interval + pipeline
    speed = float(simulation_speed)
    return ProductionRuntimeEstimate(
        quantity=quantity,
        simulated_duration_seconds=simulated_duration,
        real_duration_seconds=simulated_duration / speed,
        startup_overhead_seconds=float(startup),
        pipeline_overhead_seconds=float(pipeline),
        throughput_interval_seconds=float(interval),
        bottleneck_machine_id=bottleneck_machine_id,
    )
