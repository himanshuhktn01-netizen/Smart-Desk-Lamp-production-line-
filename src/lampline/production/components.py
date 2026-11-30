"""Deterministic component-batch manufacturing progress.

The manufacturer advances batches against static station configurations. It
does not control machine state, persist data, or place batches into inventory.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from numbers import Real
from uuid import uuid4

from lampline.core.models import ComponentType
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    OperationConfiguration,
    ProductionConfiguration,
)


_COMPLETION_TOLERANCE_SECONDS = 1e-12


class ComponentBatchStatus(str, Enum):
    """Manufacturing status of a component batch."""

    IN_PROCESS = "IN_PROCESS"
    READY_FOR_QUALITY_INSPECTION = "READY_FOR_QUALITY_INSPECTION"


@dataclass
class ComponentBatch:
    """A uniquely identified batch with private, incrementally updated progress."""

    component: ComponentType
    machine_id: str
    operations: tuple[OperationConfiguration, ...]
    batch_id: str = field(default_factory=lambda: str(uuid4()))
    _current_operation_index: int = field(default=0, init=False, repr=False)
    _current_operation_elapsed_seconds: float = field(default=0.0, init=False, repr=False)
    _elapsed_processing_seconds: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.component, str):
            self.component = ComponentType(self.component)
        if not self.batch_id.strip():
            raise ValueError("batch ID must not be empty")
        if not self.machine_id.strip():
            raise ValueError("machine ID must not be empty")
        if not self.operations:
            raise ValueError("a batch must have at least one operation")
        if any(not isinstance(operation, OperationConfiguration) for operation in self.operations):
            raise ValueError("batch operations must be operation configurations")

    @property
    def id(self) -> str:
        """Return the unique batch identifier."""

        return self.batch_id

    @property
    def current_operation(self) -> OperationConfiguration | None:
        """Return the active operation, or ``None`` after all operations finish."""

        if self.manufactured:
            return None
        return self.operations[self._current_operation_index]

    @property
    def current_operation_index(self) -> int:
        """Return the zero-based index of the active operation."""

        return self._current_operation_index

    @property
    def current_operation_elapsed_seconds(self) -> float:
        """Return elapsed seconds in the active operation."""

        return self._current_operation_elapsed_seconds

    @property
    def completed_operations(self) -> tuple[OperationConfiguration, ...]:
        """Return the ordered operations completed by this batch."""

        return self.operations[: self._current_operation_index]

    @property
    def elapsed_processing_seconds(self) -> float:
        """Return total processing time consumed by completed and active steps."""

        return self._elapsed_processing_seconds

    @property
    def manufactured(self) -> bool:
        """Whether every configured operation has completed."""

        return self._current_operation_index == len(self.operations)

    @property
    def ready_for_quality_inspection(self) -> bool:
        """Whether manufacturing is complete and the batch awaits inspection."""

        return self.status is ComponentBatchStatus.READY_FOR_QUALITY_INSPECTION

    @property
    def status(self) -> ComponentBatchStatus:
        """Return manufacturing status; quality approval is intentionally absent."""

        if self.manufactured:
            return ComponentBatchStatus.READY_FOR_QUALITY_INSPECTION
        return ComponentBatchStatus.IN_PROCESS


class ComponentManufacturer:
    """Create and advance component batches using station configuration."""

    def __init__(
        self,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
    ) -> None:
        self._configuration = configuration

    def create_batch(self, component: ComponentType) -> ComponentBatch:
        """Create a batch for a component's configured independent route."""

        if isinstance(component, str):
            try:
                component = ComponentType(component)
            except ValueError as error:
                raise ValueError(f"unsupported component: {component}") from error

        route = next(
            (
                configured_route
                for configured_route in self._configuration.component_routes
                if configured_route.component is component
            ),
            None,
        )
        if route is None:
            raise ValueError(f"unsupported component: {component}")

        station = self._configuration.station(route.machine_id)
        if station is None:
            raise ValueError(f"no configured station for component {component.value}")
        return ComponentBatch(
            component=component,
            machine_id=station.machine_id,
            operations=station.operations,
        )

    def advance(self, batch: ComponentBatch, elapsed_seconds: Real) -> float:
        """Advance a batch and return the processing seconds actually consumed.

        Excess supplied time is not carried into another batch or operation
        after manufacturing completes.
        """

        self._validate_batch(batch)
        if isinstance(elapsed_seconds, bool) or not isinstance(elapsed_seconds, Real):
            raise ValueError("elapsed_seconds must be a finite non-negative number")
        elapsed = float(elapsed_seconds)
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError("elapsed_seconds must be a finite non-negative number")
        if batch.manufactured:
            raise ValueError("cannot advance a manufactured batch")

        remaining = elapsed
        consumed = 0.0
        while remaining > 0 and not batch.manufactured:
            operation = batch.current_operation
            if operation is None:
                break

            needed = operation.duration_seconds - batch._current_operation_elapsed_seconds
            if remaining + _COMPLETION_TOLERANCE_SECONDS >= needed:
                batch._current_operation_elapsed_seconds = 0.0
                batch._elapsed_processing_seconds += needed
                consumed += needed
                remaining = max(0.0, remaining - needed)
                batch._current_operation_index += 1
            else:
                batch._current_operation_elapsed_seconds += remaining
                batch._elapsed_processing_seconds += remaining
                consumed += remaining
                remaining = 0.0

        return consumed

    def _validate_batch(self, batch: ComponentBatch) -> None:
        if not isinstance(batch, ComponentBatch):
            raise ValueError("batch must be a ComponentBatch")

        route = next(
            (
                configured_route
                for configured_route in self._configuration.component_routes
                if configured_route.component is batch.component
            ),
            None,
        )
        if route is None:
            raise ValueError(f"unsupported component: {batch.component}")
        station = self._configuration.station(route.machine_id)
        if (
            station is None
            or batch.machine_id != station.machine_id
            or batch.operations != station.operations
        ):
            raise ValueError("batch operations do not match its configured component route")
        if not 0 <= batch._current_operation_index <= len(batch.operations):
            raise ValueError("batch has an invalid current operation")

        current_elapsed = batch._current_operation_elapsed_seconds
        if batch.manufactured:
            if current_elapsed != 0:
                raise ValueError("completed batch cannot have an active operation")
        elif not 0 <= current_elapsed < batch.current_operation.duration_seconds:
            raise ValueError("batch has invalid elapsed time for its current operation")

        expected_elapsed = sum(
            operation.duration_seconds for operation in batch.completed_operations
        ) + current_elapsed
        if not math.isclose(
            batch._elapsed_processing_seconds,
            expected_elapsed,
            rel_tol=0.0,
            abs_tol=_COMPLETION_TOLERANCE_SECONDS,
        ):
            raise ValueError("batch processing time is inconsistent with its operations")