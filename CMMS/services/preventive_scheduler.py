"""Idempotent generation of preventive work orders from engine simulation time."""

from __future__ import annotations

from collections.abc import Callable
import math

from CMMS.repositories.maintenance_repository import MaintenanceRepository


class PreventiveScheduler:
    """Generate due occurrences using the persisted production simulation clock."""

    def __init__(
        self,
        repository: MaintenanceRepository,
        *,
        created_at: Callable[[], str],
    ) -> None:
        self.repository = repository
        self._created_at = created_at

    def run(self, simulation_seconds: float) -> int:
        """Create all due recurring orders and return the number newly generated."""

        if (
            isinstance(simulation_seconds, bool)
            or not math.isfinite(simulation_seconds)
            or simulation_seconds < 0
        ):
            raise ValueError("simulation time must be finite and non-negative")
        created_at = self._created_at()
        created = self.repository.generate_due_preventive_orders(
            simulation_seconds,
            created_at=created_at,
        )
        self.repository.refresh_preventive_statuses(
            simulation_seconds,
            occurred_at=created_at,
        )
        return len(created)
