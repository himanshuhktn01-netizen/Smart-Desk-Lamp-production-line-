"""Central orchestration for the adaptive smart desk lamp production line."""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from numbers import Real
from typing import Callable, Iterable, Mapping, Optional
from uuid import uuid4

from lampline.core.events import FactoryEvent
from lampline.core.machine import (
    JobKind,
    MachineRuntime,
    RuntimeJob,
    RuntimeJobStatus,
)
from lampline.core.models import (
    ComponentType,
    FaultSeverity,
    LampVariant,
    MachineState,
)
from lampline.core.state_manager import MachineStateTransition, StateManager
from lampline.production.assembly import FinalAssembly
from lampline.production.components import ComponentBatch, ComponentManufacturer
from lampline.production.final_testing import (
    FinalTestOutcome,
    FinalTestRecord,
    FinalTesting,
    OperationTestResult,
)
from lampline.production.fault_manager import (
    AuthorizationCheck,
    FaultManager,
)
from lampline.production.inventory import (
    BOMNotConfiguredError,
    BinFullError,
    DuplicateComponentError,
    InsufficientComponentsError,
    InsufficientMaterialError,
    InventoryManager,
)
from lampline.production.packaging import (
    DuplicatePackagingError,
    Packaging,
)
from lampline.production.pacing import (
    DEFAULT_SIMULATION_SPEED,
    ProductionPacing,
    PacingSnapshot,
)
from lampline.production.quality import (
    InspectionOutcome,
    QualityControl,
    QualityInspection,
)
from lampline.production.rework import ReworkManager, ReworkRecord
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)
from lampline.storage.database import Database


class EngineStatus(str, Enum):
    """Observable lifecycle state of the complete production line."""

    STOPPED = "STOPPED"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    HELD = "HELD"
    RECOVERY_REQUIRED = "RECOVERY REQUIRED"


class ProductionOrderStatus(str, Enum):
    """Observable progress stages for one explicitly requested lamp."""

    QUEUED = "QUEUED"
    COMPONENTS_IN_PROGRESS = "COMPONENTS_IN_PROGRESS"
    WAITING_COMPONENTS = "WAITING_COMPONENTS"
    WAITING_QC = "WAITING_QC"
    WAITING_REWORK = "WAITING_REWORK"
    COMPONENTS_READY = "COMPONENTS_READY"
    WAITING_ASSEMBLY_MATERIAL = "WAITING_ASSEMBLY_MATERIAL"
    ASSEMBLY_IN_PROGRESS = "ASSEMBLY_IN_PROGRESS"
    TESTING = "TESTING"
    WAITING_FINAL_TEST = "WAITING_FINAL_TEST"
    WAITING_FINAL_REWORK = "WAITING_FINAL_REWORK"
    TESTED_PASS = "TESTED_PASS"
    WAITING_PACKAGING_MATERIAL = "WAITING_PACKAGING_MATERIAL"
    PACKAGED = "PACKAGED"
    SCRAPPED = "SCRAPPED"


@dataclass(frozen=True)
class ProductionOrder:
    """One user-requested lamp and its persisted production stage."""

    order_id: str
    variant: LampVariant
    status: ProductionOrderStatus
    requested_at: datetime
    updated_at: datetime
    shipping_information: Mapping[str, object]


@dataclass(frozen=True)
class PendingComponentInspection:
    """Completed component batch awaiting an explicit QC decision."""

    order_id: str
    batch_id: str
    component_type: ComponentType
    machine_id: str
    total_elapsed_seconds: float


@dataclass(frozen=True)
class PendingFinalTest:
    """Assembled lamp awaiting explicit M06 operation results and outcome."""

    order_id: str
    lamp_id: str
    variant: LampVariant


@dataclass(frozen=True)
class MachineJobSnapshot:
    """Immutable progress view of a machine job."""

    job_id: str
    order_id: str
    machine_id: str
    kind: JobKind
    subject_id: Optional[str]
    component_type: Optional[ComponentType]
    status: RuntimeJobStatus
    current_operation_index: int
    current_operation_name: Optional[str]
    operation_elapsed_seconds: float
    total_elapsed_seconds: float
    completed_operations: tuple[str, ...]


@dataclass(frozen=True)
class MachineInterruption:
    """Persisted work snapshot created by a force stop or process recovery."""

    interruption_id: str
    job_id: str
    order_id: str
    machine_id: str
    subject_id: Optional[str]
    operation_index: int
    operation_name: str
    operation_elapsed_seconds: float
    total_elapsed_seconds: float
    interrupted_at: datetime
    reason: str
    resolved_at: Optional[datetime]
    disposition: Optional[str]
    inspection_notes: str
    fault_id: Optional[str] = None


@dataclass(frozen=True)
class InterruptionRecoverySnapshot:
    """Operator-facing view of one unresolved non-fault interruption."""

    interruption_id: str
    job_id: str
    order_id: str
    subject_id: Optional[str]
    variant: LampVariant
    job_type: JobKind
    machine_id: str
    machine_name: str
    operation_index: int
    operation_name: str
    operation_elapsed_seconds: float
    total_elapsed_seconds: float
    total_operations: int
    completed_operations: tuple[str, ...]
    progress_percent: float
    interrupted_at: datetime
    reason: str
    material_consumption: tuple[tuple[str, float], ...]
    component_genealogy: tuple[tuple[str, str], ...]


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("engine clock must return a timezone-aware timestamp")
    return value.astimezone(timezone.utc)


