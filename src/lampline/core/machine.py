"""Deterministic runtime progress for configured production machines."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from numbers import Real
from typing import Optional

from lampline.core.models import ComponentType
from lampline.production.components import ComponentBatch, ComponentManufacturer
from lampline.production.stations import (
    MAX_MACHINE_CAPACITY,
    MIN_MACHINE_CAPACITY,
    OperationConfiguration,
    StationConfiguration,
)


class JobKind(str, Enum):
    """Production flow stage assigned to one machine runtime job."""

    COMPONENT = "COMPONENT"
    ASSEMBLY = "ASSEMBLY"
    FINAL_TEST = "FINAL_TEST"
    PACKAGING = "PACKAGING"


class RuntimeJobStatus(str, Enum):
    """Persistable lifecycle states of a machine job."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING_QC = "WAITING_QC"
    WAITING_BIN = "WAITING_BIN"
    WAITING_REWORK = "WAITING_REWORK"
    WAITING_FINAL_TEST = "WAITING_FINAL_TEST"
    WAITING_MATERIAL = "WAITING_MATERIAL"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    INTERRUPTED = "INTERRUPTED"
    SCRAPPED = "SCRAPPED"


@dataclass
class RuntimeJob:
    """A single subject progressing through one station's operation sequence."""

    job_id: str
    order_id: str
    machine_id: str
    kind: JobKind
    operations: tuple[OperationConfiguration, ...]
    component_type: Optional[ComponentType] = None
    subject_id: Optional[str] = None
    status: RuntimeJobStatus = RuntimeJobStatus.QUEUED
    current_operation_index: int = 0
    operation_elapsed_seconds: float = 0.0
    total_elapsed_seconds: float = 0.0
    created_at: Optional[datetime] = None
    component_batch: Optional[ComponentBatch] = field(default=None, repr=False)
    pause_after_operation: bool = field(default=False, repr=False)
    stop_after_operation: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if not self.job_id or not self.order_id or not self.machine_id:
            raise ValueError("job, order, and machine IDs must not be empty")
        if not self.operations:
            raise ValueError("runtime job requires configured operations")
        if isinstance(self.kind, str):
            self.kind = JobKind(self.kind)
        if isinstance(self.status, str):
            self.status = RuntimeJobStatus(self.status)
        if self.component_type is not None and isinstance(self.component_type, str):
            self.component_type = ComponentType(self.component_type)
        if self.kind is JobKind.COMPONENT and self.component_type is None:
            raise ValueError("component jobs require a component type")
        if self.kind is not JobKind.COMPONENT and self.component_type is not None:
            raise ValueError("only component jobs may specify a component type")
        if not 0 <= self.current_operation_index <= len(self.operations):
            raise ValueError("runtime job has an invalid operation index")
        if (
            self.operation_elapsed_seconds < 0
            or self.total_elapsed_seconds < 0
            or not math.isfinite(self.operation_elapsed_seconds)
            or not math.isfinite(self.total_elapsed_seconds)
        ):
            raise ValueError("runtime job elapsed time must be finite and non-negative")
        if self.current_operation_index == len(self.operations):
            if self.operation_elapsed_seconds != 0:
                raise ValueError("completed runtime job cannot have active operation time")
        elif self.operation_elapsed_seconds >= self.operations[
            self.current_operation_index
        ].duration_seconds:
            raise ValueError("runtime job elapsed time exceeds its current operation")
        expected_elapsed = sum(
            operation.duration_seconds
            for operation in self.operations[: self.current_operation_index]
        ) + self.operation_elapsed_seconds
        if not math.isclose(
            self.total_elapsed_seconds,
            expected_elapsed,
            rel_tol=0.0,
            abs_tol=1e-12,
        ):
            raise ValueError("runtime job elapsed time conflicts with its operation progress")
        if self.created_at is not None and (
            self.created_at.tzinfo is None or self.created_at.utcoffset() is None
        ):
            raise ValueError("runtime job creation timestamp must be timezone-aware")

    @property
    def current_operation(self) -> Optional[OperationConfiguration]:
        """Return the active operation, or ``None`` after the station cycle."""

        if self.is_complete:
            return None
        return self.operations[self.current_operation_index]

    @property
    def completed_operations(self) -> tuple[OperationConfiguration, ...]:
        """Return all operations completed in sequence."""

        return self.operations[: self.current_operation_index]

    @property
    def is_complete(self) -> bool:
        """Whether every configured operation has completed."""

        return self.current_operation_index == len(self.operations)

    def bind_component_batch(self, batch: ComponentBatch) -> None:
        """Attach the existing component model used by M01–M04 progress."""

        if self.kind is not JobKind.COMPONENT or batch.component is not self.component_type:
            raise ValueError("component batch does not match the runtime job")
        if batch.machine_id != self.machine_id or batch.operations != self.operations:
            raise ValueError("component batch route does not match the runtime job")
        if self.subject_id is not None and self.subject_id != batch.batch_id:
            raise ValueError("component batch ID conflicts with the runtime job")
        self.subject_id = batch.batch_id
        self.component_batch = batch
        self._validate_component_progress()

    def advance(
        self,
        elapsed_seconds: Real,
        *,
        component_manufacturer: Optional[ComponentManufacturer] = None,
        stop_at_operation_boundary: bool = False,
    ) -> float:
        """Advance deterministically and return the time consumed by this job."""

        if isinstance(elapsed_seconds, bool) or not isinstance(elapsed_seconds, Real):
            raise ValueError("elapsed time must be a finite non-negative number")
        elapsed = float(elapsed_seconds)
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError("elapsed time must be a finite non-negative number")
        if self.status is not RuntimeJobStatus.RUNNING:
            raise ValueError("only a running job can advance")
        if self.is_complete:
            return 0.0
        if self.kind is JobKind.COMPONENT:
            if self.component_batch is None or component_manufacturer is None:
                raise ValueError(
                    "component job progress requires its manufacturer and batch"
                )

        remaining = elapsed
        consumed = 0.0
        initial_index = self.current_operation_index
        while remaining > 0 and not self.is_complete:
            operation = self.operations[self.current_operation_index]
            needed = operation.duration_seconds - self.operation_elapsed_seconds
            step = min(remaining, needed)
            if self.kind is JobKind.COMPONENT:
                if self.component_batch is None or component_manufacturer is None:
                    raise ValueError(
                        "component job progress requires its manufacturer and batch"
                    )
                component_manufacturer.advance(self.component_batch, step)
                self.current_operation_index = self.component_batch.current_operation_index
                self.operation_elapsed_seconds = (
                    self.component_batch.current_operation_elapsed_seconds
                )
                self.total_elapsed_seconds = (
                    self.component_batch.elapsed_processing_seconds
                )
            else:
                self.operation_elapsed_seconds += step
                self.total_elapsed_seconds += step
                if math.isclose(
                    self.operation_elapsed_seconds,
                    operation.duration_seconds,
                    rel_tol=0.0,
                    abs_tol=1e-12,
                ):
                    self.operation_elapsed_seconds = 0.0
                    self.current_operation_index += 1

            consumed += step
            remaining -= step
            if stop_at_operation_boundary and self.current_operation_index > initial_index:
                break
        return consumed

    def _validate_component_progress(self) -> None:
        batch = self.component_batch
        if batch is None:
            return
        if (
            batch.current_operation_index != self.current_operation_index
            or not math.isclose(
                batch.current_operation_elapsed_seconds,
                self.operation_elapsed_seconds,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
            or not math.isclose(
                batch.elapsed_processing_seconds,
                self.total_elapsed_seconds,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
        ):
            raise ValueError("component batch progress conflicts with runtime job")


class MachineRuntime:
    """Capacity-limited operation scheduler for one configured machine."""

    def __init__(
        self,
        station: StationConfiguration,
        capacity: Optional[int] = None,
    ) -> None:
        self.station = station
        self.capacity = station.capacity if capacity is None else capacity
        self._validate_capacity(self.capacity)
        self._jobs: dict[str, RuntimeJob] = {}

    @staticmethod
    def _validate_capacity(capacity: int) -> None:
        if (
            isinstance(capacity, bool)
            or not isinstance(capacity, int)
            or not MIN_MACHINE_CAPACITY <= capacity <= MAX_MACHINE_CAPACITY
        ):
            raise ValueError(
                f"machine capacity must be between {MIN_MACHINE_CAPACITY} "
                f"and {MAX_MACHINE_CAPACITY}"
            )

    @property
    def jobs(self) -> tuple[RuntimeJob, ...]:
        """Return jobs in their insertion order."""

        return tuple(self._jobs.values())

    @property
    def running_jobs(self) -> tuple[RuntimeJob, ...]:
        """Return jobs currently occupying machine capacity."""

        return tuple(
            job
            for job in self._jobs.values()
            if job.status is RuntimeJobStatus.RUNNING
        )

    @property
    def available_capacity(self) -> int:
        """Return unoccupied runtime slots."""

        return max(0, self.capacity - len(self.running_jobs))

    def enqueue(self, job: RuntimeJob) -> None:
        """Add a queued job that follows this station's configured operations."""

        if job.machine_id != self.station.machine_id:
            raise ValueError("runtime job belongs to a different machine")
        if job.operations != self.station.operations:
            raise ValueError("runtime job operation sequence conflicts with station")
        if job.job_id in self._jobs:
            raise ValueError(f"duplicate runtime job: {job.job_id}")
        self._jobs[job.job_id] = job

    def remove_job(self, job_id: str) -> Optional[RuntimeJob]:
        """Release one persisted terminal job from this machine's runtime queue."""

        return self._jobs.pop(job_id, None)

    def remove_terminal_jobs_for_orders(self, order_ids: set[str]) -> None:
        """Remove only terminal in-memory jobs for a committed order clear."""

        terminal = {
            RuntimeJobStatus.COMPLETED,
            RuntimeJobStatus.INTERRUPTED,
            RuntimeJobStatus.SCRAPPED,
        }
        for job in tuple(self._jobs.values()):
            if job.order_id not in order_ids:
                continue
            if job.status not in terminal:
                raise RuntimeError("cannot remove a non-terminal production job")
            self._jobs.pop(job.job_id)

    def clear_jobs(self) -> None:
        """Discard in-memory jobs after the corresponding persistent reset commits."""

        self._jobs.clear()

    def activate_available(self) -> tuple[RuntimeJob, ...]:
        """Start queued jobs until all configured capacity slots are occupied."""

        started: list[RuntimeJob] = []
        for job in self._jobs.values():
            if self.available_capacity == 0:
                break
            if job.status is RuntimeJobStatus.QUEUED:
                job.status = RuntimeJobStatus.RUNNING
                started.append(job)
        return tuple(started)

    def advance_running(
        self,
        elapsed_seconds: Real,
        *,
        component_manufacturer: Optional[ComponentManufacturer] = None,
    ) -> tuple[RuntimeJob, ...]:
        """Advance every running job in parallel by the same simulated interval."""

        completed: list[RuntimeJob] = []
        for job in self.running_jobs:
            at_boundary = job.stop_after_operation or job.pause_after_operation
            old_index = job.current_operation_index
            job.advance(
                elapsed_seconds,
                component_manufacturer=component_manufacturer,
                stop_at_operation_boundary=at_boundary,
            )
            boundary_reached = job.current_operation_index > old_index or job.is_complete
            if job.pause_after_operation and boundary_reached:
                job.pause_after_operation = False
                if not job.is_complete:
                    job.status = RuntimeJobStatus.PAUSED
            if job.stop_after_operation and boundary_reached:
                job.stop_after_operation = False
                if not job.is_complete:
                    job.status = RuntimeJobStatus.QUEUED
            if job.is_complete:
                completed.append(job)
        return tuple(completed)

    def pause_running_immediately(self) -> None:
        """Hold every active operation without advancing simulated time."""

        for job in self.running_jobs:
            job.status = RuntimeJobStatus.PAUSED

    def resume_paused(self) -> tuple[RuntimeJob, ...]:
        """Queue previously paused jobs for normal capacity scheduling."""

        for job in self._jobs.values():
            if job.status is RuntimeJobStatus.PAUSED:
                job.status = RuntimeJobStatus.QUEUED
        return self.activate_available()

    def set_capacity(self, capacity: int) -> None:
        """Update capacity without interrupting jobs already in progress."""

        self._validate_capacity(capacity)
        if capacity < len(self.running_jobs):
            raise ValueError("capacity cannot be less than active machine jobs")
        self.capacity = capacity