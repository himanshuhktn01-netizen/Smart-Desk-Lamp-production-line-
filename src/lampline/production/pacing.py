"""Deterministic production pacing and simulated-time control."""

from __future__ import annotations

import math
from dataclasses import dataclass
from numbers import Real
from typing import Optional

from lampline.production.stations import PRODUCTION_CONFIGURATION

_M05_STATION = PRODUCTION_CONFIGURATION.station(
    PRODUCTION_CONFIGURATION.assembly_machine_id
)
if _M05_STATION is None:
    raise ValueError("the configured assembly station is missing")

M05_RELEASE_INTERVAL_SECONDS = (
    _M05_STATION.cycle_time_seconds / _M05_STATION.capacity
)
TARGET_LAMPS_PER_HOUR = 3600.0 / M05_RELEASE_INTERVAL_SECONDS
DEFAULT_SIMULATION_SPEED = 12.0
MIN_SIMULATION_SPEED = 1.0
MAX_SIMULATION_SPEED = 20.0


@dataclass(frozen=True)
class PacingSnapshot:
    """Observable pacing configuration and simulation clock state."""

    target_lamps_per_hour: float
    release_interval_seconds: float
    simulation_speed: float
    simulation_time_seconds: float
    last_m05_release_seconds: Optional[float]


class ProductionPacing:
    """Advance simulated time only while production is running and not held."""

    def __init__(
        self,
        *,
        simulation_speed: float = DEFAULT_SIMULATION_SPEED,
        simulation_time_seconds: float = 0.0,
        last_m05_release_seconds: Optional[float] = None,
        release_interval_seconds: float = M05_RELEASE_INTERVAL_SECONDS,
    ) -> None:
        self._validate_speed(simulation_speed)
        self._validate_elapsed(simulation_time_seconds, "simulation time")
        self._validate_elapsed(release_interval_seconds, "release interval")
        if release_interval_seconds <= 0:
            raise ValueError("release interval must be positive")
        if last_m05_release_seconds is not None:
            self._validate_elapsed(last_m05_release_seconds, "last release time")
            if last_m05_release_seconds > simulation_time_seconds:
                raise ValueError("last release time cannot exceed simulation time")
        self.simulation_speed = float(simulation_speed)
        self.simulation_time_seconds = float(simulation_time_seconds)
        self.last_m05_release_seconds = last_m05_release_seconds
        self.release_interval_seconds = float(release_interval_seconds)

    @staticmethod
    def _validate_speed(speed: Real) -> None:
        if (
            isinstance(speed, bool)
            or not isinstance(speed, Real)
            or not math.isfinite(float(speed))
            or not MIN_SIMULATION_SPEED <= float(speed) <= MAX_SIMULATION_SPEED
        ):
            raise ValueError(
                f"simulation speed must be between {MIN_SIMULATION_SPEED:g}x "
                f"and {MAX_SIMULATION_SPEED:g}x"
            )

    @staticmethod
    def _validate_elapsed(value: Real, label: str) -> None:
        if (
            isinstance(value, bool)
            or not isinstance(value, Real)
            or not math.isfinite(float(value))
            or float(value) < 0
        ):
            raise ValueError(f"{label} must be a finite non-negative number")

    def set_speed(self, speed: Real, *, production_stopped: bool) -> float:
        """Set simulation speed only while engine production is stopped."""

        self._validate_speed(speed)
        if not production_stopped:
            raise RuntimeError("simulation speed may only change while production is stopped")
        self.simulation_speed = float(speed)
        return self.simulation_speed

    def advance(
        self,
        real_elapsed_seconds: Real,
        *,
        production_running: bool,
        held: bool = False,
    ) -> float:
        """Advance and return simulated seconds for a real-time interval."""

        self._validate_elapsed(real_elapsed_seconds, "real elapsed time")
        if not production_running or held:
            return 0.0
        simulated = float(real_elapsed_seconds) * self.simulation_speed
        self.simulation_time_seconds += simulated
        return simulated

    def may_release_m05(self, simulation_time_seconds: Optional[float] = None) -> bool:
        """Whether the next assembly may be released at the current simulation time."""

        now = (
            self.simulation_time_seconds
            if simulation_time_seconds is None
            else simulation_time_seconds
        )
        self._validate_elapsed(now, "simulation time")
        if self.last_m05_release_seconds is None:
            return True
        return (
            now - self.last_m05_release_seconds
            >= self.release_interval_seconds
        )

    def record_m05_release(self, simulation_time_seconds: Optional[float] = None) -> None:
        """Record a successful M05 release without advancing production counts."""

        now = (
            self.simulation_time_seconds
            if simulation_time_seconds is None
            else simulation_time_seconds
        )
        self._validate_elapsed(now, "simulation time")
        if not self.may_release_m05(now):
            raise ValueError("M05 release interval has not elapsed")
        self.last_m05_release_seconds = float(now)

    def snapshot(self) -> PacingSnapshot:
        """Return immutable pacing information for monitoring and tests."""

        return PacingSnapshot(
            target_lamps_per_hour=3600.0 / self.release_interval_seconds,
            release_interval_seconds=self.release_interval_seconds,
            simulation_speed=self.simulation_speed,
            simulation_time_seconds=self.simulation_time_seconds,
            last_m05_release_seconds=self.last_m05_release_seconds,
        )