class ProductionEngine:
    """Coordinate machine runtimes and existing production services.

    Orders are created only through :meth:`request_production`. Component QC
    and final-test outcomes remain explicit calls from an operator or caller.
    """

    def __init__(
        self,
        database: Database,
        *,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
        machine_capacities: Optional[Mapping[str, int]] = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        inventory: Optional[InventoryManager] = None,
        quality: Optional[QualityControl] = None,
        rework: Optional[ReworkManager] = None,
        assembly: Optional[FinalAssembly] = None,
        final_testing: Optional[FinalTesting] = None,
        packaging: Optional[Packaging] = None,
        fault_authorize: Optional[AuthorizationCheck] = None,
    ) -> None:
        self.database = database
        self.configuration = configuration
        self._clock = clock
        self._manufacturer = ComponentManufacturer(configuration)
        self.inventory = inventory or InventoryManager(
            database, configuration=configuration
        )
        self.quality = quality or QualityControl(database, configuration)
        self.rework = rework or ReworkManager(database)
        self.assembly = assembly or FinalAssembly(
            database, self.inventory, configuration
        )
        self.final_testing = final_testing or FinalTesting(database, configuration)
        self.packaging = packaging or Packaging(
            database, self.inventory, configuration
        )
        self._validate_service_databases()

        stations = {station.machine_id: station for station in configuration.stations}
        capacities = dict(machine_capacities or {})
        unknown = set(capacities) - set(stations)
        if unknown:
            raise ValueError(f"unknown machine capacity configuration: {sorted(unknown)}")
        self._runtimes = {
            machine_id: MachineRuntime(station, capacities.get(machine_id))
            for machine_id, station in stations.items()
        }
        self._engine_authority = object()
        self.state_manager = StateManager(
            database, self._engine_authority, clock=self._clock
        )
        for station in configuration.stations:
            self.state_manager.register_station(station)

        self._machine_pause_requested: set[str] = {
            machine_id
            for machine_id in self._runtimes
            if self.state_manager.state(machine_id) is MachineState.PAUSED
        }
        self._machine_fault_holds: dict[str, dict[str, FaultSeverity]] = {}
        self._block_reasons: dict[str, str] = {}
        self._completed_order_ids: set[str] = set()
        self._initialize_engine_state()
        if self._status is EngineStatus.HELD:
            self._machine_pause_requested.clear()
        self.fault_manager = FaultManager(
            database,
            controller=self,
            authorize=fault_authorize,
        )
        for fault in self.fault_manager.list_faults(active_only=True):
            if (
                fault.machine_id is not None
                and fault.severity
                in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY)
            ):
                self._machine_fault_holds.setdefault(fault.machine_id, {})[
                    fault.fault_id
                ] = fault.severity
        self._recover_unclean_run()
        self._load_runtime_jobs()
        self._record_interrupted_restart_review()

    def _validate_service_databases(self) -> None:
        for name, service in (
            ("inventory", self.inventory),
            ("quality", self.quality),
            ("rework", self.rework),
            ("assembly", self.assembly),
            ("final testing", self.final_testing),
            ("packaging", self.packaging),
        ):
            if service.database is not self.database:
                raise ValueError(f"{name} must use the engine's database")

    def _now(self) -> datetime:
        return _utc_datetime(self._clock())

    def _initialize_engine_state(self) -> None:
        now = self._now().isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO engine_runtime_state
                    (singleton_id, status, simulation_time_seconds, speed,
                     last_assembly_release_seconds, updated_at)
                VALUES (1, ?, 0, ?, NULL, ?)
                """,
                (EngineStatus.STOPPED.value, DEFAULT_SIMULATION_SPEED, now),
            )
            row = connection.execute(
                "SELECT * FROM engine_runtime_state WHERE singleton_id = 1"
            ).fetchone()
        self._status = EngineStatus(row["status"])
        self._pacing = ProductionPacing(
            simulation_speed=row["speed"],
            simulation_time_seconds=row["simulation_time_seconds"],
            last_m05_release_seconds=row["last_assembly_release_seconds"],
        )

    def _recover_unclean_run(self) -> None:
        with self.database.read_connection() as connection:
            active_rows = connection.execute(
                "SELECT * FROM machine_runtime_jobs WHERE status = 'RUNNING' "
                "ORDER BY created_at, job_id"
            ).fetchall()
            unresolved_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM machine_interruption_records
                    WHERE resolved_at IS NULL AND fault_id IS NULL
                    """
                ).fetchone()[0]
            )
        unclean = (
            bool(active_rows)
            or self._status
            in (EngineStatus.RUNNING, EngineStatus.STOPPING)
            or unresolved_count > 0
        )
        if not unclean:
            return

        now = self._now()
        with self.database.transaction() as connection:
            for row in active_rows:
                station = self.configuration.station(row["machine_id"])
                operation_index = row["operation_index"]
                operation_name = (
                    "Cycle complete; handoff recovery required"
                    if station is not None
                    and operation_index >= len(station.operations)
                    else (
                        station.operations[operation_index].name
                        if station is not None
                        else "Unknown operation"
                    )
                )
                interruption_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO machine_interruption_records
                        (interruption_id, job_id, order_id, machine_id, subject_id,
                         operation_index, operation_name, operation_elapsed_seconds,
                         total_elapsed_seconds, interrupted_at, reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        interruption_id,
                        row["job_id"],
                        row["order_id"],
                        row["machine_id"],
                        row["subject_id"],
                        operation_index,
                        operation_name,
                        row["operation_elapsed_seconds"],
                        row["total_elapsed_seconds"],
                        now.isoformat(),
                        "engine restarted while work was active; inspection required",
                    ),
                )
                connection.execute(
                    "UPDATE machine_runtime_jobs SET status = 'INTERRUPTED', updated_at = ? "
                    "WHERE job_id = ?",
                    (now.isoformat(), row["job_id"]),
                )
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="machine.process_restart_interrupted",
                        details={
                            "interruption_id": interruption_id,
                            "job_id": row["job_id"],
                            "order_id": row["order_id"],
                            "machine_id": row["machine_id"],
                            "operation_name": operation_name,
                            "reason": "engine restarted while work was active; inspection required",
                        },
                    ),
                )
            unresolved_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM machine_interruption_records
                    WHERE resolved_at IS NULL AND fault_id IS NULL
                    """
                ).fetchone()[0]
            )
            connection.execute(
                """
                UPDATE engine_runtime_state SET status = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (EngineStatus.STOPPED.value, now.isoformat()),
            )
        self._status = (
            EngineStatus.RECOVERY_REQUIRED
            if unresolved_count
            else EngineStatus.STOPPED
        )
        self._refresh_machine_states()

    def _record_interrupted_restart_review(self) -> None:
        """Audit restart checkpoints without resuming work before operator approval."""

        now = self._now()
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT interruptions.interruption_id, interruptions.job_id,
                    interruptions.order_id AS interruption_order_id,
                    interruptions.machine_id AS interruption_machine_id,
                    interruptions.subject_id AS interruption_subject_id,
                    interruptions.operation_index AS interruption_operation_index,
                    interruptions.operation_elapsed_seconds
                        AS interruption_operation_elapsed_seconds,
                    interruptions.total_elapsed_seconds
                        AS interruption_total_elapsed_seconds,
                    interruptions.operation_name, interruptions.reason,
                    interruptions.fault_id, jobs.*, orders.status AS order_status
                FROM machine_interruption_records AS interruptions
                JOIN machine_runtime_jobs AS jobs
                    ON jobs.job_id = interruptions.job_id
                JOIN production_orders AS orders
                    ON orders.order_id = jobs.order_id
                WHERE interruptions.resolved_at IS NULL
                    AND interruptions.fault_id IS NULL
                    AND lower(interruptions.reason) LIKE
                        'engine restarted while work was active%'
                    AND EXISTS (
                        SELECT 1 FROM factory_events AS restart_events
                        WHERE restart_events.event_type =
                            'machine.process_restart_interrupted'
                            AND json_extract(
                                restart_events.details_json, '$.interruption_id'
                            ) = interruptions.interruption_id
                    )
                ORDER BY interruptions.interrupted_at, interruptions.interruption_id
                """
            ).fetchall()
            for row in rows:
                progress = {}
                for key in (
                    "operation_index",
                    "operation_elapsed_seconds",
                    "total_elapsed_seconds",
                ):
                    value = row[key]
                    progress[key] = (
                        value
                        if isinstance(value, (int, float))
                        and math.isfinite(float(value))
                        else repr(value)
                    )
                block_reason: str | None = None
                if row["status"] != RuntimeJobStatus.INTERRUPTED.value:
                    block_reason = "runtime job is not marked INTERRUPTED"
                elif (
                    row["order_id"] != row["interruption_order_id"]
                    or row["machine_id"] != row["interruption_machine_id"]
                    or row["subject_id"] != row["interruption_subject_id"]
                    or row["operation_index"]
                    != row["interruption_operation_index"]
                    or row["operation_elapsed_seconds"]
                    != row["interruption_operation_elapsed_seconds"]
                    or row["total_elapsed_seconds"]
                    != row["interruption_total_elapsed_seconds"]
                ):
                    block_reason = (
                        "persisted runtime checkpoint conflicts with interruption snapshot"
                    )
                elif row["order_status"] in {"ABORTED", "CANCELLED", "SCRAPPED"}:
                    block_reason = "production order is terminal and cannot be resumed"
                else:
                    unresolved_count = int(
                        connection.execute(
                            """
                            SELECT COUNT(*) FROM machine_interruption_records
                            WHERE job_id = ? AND resolved_at IS NULL
                            """,
                            (row["job_id"],),
                        ).fetchone()[0]
                    )
                    if unresolved_count != 1:
                        block_reason = (
                            "job has multiple unresolved interruption records"
                        )
                    elif self._machine_is_held(row["machine_id"]):
                        block_reason = (
                            "machine is paused or held by an active safety interlock"
                        )
                    elif row["subject_id"] is None:
                        block_reason = "runtime job has no persisted production subject"
                    else:
                        station = self.configuration.station(row["machine_id"])
                        if station is None:
                            block_reason = "persisted job refers to an unknown machine"
                        elif (
                            not isinstance(row["operation_index"], int)
                            or not 0
                            <= row["operation_index"]
                            <= len(station.operations)
                        ):
                            block_reason = (
                                "persisted operation checkpoint is outside configured operations"
                            )
                        else:
                            expected_operation_name = (
                                "Cycle complete; handoff recovery required"
                                if row["operation_index"] == len(station.operations)
                                else station.operations[row["operation_index"]].name
                            )
                            if row["operation_name"] != expected_operation_name:
                                block_reason = (
                                    "interruption operation name conflicts with "
                                    "the configured checkpoint"
                                )
                        expected_machine = {
                            JobKind.ASSEMBLY: self.configuration.assembly_machine_id,
                            JobKind.FINAL_TEST: self.configuration.testing_machine_id,
                            JobKind.PACKAGING: self.configuration.packaging_machine_id,
                        }.get(JobKind(row["job_type"]))
                        if row["job_type"] == JobKind.COMPONENT.value:
                            route = next(
                                (
                                    route
                                    for route in self.configuration.component_routes
                                    if route.component.value == row["component_type"]
                                ),
                                None,
                            )
                            expected_machine = (
                                None if route is None else route.machine_id
                            )
                        if (
                            block_reason is None
                            and expected_machine != row["machine_id"]
                        ):
                            block_reason = (
                                "persisted job type or component route does not match "
                                "its configured machine"
                            )

                if block_reason is None:
                    try:
                        self._runtime_job_from_row(
                            row, status=RuntimeJobStatus.INTERRUPTED
                        )
                    except (TypeError, ValueError, KeyError) as error:
                        block_reason = f"persisted checkpoint is invalid: {error}"

                recovery_result = (
                    "BLOCKED" if block_reason is not None else "REQUIRES_OPERATOR"
                )
                reason = (
                    block_reason
                    if block_reason is not None
                    else "validated restart checkpoint; operator approval is required"
                )
                previous_event = connection.execute(
                    """
                    SELECT 1 FROM factory_events
                    WHERE event_type = 'machine.interruption_startup_review'
                        AND json_extract(details_json, '$.interruption_id') = ?
                        AND json_extract(details_json, '$.recovery_result') = ?
                        AND json_extract(details_json, '$.reason') = ?
                    LIMIT 1
                    """,
                    (row["interruption_id"], recovery_result, reason),
                ).fetchone()
                if previous_event is None:
                    self._insert_event(
                        connection,
                        FactoryEvent(
                            timestamp=now,
                            event_type="machine.interruption_startup_review",
                            details={
                                "interruption_id": row["interruption_id"],
                                "job_id": row["job_id"],
                                "machine_id": row["machine_id"],
                                "previous_progress": progress,
                                "recovery_result": recovery_result,
                                "reason": reason,
                            },
                        ),
                    )

    def _load_runtime_jobs(self) -> None:
        terminal = (
            RuntimeJobStatus.COMPLETED.value,
            RuntimeJobStatus.SCRAPPED.value,
            RuntimeJobStatus.INTERRUPTED.value,
        )
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM machine_runtime_jobs
                WHERE status NOT IN (?, ?, ?)
                ORDER BY created_at, job_id
                """,
                terminal,
            ).fetchall()
        for row in rows:
            job = self._runtime_job_from_row(row)
            self._runtimes[row["machine_id"]].enqueue(job)

    def _runtime_job_from_row(
        self,
        row: sqlite3.Row,
        *,
        status: Optional[RuntimeJobStatus] = None,
    ) -> RuntimeJob:
        station = self.configuration.station(row["machine_id"])
        if station is None:
            raise ValueError(f"runtime job refers to unknown machine {row['machine_id']}")
        kind = JobKind(row["job_type"])
        component_type = (
            None
            if row["component_type"] is None
            else ComponentType(row["component_type"])
        )
        job = RuntimeJob(
            job_id=row["job_id"],
            order_id=row["order_id"],
            machine_id=row["machine_id"],
            kind=kind,
            operations=station.operations,
            component_type=component_type,
            subject_id=row["subject_id"],
            status=RuntimeJobStatus(row["status"]) if status is None else status,
            current_operation_index=row["operation_index"],
            operation_elapsed_seconds=row["operation_elapsed_seconds"],
            total_elapsed_seconds=row["total_elapsed_seconds"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )
        if kind is JobKind.COMPONENT and job.subject_id is not None:
            if component_type is None:
                raise ValueError("persisted component job has no component type")
            batch = ComponentBatch(
                component=component_type,
                machine_id=station.machine_id,
                operations=station.operations,
                batch_id=job.subject_id,
            )
            if job.total_elapsed_seconds:
                self._manufacturer.advance(batch, job.total_elapsed_seconds)
            job.bind_component_batch(batch)
        return job

    @property
    def status(self) -> EngineStatus:
        """Return the production engine lifecycle state."""

        return self._status

    @property
    def pacing(self) -> PacingSnapshot:
        """Return current pacing and simulation clock values."""

        return self._pacing.snapshot()

    @property
    def simulation_time_seconds(self) -> float:
        """Return accumulated simulated seconds."""

        return self._pacing.simulation_time_seconds

    def set_simulation_speed(self, speed: Real) -> float:
        """Set the 1x–20x simulation speed while the engine is stopped."""

        result = self._pacing.set_speed(
            speed, production_stopped=self._status is EngineStatus.STOPPED
        )
        self._persist_engine_state()
        self._record_event(
            "production.simulation_speed_changed",
            {"speed": result},
        )
        return result

    def request_production(
        self,
        variant: LampVariant | str,
        quantity: int = 1,
        *,
        shipping_information: Mapping[str, object],
    ) -> tuple[str, ...]:
        """Create explicit unit orders; no products are generated without demand."""

        if self._status is EngineStatus.RECOVERY_REQUIRED:
            raise RuntimeError(
                "recovery required: inspect and resolve interrupted work before requesting production"
            )
        try:
            lamp_variant = (
                variant if isinstance(variant, LampVariant) else LampVariant(variant)
            )
        except ValueError as error:
            raise ValueError(f"unknown lamp variant: {variant}") from error
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("production quantity must be a positive integer")
        if not isinstance(shipping_information, Mapping) or not shipping_information:
            raise ValueError("shipping information must be a non-empty mapping")
        try:
            shipping_json = json.dumps(
                dict(shipping_information), separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError) as error:
            raise ValueError("shipping information must be JSON serializable") from error

        now = self._now()
        order_ids = tuple(str(uuid4()) for _ in range(quantity))
        queued_jobs: list[RuntimeJob] = []
        with self.database.transaction() as connection:
            for order_id in order_ids:
                connection.execute(
                    """
                    INSERT INTO production_orders
                        (order_id, variant, status, requested_at, updated_at,
                         shipping_information_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        lamp_variant.value,
                        ProductionOrderStatus.QUEUED.value,
                        now.isoformat(),
                        now.isoformat(),
                        shipping_json,
                    ),
                )
                for route in self.configuration.component_routes:
                    station = self.configuration.station(route.machine_id)
                    if station is None:
                        raise ValueError(f"missing configured station {route.machine_id}")
                    job = RuntimeJob(
                        job_id=str(uuid4()),
                        order_id=order_id,
                        machine_id=route.machine_id,
                        kind=JobKind.COMPONENT,
                        operations=station.operations,
                        component_type=route.component,
                        created_at=now,
                    )
                    self._insert_job(connection, job, now)
                    queued_jobs.append(job)
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="production.order_requested",
                        details={
                            "order_id": order_id,
                            "variant": lamp_variant.value,
                        },
                    ),
                )
        for job in queued_jobs:
            self._runtimes[job.machine_id].enqueue(job)
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        return order_ids

    def get_order(self, order_id: str) -> Optional[ProductionOrder]:
        """Retrieve one production order and its current status."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM production_orders WHERE order_id = ?", (order_id,)
            ).fetchone()
        return None if row is None else self._order_from_row(row)

    def list_orders(self) -> tuple[ProductionOrder, ...]:
        """Return production orders in request order."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM production_orders ORDER BY requested_at, order_id"
            ).fetchall()
        return tuple(self._order_from_row(row) for row in rows)

    @staticmethod
    def _order_from_row(row: sqlite3.Row) -> ProductionOrder:
        return ProductionOrder(
            order_id=row["order_id"],
            variant=LampVariant(row["variant"]),
            status=ProductionOrderStatus(row["status"]),
            requested_at=datetime.fromisoformat(row["requested_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            shipping_information=json.loads(row["shipping_information_json"]),
        )

    def start(self, *, completed_order_ids: Iterable[str] = ()) -> None:
        """Start eligible work while keeping completed historical demand inactive."""

        if self._status is EngineStatus.RUNNING:
            return
        if self._status is EngineStatus.RECOVERY_REQUIRED:
            raise RuntimeError(
                "recovery required: inspect and resolve interrupted work before starting production"
            )
        if self._status is not EngineStatus.STOPPED:
            raise RuntimeError(f"cannot start production from {self._status.value}")
        self._completed_order_ids = set(completed_order_ids)
        self._machine_pause_requested.clear()
        for machine_id, runtime in self._runtimes.items():
            if machine_id in self._machine_fault_holds:
                continue
            for job in runtime.jobs:
                if job.status is RuntimeJobStatus.PAUSED:
                    job.status = RuntimeJobStatus.QUEUED
                    self._persist_job(job)
        self._status = EngineStatus.RUNNING
        self._persist_engine_state()
        self._record_event("production.started", {})
        self._schedule_work(set())

    def stop(self) -> None:
        """Request a graceful stop after every active machine's current operation."""

        if self._status is EngineStatus.RECOVERY_REQUIRED:
            raise RuntimeError("resolve interrupted work before stopping production")
        if self._status is EngineStatus.STOPPED:
            return
        if self._status is EngineStatus.HELD:
            self._finish_stop("stopped while held")
            return
        if self._status is EngineStatus.STOPPING:
            return
        self._status = EngineStatus.STOPPING
        for runtime in self._runtimes.values():
            for job in runtime.running_jobs:
                job.stop_after_operation = True
        self._persist_jobs(job for runtime in self._runtimes.values() for job in runtime.jobs)
        self._persist_engine_state()
        self._record_event("production.stop_requested", {"mode": "graceful"})
        if not self._has_running_jobs():
            self._finish_stop("graceful stop completed")
        else:
            self._refresh_machine_states()

    def force_stop(self, reason: str = "operator force stop") -> tuple[MachineInterruption, ...]:
        """Interrupt active operations immediately and persist their work snapshots."""

        if self._status is EngineStatus.RECOVERY_REQUIRED:
            raise RuntimeError("resolve existing interrupted work before force stopping")
        if not reason.strip():
            raise ValueError("force-stop reason must not be empty")
        now = self._now()
        active = [
            job
            for runtime in self._runtimes.values()
            for job in runtime.running_jobs
        ]
        interruptions: list[MachineInterruption] = []
        with self.database.transaction() as connection:
            for job in active:
                current = job.current_operation
                interruption = MachineInterruption(
                    interruption_id=str(uuid4()),
                    job_id=job.job_id,
                    order_id=job.order_id,
                    machine_id=job.machine_id,
                    subject_id=job.subject_id,
                    operation_index=job.current_operation_index,
                    operation_name=(
                        "Cycle complete; handoff interrupted"
                        if current is None
                        else current.name
                    ),
                    operation_elapsed_seconds=job.operation_elapsed_seconds,
                    total_elapsed_seconds=job.total_elapsed_seconds,
                    interrupted_at=now,
                    reason=reason.strip(),
                    resolved_at=None,
                    disposition=None,
                    inspection_notes="",
                )
                self._insert_interruption(connection, interruption)
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="machine.work_interrupted",
                        details={
                            "interruption_id": interruption.interruption_id,
                            "job_id": job.job_id,
                            "machine_id": job.machine_id,
                            "order_id": job.order_id,
                            "operation_name": interruption.operation_name,
                            "operation_elapsed_seconds": job.operation_elapsed_seconds,
                            "reason": reason.strip(),
                        },
                    ),
                )
                interruptions.append(interruption)
                job.status = RuntimeJobStatus.INTERRUPTED
            self._persist_jobs_on(connection, active, now)
            unresolved_count = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM machine_interruption_records
                    WHERE resolved_at IS NULL AND fault_id IS NULL
                    """
                ).fetchone()[0]
            )
            self._status = (
                EngineStatus.RECOVERY_REQUIRED
                if unresolved_count
                else EngineStatus.STOPPED
            )
            self._persist_engine_state_on(connection, now)
        for machine_id in self._runtimes:
            if self._status is EngineStatus.RECOVERY_REQUIRED:
                self._refresh_machine_states()
                break
            target = self._fault_hold_state(machine_id) or MachineState.STOPPED
            self._transition(machine_id, target, "force stop")
        return tuple(interruptions)

    def hold(self) -> None:
        """Pause the whole line immediately and freeze simulated time."""

        if self._status is not EngineStatus.RUNNING:
            raise RuntimeError("production must be running before it can be held")
        self._status = EngineStatus.HELD
        for runtime in self._runtimes.values():
            runtime.pause_running_immediately()
        self._persist_jobs(job for runtime in self._runtimes.values() for job in runtime.jobs)
        self._persist_engine_state()
        self._record_event("production.held", {})
        for machine_id in self._runtimes:
            target = self._fault_hold_state(machine_id) or MachineState.PAUSED
            self._transition(machine_id, target, "production held")

    def pause_machine(self, machine_id: str) -> None:
        """Pause one machine after its running jobs finish their current operation."""

        runtime = self._runtime(machine_id)
        if machine_id in self._machine_fault_holds:
            raise RuntimeError("machine recovery must be completed before pausing it")
        if self._status is not EngineStatus.RUNNING:
            raise RuntimeError("production must be running before a machine can pause")
        self._machine_pause_requested.add(machine_id)
        for job in runtime.running_jobs:
            job.pause_after_operation = True
        if not runtime.running_jobs:
            self._transition(machine_id, MachineState.PAUSED, "individual pause requested")
        self._persist_jobs(runtime.jobs)
        self._record_event(
            "machine.pause_requested",
            {"machine_id": machine_id, "finish_current_operation": True},
        )

    def resume(self, machine_id: Optional[str] = None) -> None:
        """Resume a held line or one individually paused machine."""

        if machine_id is None:
            if self._status is not EngineStatus.HELD:
                raise RuntimeError("the production line is not held")
            self._status = EngineStatus.RUNNING
            for current_machine, runtime in self._runtimes.items():
                if (
                    current_machine not in self._machine_pause_requested
                    and current_machine not in self._machine_fault_holds
                ):
                    runtime.resume_paused()
                self._persist_jobs(runtime.jobs)
            self._persist_engine_state()
            self._record_event("production.resumed", {})
            self._schedule_work(set())
            return

        runtime = self._runtime(machine_id)
        if self._status is not EngineStatus.RUNNING:
            raise RuntimeError("production must be running to resume one machine")
        if machine_id in self._machine_fault_holds:
            raise RuntimeError("fault resolution and operator recovery are required first")
        self._machine_pause_requested.discard(machine_id)
        runtime.resume_paused()
        self._persist_jobs(runtime.jobs)
        self._record_event("machine.resumed", {"machine_id": machine_id})
        self._schedule_work(set())

    def reset(self) -> None:
        """Reset operational state while preserving all production and fault history."""

        if self._status is EngineStatus.RECOVERY_REQUIRED:
            raise RuntimeError("recovery required before operational reset")
        if self._status is not EngineStatus.STOPPED:
            raise RuntimeError("production must be stopped before reset")
        self._machine_pause_requested.clear()
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                job.pause_after_operation = False
                job.stop_after_operation = False
                if job.status is RuntimeJobStatus.PAUSED:
                    job.status = RuntimeJobStatus.QUEUED
            self._persist_jobs(runtime.jobs)
        for machine_id in self._runtimes:
            state = self.state_manager.state(machine_id)
            if (
                state not in (MachineState.FAULT, MachineState.MAINTENANCE)
                and machine_id not in self._machine_fault_holds
            ):
                self._transition(machine_id, MachineState.IDLE, "operational reset")
        self._persist_engine_state()
        self._record_event("production.reset", {"history_preserved": True})

    def advance(self, real_elapsed_seconds: Real) -> float:
        """Advance deterministically; return simulated seconds actually elapsed."""

        if self._status is EngineStatus.RECOVERY_REQUIRED:
            return 0.0
        self._pacing.advance(real_elapsed_seconds, production_running=False)
        if self._status is EngineStatus.STOPPED:
            return 0.0
        if self._status is EngineStatus.HELD:
            self._pacing.advance(
                real_elapsed_seconds, production_running=True, held=True
            )
            return 0.0

        remaining = float(real_elapsed_seconds) * self._pacing.simulation_speed
        requested = remaining
        blocked_orders: set[str] = set()
        self._schedule_work(blocked_orders)
        while remaining > 1e-12:
            if self._status is EngineStatus.STOPPING and not self._has_running_jobs():
                self._finish_stop("graceful stop completed")
                break

            active = [
                job
                for runtime in self._runtimes.values()
                for job in runtime.running_jobs
            ]
            if active:
                to_boundary = min(
                    job.current_operation.duration_seconds
                    - job.operation_elapsed_seconds
                    for job in active
                    if job.current_operation is not None
                )
                step = min(remaining, to_boundary)
                release_distance = self._time_until_m05_release(blocked_orders)
                if release_distance is not None and release_distance > 1e-12:
                    step = min(step, release_distance)
            else:
                release_distance = self._time_until_m05_release(blocked_orders)
                if release_distance is None:
                    self._advance_clock(remaining)
                    remaining = 0.0
                    break
                if release_distance <= 1e-12:
                    before = self._running_job_count()
                    self._schedule_work(blocked_orders)
                    if self._running_job_count() > before:
                        continue
                    release_distance = self._time_until_m05_release(blocked_orders)
                    if release_distance is None or release_distance <= 1e-12:
                        self._advance_clock(remaining)
                        remaining = 0.0
                        break
                step = min(remaining, release_distance)

            if step <= 1e-12:
                self._schedule_work(blocked_orders)
                if not self._has_running_jobs():
                    self._advance_clock(remaining)
                    remaining = 0.0
                    break
                continue

            previous_indices = {
                job.job_id: job.current_operation_index for job in active
            }
            completed: list[RuntimeJob] = []
            for runtime in self._runtimes.values():
                completed.extend(
                    runtime.advance_running(
                        step, component_manufacturer=self._manufacturer
                    )
                )
            self._advance_clock(step)
            remaining -= step

            for job in active:
                old_index = previous_indices[job.job_id]
                for index in range(old_index, job.current_operation_index):
                    operation = job.operations[index]
                    self._record_event(
                        "machine.operation_completed",
                        {
                            "job_id": job.job_id,
                            "order_id": job.order_id,
                            "machine_id": job.machine_id,
                            "operation_index": index,
                            "operation_name": operation.name,
                            "duration_seconds": operation.duration_seconds,
                        },
                    )
            self._persist_runtime_and_clock()
            for job in completed:
                if job.status is RuntimeJobStatus.RUNNING:
                    self._handle_completed_job(job)
            self._schedule_work(blocked_orders)

            if self._status is EngineStatus.STOPPING and not self._has_running_jobs():
                self._finish_stop("graceful stop completed")
                break

        self._refresh_machine_states()
        self._persist_engine_state()
        return requested - remaining

    def actual_output_count(self) -> int:
        """Return the count of genuinely packaged lamps from persistent records."""

        with self.database.read_connection() as connection:
            return int(
                connection.execute("SELECT COUNT(*) FROM packaging_records").fetchone()[0]
            )

    def pending_component_inspections(self) -> tuple[PendingComponentInspection, ...]:
        """List manufactured component batches waiting for explicit QC decisions."""

        pending: list[PendingComponentInspection] = []
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if (
                    job.kind is JobKind.COMPONENT
                    and job.status is RuntimeJobStatus.WAITING_QC
                    and job.subject_id is not None
                    and job.component_type is not None
                ):
                    pending.append(
                        PendingComponentInspection(
                            job.order_id,
                            job.subject_id,
                            job.component_type,
                            job.machine_id,
                            job.total_elapsed_seconds,
                        )
                    )
        return tuple(pending)

    def submit_component_inspection(
        self,
        batch_id: str,
        outcome: InspectionOutcome | str,
        *,
        defect_description: str = "",
        defect_reason: str = "",
        repairable: Optional[bool] = None,
        inspected_at: Optional[datetime] = None,
    ) -> QualityInspection:
        """Persist an explicit QC decision and route approved/failed batches."""

        job = self._component_job(batch_id)
        if job.status is not RuntimeJobStatus.WAITING_QC:
            raise ValueError("component batch is not awaiting a QC decision")
        if job.component_batch is None:
            raise ValueError("component runtime batch is unavailable")
        history = self.quality.inspection_history(batch_id)
        awaiting_reinspection = any(
            record.status.value == "AWAITING_REINSPECTION"
            for record in self.rework.rework_history(batch_id)
        )
        inspection: QualityInspection
        if history and not awaiting_reinspection:
            previous = history[-1]
            normalized = (
                outcome
                if isinstance(outcome, InspectionOutcome)
                else InspectionOutcome(outcome)
            )
            if previous.outcome is not normalized:
                raise ValueError("component batch already has a different QC decision")
            inspection = previous
        else:
            inspection = self.quality.inspect(
                job.component_batch,
                outcome,
                defect_description=defect_description,
                defect_reason=defect_reason,
                repairable=repairable,
                inspected_at=inspected_at,
            )

        disposition = self.rework.process_inspection(inspection)
        if inspection.outcome is InspectionOutcome.PASS:
            try:
                self.inventory.deposit(batch_id, job.component_type)
            except BinFullError:
                job.status = RuntimeJobStatus.WAITING_BIN
                self._block_reasons[job.machine_id] = "approved component BIN is full"
            except DuplicateComponentError:
                if not self._component_was_deposited(batch_id):
                    raise
                job.status = RuntimeJobStatus.COMPLETED
            else:
                job.status = RuntimeJobStatus.COMPLETED
        elif inspection.outcome is InspectionOutcome.REWORK_REQUIRED:
            job.status = RuntimeJobStatus.WAITING_REWORK
        else:
            job.status = RuntimeJobStatus.SCRAPPED
            self._queue_replacement_component(job)

        self._persist_job(job)
        self._set_order_status(
            job.order_id,
            ProductionOrderStatus.COMPONENTS_IN_PROGRESS
            if inspection.outcome is InspectionOutcome.SCRAP_REQUIRED
            else (
                ProductionOrderStatus.WAITING_REWORK
                if inspection.outcome is InspectionOutcome.REWORK_REQUIRED
                else ProductionOrderStatus.WAITING_QC
            ),
        )
        self._record_event(
            "quality.component_inspected",
            {
                "order_id": job.order_id,
                "batch_id": batch_id,
                "component_type": job.component_type.value,
                "inspection_id": inspection.inspection_id,
                "outcome": inspection.outcome.value,
                "disposition_id": (
                    disposition.rework_id
                    if isinstance(disposition, ReworkRecord)
                    else getattr(disposition, "scrap_id", None)
                ),
            },
        )
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        return inspection

    def complete_component_rework(
        self,
        batch_id: str,
        repair_actions: str,
        *,
        repaired_at: Optional[datetime] = None,
    ) -> ReworkRecord:
        """Record external repair actions and return the batch for QC reinspection."""

        job = self._component_job(batch_id)
        if job.status is not RuntimeJobStatus.WAITING_REWORK:
            raise ValueError("component batch is not waiting for rework")
        records = self.rework.rework_history(batch_id)
        if not records:
            raise ValueError("component batch has no rework record")
        record = self.rework.complete_repair(records[-1].rework_id, repair_actions, repaired_at=repaired_at)
        job.status = RuntimeJobStatus.WAITING_QC
        self._persist_job(job)
        self._record_event(
            "quality.component_repair_completed",
            {
                "order_id": job.order_id,
                "batch_id": batch_id,
                "rework_id": record.rework_id,
                "repair_actions": record.repair_actions,
            },
        )
        return record

    def pending_final_tests(self) -> tuple[PendingFinalTest, ...]:
        """List assembled lamps awaiting explicit final-test data."""

        pending: list[PendingFinalTest] = []
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if (
                    job.kind is JobKind.FINAL_TEST
                    and job.status is RuntimeJobStatus.WAITING_FINAL_TEST
                    and job.subject_id is not None
                ):
                    order = self.get_order(job.order_id)
                    if order is not None:
                        pending.append(
                            PendingFinalTest(job.order_id, job.subject_id, order.variant)
                        )
        return tuple(pending)

    def submit_final_test_results(
        self,
        order_id: str,
        operation_results: Mapping[str, OperationTestResult],
        outcome: FinalTestOutcome | str,
        *,
        defect_reason: str = "",
        tested_at: Optional[datetime] = None,
    ) -> FinalTestRecord:
        """Persist explicit M06 results; only PASS queues packaging."""

        job = next(
            (
                candidate
                for runtime in self._runtimes.values()
                for candidate in runtime.jobs
                if candidate.order_id == order_id
                and candidate.kind is JobKind.FINAL_TEST
                and candidate.status is RuntimeJobStatus.WAITING_FINAL_TEST
            ),
            None,
        )
        if job is None or job.subject_id is None:
            raise ValueError(f"order {order_id} is not awaiting final testing")
        record = self.final_testing.run_tests(
            job.subject_id,
            operation_results,
            outcome,
            defect_reason=defect_reason,
            tested_at=tested_at,
        )
        job.status = RuntimeJobStatus.COMPLETED
        self._persist_job(job)
        if record.outcome is FinalTestOutcome.PASS:
            self._set_order_status(order_id, ProductionOrderStatus.TESTED_PASS)
            self._create_downstream_job(
                order_id,
                JobKind.PACKAGING,
                self.configuration.packaging_machine_id,
                record.lamp_id,
            )
        elif record.outcome is FinalTestOutcome.REWORK_REQUIRED:
            self._set_order_status(order_id, ProductionOrderStatus.WAITING_FINAL_REWORK)
        else:
            self._set_order_status(order_id, ProductionOrderStatus.SCRAPPED)
        self._record_event(
            "quality.final_test_recorded",
            {
                "order_id": order_id,
                "lamp_id": record.lamp_id,
                "test_id": record.test_id,
                "outcome": record.outcome.value,
                "defect_reason": record.defect_reason,
            },
        )
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        return record

    def resubmit_after_final_rework(self, order_id: str) -> str:
        """Queue a full M06 re-test after externally completed product rework."""

        order = self.get_order(order_id)
        if order is None or order.status is not ProductionOrderStatus.WAITING_FINAL_REWORK:
            raise ValueError("order is not awaiting final product rework")
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT subject_id AS lamp_id FROM machine_runtime_jobs
                WHERE order_id = ? AND job_type = 'ASSEMBLY'
                    AND subject_id IS NOT NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                (order_id,),
            ).fetchone()
        if row is None:
            raise ValueError("order has no persisted finished lamp to retest")
        job_id = self._create_downstream_job(
            order_id,
            JobKind.FINAL_TEST,
            self.configuration.testing_machine_id,
            row["lamp_id"],
        )
        self._set_order_status(order_id, ProductionOrderStatus.TESTING)
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        return job_id

    def machine_jobs(self, machine_id: str) -> tuple[MachineJobSnapshot, ...]:
        """Return immutable job progress snapshots for one machine."""

        runtime = self._runtime(machine_id)
        return tuple(
            MachineJobSnapshot(
                job_id=job.job_id,
                order_id=job.order_id,
                machine_id=job.machine_id,
                kind=job.kind,
                subject_id=job.subject_id,
                component_type=job.component_type,
                status=job.status,
                current_operation_index=job.current_operation_index,
                current_operation_name=(
                    None if job.current_operation is None else job.current_operation.name
                ),
                operation_elapsed_seconds=job.operation_elapsed_seconds,
                total_elapsed_seconds=job.total_elapsed_seconds,
                completed_operations=tuple(
                    operation.name for operation in job.completed_operations
                ),
            )
            for job in runtime.jobs
        )

    def machine_state(self, machine_id: str) -> MachineState:
        """Return a machine state controlled and persisted by this engine."""

        self._runtime(machine_id)
        return self.state_manager.state(machine_id)

    def machine_capacity(self, machine_id: str) -> int:
        """Return the configured number of concurrent jobs for a machine."""

        return self._runtime(machine_id).capacity

    def machine_available_capacity(self, machine_id: str) -> int:
        """Return currently unoccupied runtime slots for a machine."""

        return self._runtime(machine_id).available_capacity

    def machine_cycle_time(self, machine_id: str) -> int:
        """Return the configured nominal cycle duration in seconds."""

        return self._runtime(machine_id).station.cycle_time_seconds

    def fault_affected_work(
        self, machine_id: str
    ) -> tuple[Mapping[str, object], ...]:
        """Snapshot nonterminal machine work for fault records and inspection."""

        runtime = self._runtime(machine_id)
        terminal = {
            RuntimeJobStatus.COMPLETED,
            RuntimeJobStatus.SCRAPPED,
            RuntimeJobStatus.INTERRUPTED,
        }
        affected_work: list[Mapping[str, object]] = []
        for job in runtime.jobs:
            if job.status in terminal:
                continue
            item: dict[str, object] = {
                "job_id": job.job_id,
                "order_id": job.order_id,
                "job_type": job.kind.value,
                "subject_id": job.subject_id,
                "component_type": (
                    None if job.component_type is None else job.component_type.value
                ),
                "status": job.status.value,
                "operation_name": (
                    None if job.current_operation is None else job.current_operation.name
                ),
                "operation_elapsed_seconds": job.operation_elapsed_seconds,
                "total_elapsed_seconds": job.total_elapsed_seconds,
            }
            if job.kind in (
                JobKind.ASSEMBLY,
                JobKind.FINAL_TEST,
                JobKind.PACKAGING,
            ) and job.subject_id is not None:
                assembly = self.assembly.get_assembly(job.subject_id)
                if assembly is not None:
                    item["component_batch_ids"] = {
                        component.value: batch_id
                        for component, batch_id in assembly.component_batch_ids.items()
                    }
            affected_work.append(item)
        return tuple(affected_work)

    def apply_critical_fault(
        self, machine_id: str, fault_id: str, reason: str
    ) -> None:
        """Finish current operations, then hold only the affected machine."""

        runtime = self._runtime(machine_id)
        if not fault_id.strip() or not reason.strip():
            raise ValueError("critical fault ID and reason must not be empty")
        existing = self._machine_fault_holds.setdefault(machine_id, {})
        current_severity = existing.get(fault_id)
        if current_severity in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY):
            return
        existing[fault_id] = FaultSeverity.CRITICAL
        for job in runtime.running_jobs:
            job.pause_after_operation = True
        self._persist_jobs(runtime.jobs)
        self._record_event(
            "machine.critical_fault_pause_requested",
            {"fault_id": fault_id, "machine_id": machine_id, "reason": reason},
        )
        self._refresh_machine_states()

    def apply_emergency_fault(
        self,
        machine_id: str,
        fault_id: str,
        reason: str,
        affected_work: tuple[Mapping[str, object], ...],
    ) -> None:
        """Interrupt jobs on one machine and persist their work for inspection."""

        runtime = self._runtime(machine_id)
        if not fault_id.strip() or not reason.strip():
            raise ValueError("emergency fault ID and reason must not be empty")
        existing = self._machine_fault_holds.setdefault(machine_id, {})
        if existing.get(fault_id) is FaultSeverity.EMERGENCY:
            return
        active = runtime.running_jobs
        now = self._now()
        interruptions: list[MachineInterruption] = []
        with self.database.transaction() as connection:
            for job in active:
                operation = job.current_operation
                interruption = MachineInterruption(
                    interruption_id=str(uuid4()),
                    job_id=job.job_id,
                    order_id=job.order_id,
                    machine_id=machine_id,
                    subject_id=job.subject_id,
                    operation_index=job.current_operation_index,
                    operation_name=(
                        "Cycle complete; handoff interrupted"
                        if operation is None
                        else operation.name
                    ),
                    operation_elapsed_seconds=job.operation_elapsed_seconds,
                    total_elapsed_seconds=job.total_elapsed_seconds,
                    interrupted_at=now,
                    reason=reason.strip(),
                    resolved_at=None,
                    disposition=None,
                    inspection_notes="",
                    fault_id=fault_id,
                )
                self._insert_interruption(connection, interruption)
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="machine.work_interrupted",
                        details={
                            "fault_id": fault_id,
                            "interruption_id": interruption.interruption_id,
                            "job_id": job.job_id,
                            "machine_id": machine_id,
                            "order_id": job.order_id,
                            "subject_id": job.subject_id,
                            "component_type": (
                                None
                                if job.component_type is None
                                else job.component_type.value
                            ),
                            "operation_name": interruption.operation_name,
                            "operation_elapsed_seconds": job.operation_elapsed_seconds,
                            "reason": reason.strip(),
                        },
                    ),
                )
                interruptions.append(interruption)
                job.status = RuntimeJobStatus.INTERRUPTED
            self._persist_jobs_on(connection, active, now)
            self._insert_event(
                connection,
                FactoryEvent(
                    timestamp=now,
                    event_type="machine.emergency_fault_applied",
                    details={
                        "fault_id": fault_id,
                        "machine_id": machine_id,
                        "reason": reason.strip(),
                        "affected_work": [dict(item) for item in affected_work],
                        "interruption_ids": [
                            item.interruption_id for item in interruptions
                        ],
                    },
                ),
            )
        existing[fault_id] = FaultSeverity.EMERGENCY
        self._refresh_machine_states()

    def resume_after_fault(
        self,
        machine_id: str,
        fault_id: str,
        severity: FaultSeverity,
        disposition: str,
    ) -> None:
        """Release one resolved machine hold after an explicit operator action."""

        runtime = self._runtime(machine_id)
        holds = self._machine_fault_holds.get(machine_id)
        if holds is None or holds.get(fault_id) is not severity:
            raise ValueError("machine has no matching resolved fault hold")
        if len(holds) > 1:
            raise RuntimeError("resolve all other active machine faults before recovery")
        if self._status in (EngineStatus.HELD, EngineStatus.STOPPING):
            raise RuntimeError("resume the line or finish stopping before machine recovery")
        if self._status is EngineStatus.STOPPED:
            self.start()

        del holds[fault_id]
        if not holds:
            self._machine_fault_holds.pop(machine_id, None)
            self._machine_pause_requested.discard(machine_id)
            if severity is FaultSeverity.EMERGENCY and disposition == "resume":
                with self.database.read_connection() as connection:
                    rows = connection.execute(
                        """
                        SELECT job_id FROM machine_interruption_records
                        WHERE fault_id = ? AND machine_id = ?
                        """,
                        (fault_id, machine_id),
                    ).fetchall()
                affected_job_ids = {row["job_id"] for row in rows}
                for job in runtime.jobs:
                    if (
                        job.job_id in affected_job_ids
                        and job.status is RuntimeJobStatus.INTERRUPTED
                    ):
                        job.status = RuntimeJobStatus.QUEUED
            runtime.resume_paused()
        self._persist_jobs(runtime.jobs)
        self._record_event(
            "machine.fault_recovery_completed",
            {
                "fault_id": fault_id,
                "machine_id": machine_id,
                "severity": severity.value,
            },
        )
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        else:
            self._refresh_machine_states()

    def state_transitions(
        self, machine_id: Optional[str] = None
    ) -> tuple[MachineStateTransition, ...]:
        """Return persisted machine state history."""

        return self.state_manager.transitions(machine_id)

    def interruptions(
        self, *, unresolved_only: bool = False
    ) -> tuple[MachineInterruption, ...]:
        """Return interruption snapshots for inspection."""

        query = "SELECT * FROM machine_interruption_records"
        if unresolved_only:
            query += " WHERE resolved_at IS NULL"
        query += " ORDER BY interrupted_at, interruption_id"
        with self.database.read_connection() as connection:
            rows = connection.execute(query).fetchall()
        return tuple(
            MachineInterruption(
                interruption_id=row["interruption_id"],
                job_id=row["job_id"],
                order_id=row["order_id"],
                machine_id=row["machine_id"],
                subject_id=row["subject_id"],
                operation_index=row["operation_index"],
                operation_name=row["operation_name"],
                operation_elapsed_seconds=row["operation_elapsed_seconds"],
                total_elapsed_seconds=row["total_elapsed_seconds"],
                interrupted_at=datetime.fromisoformat(row["interrupted_at"]),
                reason=row["reason"],
                resolved_at=(
                    None
                    if row["resolved_at"] is None
                    else datetime.fromisoformat(row["resolved_at"])
                ),
                disposition=row["disposition"],
                inspection_notes=row["inspection_notes"],
                fault_id=row["fault_id"],
            )
            for row in rows
        )

    def interruption_recovery_items(
        self,
    ) -> tuple[InterruptionRecoverySnapshot, ...]:
        """Return unresolved process-restart work with its recorded traceability."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT interruptions.interruption_id, interruptions.job_id,
                       interruptions.order_id, interruptions.machine_id,
                       interruptions.subject_id, interruptions.operation_index,
                       interruptions.operation_name,
                       interruptions.operation_elapsed_seconds,
                       interruptions.total_elapsed_seconds,
                       interruptions.interrupted_at, interruptions.reason,
                       jobs.job_type, jobs.status AS job_status,
                       jobs.subject_id AS job_subject_id, orders.variant
                FROM machine_interruption_records AS interruptions
                JOIN machine_runtime_jobs AS jobs
                    ON jobs.job_id = interruptions.job_id
                JOIN production_orders AS orders
                    ON orders.order_id = interruptions.order_id
                WHERE interruptions.resolved_at IS NULL
                  AND interruptions.fault_id IS NULL
                ORDER BY interruptions.interrupted_at, interruptions.interruption_id
                """
            ).fetchall()
            snapshots: list[InterruptionRecoverySnapshot] = []
            for row in rows:
                if row["job_status"] != RuntimeJobStatus.INTERRUPTED.value:
                    raise RuntimeError(
                        "unresolved interruption does not reference an interrupted job: "
                        + row["job_id"]
                    )
                station = self.configuration.station(row["machine_id"])
                if station is None:
                    raise ValueError(
                        f"interruption refers to unknown machine {row['machine_id']}"
                    )
                kind = JobKind(row["job_type"])
                subject_id = row["job_subject_id"]
                materials: tuple[tuple[str, float], ...] = ()
                genealogy: tuple[tuple[str, str], ...] = ()
                if subject_id is not None and kind is JobKind.ASSEMBLY:
                    materials = tuple(
                        (item["material_name"], item["quantity"])
                        for item in connection.execute(
                            """
                            SELECT usage.material_name, usage.quantity
                            FROM assembly_material_usage AS usage
                            JOIN assembly_records AS assemblies
                                ON assemblies.assembly_id = usage.assembly_id
                            WHERE assemblies.lamp_id = ?
                            ORDER BY usage.material_name
                            """,
                            (subject_id,),
                        ).fetchall()
                    )
                    genealogy = tuple(
                        (item["component_type"], item["component_batch_id"])
                        for item in connection.execute(
                            """
                            SELECT component_type, component_batch_id
                            FROM assembly_component_genealogy
                            WHERE lamp_id = ?
                            ORDER BY component_type
                            """,
                            (subject_id,),
                        ).fetchall()
                    )
                elif subject_id is not None and kind is JobKind.PACKAGING:
                    materials = tuple(
                        (item["material_name"], item["quantity"])
                        for item in connection.execute(
                            """
                            SELECT usage.material_name, usage.quantity
                            FROM packaging_material_usage AS usage
                            JOIN packaging_records AS packages
                                ON packages.package_id = usage.package_id
                            WHERE packages.lamp_id = ?
                            ORDER BY usage.material_name
                            """,
                            (subject_id,),
                        ).fetchall()
                    )
                total_operations = len(station.operations)
                operation_index = row["operation_index"]
                progress = min(
                    100.0,
                    row["total_elapsed_seconds"] / station.cycle_time_seconds * 100,
                )
                snapshots.append(
                    InterruptionRecoverySnapshot(
                        interruption_id=row["interruption_id"],
                        job_id=row["job_id"],
                        order_id=row["order_id"],
                        subject_id=subject_id,
                        variant=LampVariant(row["variant"]),
                        job_type=kind,
                        machine_id=row["machine_id"],
                        machine_name=station.name,
                        operation_index=operation_index,
                        operation_name=row["operation_name"],
                        operation_elapsed_seconds=row["operation_elapsed_seconds"],
                        total_elapsed_seconds=row["total_elapsed_seconds"],
                        total_operations=total_operations,
                        completed_operations=tuple(
                            operation.name
                            for operation in station.operations[:operation_index]
                        ),
                        progress_percent=progress,
                        interrupted_at=datetime.fromisoformat(
                            row["interrupted_at"]
                        ),
                        reason=row["reason"],
                        material_consumption=materials,
                        component_genealogy=genealogy,
                    )
                )
        return tuple(snapshots)

    def resolve_interruption(
        self,
        interruption_id: str,
        *,
        approved: bool,
        operator_id: str,
        inspection_notes: str,
        disposition: str = "resume",
    ) -> bool:
        """Record operator approval and requeue the same interrupted job once."""

        if approved is not True:
            raise ValueError("explicit operator approval is required")
        if not isinstance(operator_id, str) or not operator_id.strip():
            raise ValueError("operator ID must not be empty")
        if not isinstance(inspection_notes, str) or not inspection_notes.strip():
            raise ValueError("inspection notes must not be empty")
        if disposition != "resume":
            raise ValueError(
                "scrap disposition is unsupported for interrupted machine work"
            )
        now = self._now()
        with self.database.transaction() as connection:
            interruption = connection.execute(
                """
                SELECT * FROM machine_interruption_records
                WHERE interruption_id = ?
                """,
                (interruption_id,),
            ).fetchone()
            if interruption is None:
                raise ValueError(f"unknown interruption: {interruption_id}")
            if interruption["resolved_at"] is not None:
                return False
            if interruption["fault_id"] is not None:
                raise ValueError(
                    "fault-linked interruptions must use the fault recovery workflow"
                )
            job_row = connection.execute(
                "SELECT * FROM machine_runtime_jobs WHERE job_id = ?",
                (interruption["job_id"],),
            ).fetchone()
            if job_row is None:
                raise RuntimeError("interrupted job no longer exists")
            if job_row["status"] != RuntimeJobStatus.INTERRUPTED.value:
                raise RuntimeError("interrupted job is no longer available to resume")
            if (
                job_row["order_id"] != interruption["order_id"]
                or job_row["machine_id"] != interruption["machine_id"]
                or job_row["subject_id"] != interruption["subject_id"]
                or job_row["operation_index"] != interruption["operation_index"]
                or job_row["operation_elapsed_seconds"]
                != interruption["operation_elapsed_seconds"]
                or job_row["total_elapsed_seconds"]
                != interruption["total_elapsed_seconds"]
            ):
                raise RuntimeError("interrupted job progress conflicts with its snapshot")
            other_interruption = connection.execute(
                """
                SELECT 1 FROM machine_interruption_records
                WHERE job_id = ? AND resolved_at IS NULL AND fault_id IS NULL
                  AND interruption_id != ?
                LIMIT 1
                """,
                (job_row["job_id"], interruption_id),
            ).fetchone()
            if other_interruption is not None:
                raise RuntimeError(
                    "another unresolved interruption exists for this job"
                )
            existing_job = next(
                (
                    job
                    for runtime in self._runtimes.values()
                    for job in runtime.jobs
                    if job.job_id == job_row["job_id"]
                ),
                None,
            )
            if existing_job is not None:
                if (
                    existing_job.status is not RuntimeJobStatus.INTERRUPTED
                    or existing_job.current_operation_index
                    != job_row["operation_index"]
                    or existing_job.operation_elapsed_seconds
                    != job_row["operation_elapsed_seconds"]
                    or existing_job.total_elapsed_seconds
                    != job_row["total_elapsed_seconds"]
                ):
                    raise RuntimeError("in-memory job progress conflicts with its record")
                recovered_job = existing_job
            else:
                recovered_job = self._runtime_job_from_row(
                    job_row, status=RuntimeJobStatus.QUEUED
                )

            connection.execute(
                """
                UPDATE machine_interruption_records
                SET resolved_at = ?, disposition = ?, inspection_notes = ?
                WHERE interruption_id = ? AND resolved_at IS NULL
                """,
                (
                    now.isoformat(),
                    disposition,
                    inspection_notes.strip(),
                    interruption_id,
                ),
            )
            cursor = connection.execute(
                """
                UPDATE machine_runtime_jobs
                SET status = ?, updated_at = ?
                WHERE job_id = ? AND status = ?
                """,
                (
                    RuntimeJobStatus.QUEUED.value,
                    now.isoformat(),
                    job_row["job_id"],
                    RuntimeJobStatus.INTERRUPTED.value,
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("interrupted job changed while recovery was approved")
            remaining = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM machine_interruption_records
                    WHERE resolved_at IS NULL AND fault_id IS NULL
                    """
                ).fetchone()[0]
            )
            next_status = (
                EngineStatus.RECOVERY_REQUIRED if remaining else EngineStatus.RUNNING
            )
            self._persist_engine_state_on(connection, now, status=next_status)
            self._insert_event(
                connection,
                FactoryEvent(
                    timestamp=now,
                    event_type="machine.interruption_recovery_approved",
                    details={
                        "interruption_id": interruption_id,
                        "job_id": job_row["job_id"],
                        "order_id": job_row["order_id"],
                        "machine_id": job_row["machine_id"],
                        "disposition": disposition,
                        "operator_id": operator_id.strip(),
                        "inspection_notes": inspection_notes.strip(),
                        "fault_id": None,
                        "recovery_required": bool(remaining),
                    },
                ),
            )

        recovered_job.status = RuntimeJobStatus.QUEUED
        recovered_job.pause_after_operation = False
        recovered_job.stop_after_operation = False
        if existing_job is None:
            self._runtimes[recovered_job.machine_id].enqueue(recovered_job)
        self._status = next_status
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        else:
            self._refresh_machine_states()
        return True

    def _schedule_work(self, blocked_orders: set[str]) -> None:
        if self._status is not EngineStatus.RUNNING:
            return
        self._block_reasons = {}
        self._retry_waiting_bin()
        self._mark_component_orders_ready()
        self._schedule_component_jobs()

        assembly_runtime = self._runtimes[self.configuration.assembly_machine_id]
        if not self._machine_is_held(self.configuration.assembly_machine_id):
            for job in assembly_runtime.activate_available():
                self._persist_job(job)

        if not self._machine_is_held(self.configuration.assembly_machine_id):
            self._schedule_assembly_jobs(blocked_orders)
        self._retry_waiting_packages(blocked_orders)

        for machine_id in (
            self.configuration.testing_machine_id,
            self.configuration.packaging_machine_id,
        ):
            if self._machine_is_held(machine_id):
                continue
            runtime = self._runtimes[machine_id]
            for job in runtime.activate_available():
                self._persist_job(job)
                self._record_event(
                    "machine.job_started",
                    {
                        "job_id": job.job_id,
                        "order_id": job.order_id,
                        "machine_id": job.machine_id,
                        "job_type": job.kind.value,
                        "subject_id": job.subject_id,
                    },
                )
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if (
                    job.status is RuntimeJobStatus.RUNNING
                    and job.is_complete
                ):
                    self._handle_completed_job(job)
        self._refresh_machine_states()

    def _schedule_component_jobs(self) -> None:
        for route in self.configuration.component_routes:
            runtime = self._runtimes[route.machine_id]
            if self._machine_is_held(route.machine_id):
                continue
            for job in runtime.jobs:
                if job.status is not RuntimeJobStatus.QUEUED:
                    continue
                if runtime.available_capacity == 0:
                    break
                if job.subject_id is None:
                    try:
                        if self.inventory.is_station_blocked(route.machine_id):
                            self._block_reasons[route.machine_id] = (
                                f"approved BIN for {route.component.value} is full"
                            )
                            self._set_order_status(
                                job.order_id, ProductionOrderStatus.WAITING_COMPONENTS
                            )
                            continue
                    except ValueError:
                        raise
                    batch = self._manufacturer.create_batch(route.component)
                    job.bind_component_batch(batch)
                job.status = RuntimeJobStatus.RUNNING
                self._persist_job(job)
                self._set_order_status(
                    job.order_id, ProductionOrderStatus.COMPONENTS_IN_PROGRESS
                )
                self._record_event(
                    "machine.job_started",
                    {
                        "job_id": job.job_id,
                        "order_id": job.order_id,
                        "machine_id": job.machine_id,
                        "job_type": job.kind.value,
                        "component_type": route.component.value,
                        "batch_id": job.subject_id,
                    },
                )

    def _schedule_assembly_jobs(self, blocked_orders: set[str]) -> None:
        if self._machine_is_held(self.configuration.assembly_machine_id):
            return
        runtime = self._runtimes[self.configuration.assembly_machine_id]
        if runtime.available_capacity == 0:
            return
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM production_orders
                WHERE status IN (?, ?, ?)
                ORDER BY requested_at, order_id
                """,
                (
                    ProductionOrderStatus.COMPONENTS_READY.value,
                    ProductionOrderStatus.WAITING_ASSEMBLY_MATERIAL.value,
                    ProductionOrderStatus.WAITING_COMPONENTS.value,
                ),
            ).fetchall()
        for row in rows:
            if runtime.available_capacity == 0:
                break
            order_id = row["order_id"]
            if (
                order_id in blocked_orders
                or order_id in self._completed_order_ids
            ):
                continue
            if not self._pacing.may_release_m05():
                self._block_reasons[self.configuration.assembly_machine_id] = (
                    "M05 pacing release interval has not elapsed"
                )
                break
            try:
                record = self.assembly.assemble(LampVariant(row["variant"]))
            except InsufficientComponentsError:
                self._set_order_status(
                    order_id, ProductionOrderStatus.WAITING_COMPONENTS
                )
                blocked_orders.add(order_id)
                self._block_reasons[self.configuration.assembly_machine_id] = (
                    "one or more approved component BINs are empty"
                )
                continue
            except (BOMNotConfiguredError, InsufficientMaterialError):
                self._set_order_status(
                    order_id, ProductionOrderStatus.WAITING_ASSEMBLY_MATERIAL
                )
                blocked_orders.add(order_id)
                self._block_reasons[self.configuration.assembly_machine_id] = (
                    "assembly BOM or required material stock is unavailable"
                )
                continue

            self._create_runtime_job(
                order_id,
                JobKind.ASSEMBLY,
                self.configuration.assembly_machine_id,
                record.lamp_id,
                status=RuntimeJobStatus.RUNNING,
            )
            self._pacing.record_m05_release()
            self._set_order_status(
                order_id, ProductionOrderStatus.ASSEMBLY_IN_PROGRESS
            )
            self._persist_engine_state()
            self._record_event(
                "production.assembly_started",
                {
                    "order_id": order_id,
                    "assembly_id": record.assembly_id,
                    "lamp_id": record.lamp_id,
                    "variant": record.variant.value,
                    "component_batch_ids": {
                        component.value: batch_id
                        for component, batch_id in record.component_batch_ids.items()
                    },
                },
            )

    def _retry_waiting_bin(self) -> None:
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if (
                    job.kind is not JobKind.COMPONENT
                    or job.status is not RuntimeJobStatus.WAITING_BIN
                    or job.subject_id is None
                    or job.component_type is None
                ):
                    continue
                if self._machine_is_held(job.machine_id):
                    continue
                if self.inventory.is_station_blocked(job.machine_id):
                    self._block_reasons[job.machine_id] = "approved component BIN is full"
                    continue
                self._deposit_approved_component(job)

    def _deposit_approved_component(self, job: RuntimeJob) -> None:
        if job.subject_id is None or job.component_type is None:
            raise ValueError("approved component job is missing its batch identity")
        if self._component_was_deposited(job.subject_id):
            job.status = RuntimeJobStatus.COMPLETED
            self._persist_job(job)
            return
        try:
            self.inventory.deposit(job.subject_id, job.component_type)
        except BinFullError:
            job.status = RuntimeJobStatus.WAITING_BIN
            self._block_reasons[job.machine_id] = "approved component BIN is full"
        except DuplicateComponentError:
            if not self._component_was_deposited(job.subject_id):
                raise
            job.status = RuntimeJobStatus.COMPLETED
        else:
            job.status = RuntimeJobStatus.COMPLETED
        self._persist_job(job)

    def _component_was_deposited(self, batch_id: str) -> bool:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM component_bin_items WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        return row is not None

    def _mark_component_orders_ready(self) -> None:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT order_id FROM production_orders
                WHERE status IN (?, ?, ?, ?, ?)
                """,
                (
                    ProductionOrderStatus.QUEUED.value,
                    ProductionOrderStatus.COMPONENTS_IN_PROGRESS.value,
                    ProductionOrderStatus.WAITING_COMPONENTS.value,
                    ProductionOrderStatus.WAITING_QC.value,
                    ProductionOrderStatus.WAITING_REWORK.value,
                ),
            ).fetchall()
        for row in rows:
            order_id = row["order_id"]
            if order_id in self._completed_order_ids:
                continue
            with self.database.read_connection() as connection:
                completed = {
                    item["component_type"]
                    for item in connection.execute(
                        """
                        SELECT component_type FROM machine_runtime_jobs
                        WHERE order_id = ? AND job_type = 'COMPONENT'
                            AND status = 'COMPLETED'
                        """,
                        (order_id,),
                    ).fetchall()
                }
            if completed == {component.value for component in ComponentType}:
                self._set_order_status(
                    order_id, ProductionOrderStatus.COMPONENTS_READY
                )

    def _queue_replacement_component(self, failed_job: RuntimeJob) -> None:
        if failed_job.component_type is None:
            raise ValueError("scrapped runtime job has no component type")
        now = self._now()
        route = next(
            route
            for route in self.configuration.component_routes
            if route.component is failed_job.component_type
        )
        station = self.configuration.station(route.machine_id)
        if station is None:
            raise ValueError(f"missing component station {route.machine_id}")
        now = self._now()
        replacement = RuntimeJob(
            job_id=str(uuid4()),
            order_id=failed_job.order_id,
            machine_id=route.machine_id,
            kind=JobKind.COMPONENT,
            operations=station.operations,
            component_type=route.component,
            created_at=now,
        )
        with self.database.transaction() as connection:
            self._insert_job(connection, replacement, now)
            self._insert_event(
                connection,
                FactoryEvent(
                    timestamp=now,
                    event_type="production.component_replacement_queued",
                    details={
                        "order_id": failed_job.order_id,
                        "component_type": route.component.value,
                        "scrapped_batch_id": failed_job.subject_id,
                        "replacement_job_id": replacement.job_id,
                    },
                ),
            )
        self._runtimes[route.machine_id].enqueue(replacement)

    def _create_downstream_job(
        self, order_id: str, kind: JobKind, machine_id: str, subject_id: str
    ) -> str:
        station = self.configuration.station(machine_id)
        if station is None:
            raise ValueError(f"unknown station: {machine_id}")
        now = self._now()
        job = RuntimeJob(
            job_id=str(uuid4()),
            order_id=order_id,
            machine_id=machine_id,
            kind=kind,
            operations=station.operations,
            subject_id=subject_id,
            status=RuntimeJobStatus.QUEUED,
            created_at=now,
        )
        with self.database.transaction() as connection:
            existing = connection.execute(
                """
                SELECT job_id FROM machine_runtime_jobs
                WHERE order_id = ? AND job_type = ? AND machine_id = ?
                  AND subject_id = ? AND status != ?
                ORDER BY created_at, job_id LIMIT 1
                """,
                (
                    order_id,
                    kind.value,
                    machine_id,
                    subject_id,
                    RuntimeJobStatus.SCRAPPED.value,
                ),
            ).fetchone()
            if existing is not None:
                return existing["job_id"]
            self._insert_job(connection, job, now)
        self._runtimes[machine_id].enqueue(job)
        return job.job_id

    def _create_runtime_job(
        self,
        order_id: str,
        kind: JobKind,
        machine_id: str,
        subject_id: str,
        *,
        status: RuntimeJobStatus,
    ) -> RuntimeJob:
        station = self.configuration.station(machine_id)
        if station is None:
            raise ValueError(f"unknown station: {machine_id}")
        now = self._now()
        job = RuntimeJob(
            job_id=str(uuid4()),
            order_id=order_id,
            machine_id=machine_id,
            kind=kind,
            operations=station.operations,
            subject_id=subject_id,
            status=status,
            created_at=now,
        )
        with self.database.transaction() as connection:
            self._insert_job(connection, job, now)
        self._runtimes[machine_id].enqueue(job)
        return job

    def _handle_completed_job(self, job: RuntimeJob) -> None:
        now = self._now()
        if job.kind is JobKind.COMPONENT:
            if job.component_batch is None or not job.component_batch.manufactured:
                raise ValueError("component runtime completed without a manufactured batch")
            job.status = RuntimeJobStatus.WAITING_QC
            self._set_order_status(job.order_id, ProductionOrderStatus.WAITING_QC)
            self._record_event(
                "production.component_manufactured",
                {
                    "order_id": job.order_id,
                    "batch_id": job.subject_id,
                    "component_type": job.component_type.value,
                    "machine_id": job.machine_id,
                    "completed_at": now.isoformat(),
                },
            )
        elif job.kind is JobKind.ASSEMBLY:
            job.status = RuntimeJobStatus.COMPLETED
            self._set_order_status(job.order_id, ProductionOrderStatus.TESTING)
            self._create_downstream_job(
                job.order_id,
                JobKind.FINAL_TEST,
                self.configuration.testing_machine_id,
                job.subject_id or "",
            )
            self._record_event(
                "production.assembly_completed",
                {
                    "order_id": job.order_id,
                    "lamp_id": job.subject_id,
                    "machine_id": job.machine_id,
                    "completed_at": now.isoformat(),
                },
            )
        elif job.kind is JobKind.FINAL_TEST:
            job.status = RuntimeJobStatus.WAITING_FINAL_TEST
            self._set_order_status(
                job.order_id, ProductionOrderStatus.WAITING_FINAL_TEST
            )
            self._record_event(
                "production.final_test_operations_completed",
                {
                    "order_id": job.order_id,
                    "lamp_id": job.subject_id,
                    "machine_id": job.machine_id,
                    "completed_at": now.isoformat(),
                    "awaiting_explicit_result": True,
                },
            )
        elif job.kind is JobKind.PACKAGING:
            self._complete_packaging(job)
        self._persist_job(job)

    def _complete_packaging(self, job: RuntimeJob) -> None:
        if job.subject_id is None:
            raise ValueError("packaging job is missing a finished lamp ID")
        existing = self.packaging.get_package(job.subject_id)
        if existing is not None:
            package = existing
        else:
            order = self.get_order(job.order_id)
            if order is None:
                raise ValueError(f"unknown production order: {job.order_id}")
            try:
                package = self.packaging.package(
                    job.subject_id, order.shipping_information
                )
            except (BOMNotConfiguredError, InsufficientMaterialError):
                job.status = RuntimeJobStatus.WAITING_MATERIAL
                self._set_order_status(
                    job.order_id, ProductionOrderStatus.WAITING_PACKAGING_MATERIAL
                )
                self._block_reasons[job.machine_id] = (
                    "packaging BOM or required material stock is unavailable"
                )
                return
            except DuplicatePackagingError:
                package = self.packaging.get_package(job.subject_id)
                if package is None:
                    raise
        job.status = RuntimeJobStatus.COMPLETED
        self._set_order_status(job.order_id, ProductionOrderStatus.PACKAGED)
        self._record_event(
            "production.packaging_completed",
            {
                "order_id": job.order_id,
                "package_id": package.package_id,
                "lamp_id": package.lamp_id,
                "completed_at": package.packaged_at.isoformat(),
            },
        )

    def _retry_waiting_packages(self, blocked_orders: set[str]) -> None:
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if (
                    job.kind is JobKind.PACKAGING
                    and job.status is RuntimeJobStatus.WAITING_MATERIAL
                    and job.order_id not in blocked_orders
                ):
                    if self._machine_is_held(job.machine_id):
                        continue
                    self._complete_packaging(job)
                    if job.status is RuntimeJobStatus.WAITING_MATERIAL:
                        blocked_orders.add(job.order_id)
                    else:
                        self._persist_job(job)

    def _time_until_m05_release(self, blocked_orders: set[str]) -> Optional[float]:
        runtime = self._runtimes[self.configuration.assembly_machine_id]
        if runtime.available_capacity == 0:
            return None
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT order_id FROM production_orders
                WHERE status IN (?, ?, ?)
                ORDER BY requested_at, order_id
                """,
                (
                    ProductionOrderStatus.COMPONENTS_READY.value,
                    ProductionOrderStatus.WAITING_ASSEMBLY_MATERIAL.value,
                    ProductionOrderStatus.WAITING_COMPONENTS.value,
                ),
            ).fetchall()
        if not any(
            row["order_id"] not in blocked_orders
            and row["order_id"] not in self._completed_order_ids
            for row in rows
        ):
            return None
        if self._pacing.last_m05_release_seconds is None:
            return 0.0
        next_release = (
            self._pacing.last_m05_release_seconds
            + self._pacing.snapshot().release_interval_seconds
        )
        return max(0.0, next_release - self._pacing.simulation_time_seconds)

    def _advance_clock(self, simulated_seconds: float) -> None:
        if simulated_seconds <= 0:
            return
        self._pacing.advance(
            simulated_seconds / self._pacing.simulation_speed,
            production_running=True,
        )

    def _refresh_machine_states(self) -> None:
        for machine_id, runtime in self._runtimes.items():
            fault_state = self._fault_hold_state(machine_id)
            if fault_state is not None:
                if fault_state is MachineState.PAUSED and runtime.running_jobs:
                    target = MachineState.RUNNING
                    reason = "finishing current operations before critical fault pause"
                else:
                    target = fault_state
                    reason = "machine held for fault resolution and recovery"
            elif self._status is EngineStatus.RECOVERY_REQUIRED:
                target = MachineState.BLOCKED_WAITING
                reason = "operator inspection and recovery required"
            elif self._status is EngineStatus.STOPPED:
                target = MachineState.STOPPED
                reason = "production stopped"
            elif self._status is EngineStatus.STOPPING and runtime.running_jobs:
                target = MachineState.RUNNING
                reason = "finishing current operations before stopping"
            elif self._status is EngineStatus.STOPPING:
                target = MachineState.STOPPED
                reason = "production stopped"
            elif self._status is EngineStatus.HELD:
                target = MachineState.PAUSED
                reason = "production held"
            elif runtime.running_jobs:
                target = MachineState.RUNNING
                reason = "eligible runtime jobs are executing"
            elif machine_id in self._machine_pause_requested or any(
                job.status is RuntimeJobStatus.PAUSED for job in runtime.jobs
            ):
                target = MachineState.PAUSED
                reason = "machine pause requested"
            else:
                reason = self._block_reasons.get(machine_id, "")
                if not reason and self._has_waiting_jobs(machine_id):
                    reason = "work is waiting for an explicit decision or resource"
                if not reason:
                    reason = self._downstream_wait_reason(machine_id)
                target = (
                    MachineState.BLOCKED_WAITING if reason else MachineState.IDLE
                )
                if not reason:
                    reason = "no eligible work"
            current = self.state_manager.state(machine_id)
            if current is MachineState.MAINTENANCE:
                continue
            if current is MachineState.FAULT and fault_state is not None:
                continue
            self._transition(machine_id, target, reason)

    def _has_waiting_jobs(self, machine_id: str) -> bool:
        return any(
            job.status
            in (
                RuntimeJobStatus.WAITING_QC,
                RuntimeJobStatus.WAITING_BIN,
                RuntimeJobStatus.WAITING_REWORK,
                RuntimeJobStatus.WAITING_FINAL_TEST,
                RuntimeJobStatus.WAITING_MATERIAL,
            )
            for job in self._runtimes[machine_id].jobs
        )

    def _downstream_wait_reason(self, machine_id: str) -> str:
        stage_machine_statuses = {
            self.configuration.assembly_machine_id: (
                ProductionOrderStatus.QUEUED.value,
                ProductionOrderStatus.COMPONENTS_IN_PROGRESS.value,
                ProductionOrderStatus.WAITING_QC.value,
                ProductionOrderStatus.WAITING_COMPONENTS.value,
                ProductionOrderStatus.COMPONENTS_READY.value,
                ProductionOrderStatus.WAITING_ASSEMBLY_MATERIAL.value,
            ),
            self.configuration.testing_machine_id: (
                ProductionOrderStatus.ASSEMBLY_IN_PROGRESS.value,
                ProductionOrderStatus.TESTING.value,
                ProductionOrderStatus.WAITING_FINAL_TEST.value,
            ),
            self.configuration.packaging_machine_id: (
                ProductionOrderStatus.TESTED_PASS.value,
                ProductionOrderStatus.WAITING_PACKAGING_MATERIAL.value,
            ),
        }
        statuses = stage_machine_statuses.get(machine_id)
        if statuses is None:
            return ""
        placeholders = ",".join("?" for _ in statuses)
        with self.database.read_connection() as connection:
            row = connection.execute(
                f"SELECT 1 FROM production_orders WHERE status IN ({placeholders}) LIMIT 1",
                statuses,
            ).fetchone()
        return "downstream work is waiting for an upstream stage" if row else ""

    def _runtime(self, machine_id: str) -> MachineRuntime:
        try:
            return self._runtimes[machine_id]
        except KeyError as error:
            raise ValueError(f"unknown machine: {machine_id}") from error

    def _machine_is_held(self, machine_id: str) -> bool:
        return (
            machine_id in self._machine_pause_requested
            or bool(self._machine_fault_holds.get(machine_id))
        )

    def _fault_hold_state(self, machine_id: str) -> Optional[MachineState]:
        severities = self._machine_fault_holds.get(machine_id, {}).values()
        if FaultSeverity.EMERGENCY in severities:
            return MachineState.FAULT
        if FaultSeverity.CRITICAL in severities:
            return MachineState.PAUSED
        return None

    def _component_job(self, batch_id: str) -> RuntimeJob:
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if job.kind is JobKind.COMPONENT and job.subject_id == batch_id:
                    return job
        raise ValueError(f"unknown runtime component batch: {batch_id}")

    def _has_running_jobs(self) -> bool:
        return any(runtime.running_jobs for runtime in self._runtimes.values())

    def _running_job_count(self) -> int:
        return sum(len(runtime.running_jobs) for runtime in self._runtimes.values())

    def _finish_stop(self, reason: str) -> None:
        self._status = EngineStatus.STOPPED
        self._persist_engine_state()
        self._record_event("production.stopped", {"reason": reason})
        for machine_id in self._runtimes:
            target = self._fault_hold_state(machine_id) or MachineState.STOPPED
            self._transition(machine_id, target, reason)

    def _transition(
        self, machine_id: str, state: MachineState, reason: str
    ) -> Optional[MachineStateTransition]:
        return self.state_manager._transition(
            machine_id,
            state,
            reason,
            authority=self._engine_authority,
            timestamp=self._now(),
        )

    def _persist_engine_state(self) -> None:
        now = self._now()
        with self.database.transaction() as connection:
            self._persist_engine_state_on(connection, now)

    def _persist_engine_state_on(
        self,
        connection: sqlite3.Connection,
        now: datetime,
        *,
        status: Optional[EngineStatus] = None,
    ) -> None:
        persisted_status = self._status if status is None else status
        if persisted_status is EngineStatus.RECOVERY_REQUIRED:
            persisted_status = EngineStatus.STOPPED
        connection.execute(
            """
            UPDATE engine_runtime_state
            SET status = ?, simulation_time_seconds = ?, speed = ?,
                last_assembly_release_seconds = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (
                persisted_status.value,
                self._pacing.simulation_time_seconds,
                self._pacing.simulation_speed,
                self._pacing.last_m05_release_seconds,
                now.isoformat(),
            ),
        )

    def _set_order_status(
        self, order_id: str, status: ProductionOrderStatus
    ) -> None:
        now = self._now()
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE production_orders SET status = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (status.value, now.isoformat(), order_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"unknown production order: {order_id}")

    @staticmethod
    def _insert_job(
        connection: sqlite3.Connection, job: RuntimeJob, now: datetime
    ) -> None:
        connection.execute(
            """
            INSERT INTO machine_runtime_jobs
                (job_id, order_id, machine_id, job_type, component_type, subject_id,
                 status, operation_index, operation_elapsed_seconds,
                 total_elapsed_seconds, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job.job_id,
                job.order_id,
                job.machine_id,
                job.kind.value,
                None if job.component_type is None else job.component_type.value,
                job.subject_id,
                job.status.value,
                job.current_operation_index,
                job.operation_elapsed_seconds,
                job.total_elapsed_seconds,
                now.isoformat(),
                now.isoformat(),
            ),
        )

    def _persist_job(self, job: RuntimeJob) -> None:
        self._persist_jobs((job,))

    def _persist_jobs(self, jobs: Iterable[RuntimeJob]) -> None:
        now = self._now()
        with self.database.transaction() as connection:
            self._persist_jobs_on(connection, tuple(jobs), now)

    def _persist_runtime_and_clock(self) -> None:
        now = self._now()
        jobs = tuple(
            job for runtime in self._runtimes.values() for job in runtime.jobs
        )
        with self.database.transaction() as connection:
            self._persist_jobs_on(connection, jobs, now)
            self._persist_engine_state_on(connection, now)

    @staticmethod
    def _persist_jobs_on(
        connection: sqlite3.Connection, jobs: Iterable[RuntimeJob], now: datetime
    ) -> None:
        connection.executemany(
            """
            UPDATE machine_runtime_jobs
            SET subject_id = ?, status = ?, operation_index = ?,
                operation_elapsed_seconds = ?, total_elapsed_seconds = ?,
                updated_at = ?
            WHERE job_id = ?
            """,
            [
                (
                    job.subject_id,
                    job.status.value,
                    job.current_operation_index,
                    job.operation_elapsed_seconds,
                    job.total_elapsed_seconds,
                    now.isoformat(),
                    job.job_id,
                )
                for job in jobs
            ],
        )

    @staticmethod
    def _insert_interruption(
        connection: sqlite3.Connection, item: MachineInterruption
    ) -> None:
        connection.execute(
            """
            INSERT INTO machine_interruption_records
                (interruption_id, job_id, order_id, machine_id, subject_id,
                 operation_index, operation_name, operation_elapsed_seconds,
                 total_elapsed_seconds, interrupted_at, reason, resolved_at,
                 disposition, inspection_notes, fault_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.interruption_id,
                item.job_id,
                item.order_id,
                item.machine_id,
                item.subject_id,
                item.operation_index,
                item.operation_name,
                item.operation_elapsed_seconds,
                item.total_elapsed_seconds,
                item.interrupted_at.isoformat(),
                item.reason,
                None,
                None,
                "",
                item.fault_id,
            ),
        )

    @staticmethod
    def _insert_event(connection: sqlite3.Connection, event: FactoryEvent) -> None:
        connection.execute(
            """
            INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.timestamp.astimezone(timezone.utc).isoformat(),
                event.event_type,
                json.dumps(event.details, separators=(",", ":"), allow_nan=False),
            ),
        )

    def _record_event(self, event_type: str, details: Mapping[str, object]) -> None:
        event = FactoryEvent(
            timestamp=self._now(),
            event_type=event_type,
            details=dict(details),
        )
        self.database.insert_event(event)