"""Central orchestration for the adaptive smart desk lamp production line."""

from __future__ import annotations

import json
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
from lampline.production.rework import ReworkManager, ReworkRecord, ScrapRecord
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


class EngineStatus(str, Enum):
    """Persistent lifecycle state of the complete production line."""

    STOPPED = "STOPPED"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    HELD = "HELD"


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
    ABORTED = "ABORTED"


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


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("engine clock must return a timezone-aware timestamp")
    return value.astimezone(timezone.utc)


class ProductionEngine:
    """Coordinate machine runtimes and existing production services.

    Orders are created only through :meth:`request_production`.     Component QC and final-test outcomes remain explicit service calls. Automatic
    demo mode derives those outcomes from deterministic simulated measurements.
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
        auto_demo_mode: bool = False,
        startup_recovery: bool = True,
    ) -> None:
        self.database = database
        self.configuration = configuration
        self._clock = clock
        self._auto_demo_mode = bool(auto_demo_mode)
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
        if startup_recovery:
            self._recover_unclean_run()
            self._reconcile_stale_force_stops()
        self._load_runtime_jobs()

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
            restart_rows = connection.execute(
                """
                SELECT jobs.* FROM machine_runtime_jobs AS jobs
                WHERE jobs.status = 'INTERRUPTED'
                    AND EXISTS (
                        SELECT 1 FROM machine_interruption_records AS interruptions
                        WHERE interruptions.job_id = jobs.job_id
                            AND lower(interruptions.reason) LIKE
                                'engine restarted while work was active%'
                    )
                ORDER BY jobs.created_at, jobs.job_id
                """
            ).fetchall()
        unclean = bool(active_rows) or self._status in (
            EngineStatus.RUNNING,
            EngineStatus.STOPPING,
        )
        if not unclean and not restart_rows:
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
                existing_restart = connection.execute(
                    """
                    SELECT 1 FROM machine_interruption_records
                    WHERE job_id = ? AND lower(reason) LIKE
                        'engine restarted while work was active%'
                    LIMIT 1
                    """,
                    (row["job_id"],),
                ).fetchone()
                if existing_restart is None:
                    connection.execute(
                        """
                        INSERT INTO machine_interruption_records
                            (interruption_id, job_id, order_id, machine_id, subject_id,
                             operation_index, operation_name, operation_elapsed_seconds,
                             total_elapsed_seconds, interrupted_at, reason)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(uuid4()),
                            row["job_id"],
                            row["order_id"],
                            row["machine_id"],
                            row["subject_id"],
                            operation_index,
                            operation_name,
                            row["operation_elapsed_seconds"],
                            row["total_elapsed_seconds"],
                            now.isoformat(),
                            "engine restarted while work was active; safe resumption pending",
                        ),
                    )
                connection.execute(
                    "UPDATE machine_runtime_jobs SET status = 'INTERRUPTED', updated_at = ? "
                    "WHERE job_id = ?",
                    (now.isoformat(), row["job_id"]),
                )
            connection.execute(
                """
                UPDATE engine_runtime_state SET status = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (EngineStatus.STOPPED.value, now.isoformat()),
            )
            candidates = connection.execute(
                """
                SELECT jobs.*, orders.status AS order_status,
                    COUNT(interruptions.interruption_id) AS interruption_count,
                    SUM(CASE WHEN lower(interruptions.reason) LIKE
                        'engine restarted while work was active%'
                        THEN 1 ELSE 0 END) AS restart_count,
                    SUM(CASE WHEN interruptions.disposition = 'ABORTED'
                        OR interruptions.fault_id IS NOT NULL
                        OR lower(interruptions.reason) NOT LIKE
                            'engine restarted while work was active%'
                        THEN 1 ELSE 0 END) AS unsafe_count
                FROM machine_runtime_jobs AS jobs
                JOIN production_orders AS orders ON orders.order_id = jobs.order_id
                LEFT JOIN machine_interruption_records AS interruptions
                    ON interruptions.job_id = jobs.job_id
                WHERE jobs.status = 'INTERRUPTED'
                    AND orders.status != ?
                GROUP BY jobs.job_id
                HAVING interruption_count > 0
                    AND restart_count = interruption_count
                    AND unsafe_count = 0
                ORDER BY jobs.created_at, jobs.job_id
                """,
                (ProductionOrderStatus.ABORTED.value,),
            ).fetchall()
            for row in candidates:
                if not self._restart_job_is_safe_on(connection, row):
                    continue
                if row["machine_id"] in self._machine_fault_holds:
                    continue
                station = self.configuration.station(row["machine_id"])
                if station is None:
                    continue
                try:
                    RuntimeJob(
                        job_id=row["job_id"],
                        order_id=row["order_id"],
                        machine_id=row["machine_id"],
                        kind=JobKind(row["job_type"]),
                        operations=station.operations,
                        component_type=(
                            None
                            if row["component_type"] is None
                            else ComponentType(row["component_type"])
                        ),
                        subject_id=row["subject_id"],
                        status=RuntimeJobStatus.QUEUED,
                        current_operation_index=row["operation_index"],
                        operation_elapsed_seconds=row[
                            "operation_elapsed_seconds"
                        ],
                        total_elapsed_seconds=row["total_elapsed_seconds"],
                        created_at=datetime.fromisoformat(row["created_at"]),
                    )
                except (TypeError, ValueError):
                    continue
                connection.execute(
                    """
                    UPDATE machine_runtime_jobs
                    SET status = 'QUEUED', updated_at = ?
                    WHERE job_id = ? AND status = 'INTERRUPTED'
                    """,
                    (now.isoformat(), row["job_id"]),
                )
                connection.execute(
                    """
                    UPDATE machine_interruption_records
                    SET disposition = 'RESUMED', resolved_at = ?,
                        inspection_notes = 'Persisted operation progress validated and job requeued after unexpected Engine Host restart.'
                    WHERE job_id = ?
                        AND lower(reason) LIKE
                            'engine restarted while work was active%'
                """,
                    (now.isoformat(), row["job_id"]),
                )
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="machine.work_recovered",
                        details={
                            "job_id": row["job_id"],
                            "order_id": row["order_id"],
                            "machine_id": row["machine_id"],
                            "operation_index": row["operation_index"],
                            "operation_elapsed_seconds": row[
                                "operation_elapsed_seconds"
                            ],
                            "total_elapsed_seconds": row["total_elapsed_seconds"],
                            "disposition": "RESUMED",
                        },
                    ),
                )
        self._status = EngineStatus.STOPPED
        for machine_id in self._runtimes:
            target = self._fault_hold_state(machine_id) or MachineState.STOPPED
            if self.state_manager.state(machine_id) is not target:
                self._transition(machine_id, target, "engine restart recovery")

    def _restart_job_is_safe_on(
        self, connection: sqlite3.Connection, job: sqlite3.Row
    ) -> bool:
        """Avoid replaying a stage whose durable output was already recorded."""

        stage_output = {
            JobKind.COMPONENT: (
                "SELECT 1 FROM component_batches WHERE batch_id = ? "
                "UNION SELECT 1 FROM component_quality_inspections "
                "WHERE component_batch_id = ? LIMIT 1",
                (job["subject_id"], job["subject_id"]),
            ),
            JobKind.ASSEMBLY: (
                "SELECT 1 FROM assembly_records WHERE lamp_id = ? LIMIT 1",
                (job["subject_id"],),
            ),
            JobKind.FINAL_TEST: (
                "SELECT 1 FROM final_test_records WHERE lamp_id = ? LIMIT 1",
                (job["subject_id"],),
            ),
            JobKind.PACKAGING: (
                "SELECT 1 FROM packaging_records WHERE lamp_id = ? LIMIT 1",
                (job["subject_id"],),
            ),
        }
        try:
            kind = JobKind(job["job_type"])
        except ValueError:
            return False
        if job["subject_id"] is None:
            return False
        query, parameters = stage_output[kind]
        return connection.execute(query, parameters).fetchone() is None

    def _reconcile_stale_force_stops(self) -> None:
        """Abort force-stopped jobs and orphan interruptions before jobs are loaded."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT jobs.*, orders.status AS order_status,
                    EXISTS (
                        SELECT 1 FROM machine_interruption_records AS interruptions
                        WHERE interruptions.job_id = jobs.job_id
                    ) AS has_interruption,
                    EXISTS (
                        SELECT 1 FROM machine_interruption_records AS interruptions
                        WHERE interruptions.job_id = jobs.job_id
                            AND interruptions.disposition = 'ABORTED'
                    ) AS has_aborted_interruption,
                    EXISTS (
                        SELECT 1 FROM machine_interruption_records AS interruptions
                        WHERE interruptions.job_id = jobs.job_id
                            AND interruptions.disposition IS NULL
                            AND interruptions.fault_id IS NULL
                            AND lower(interruptions.reason) NOT LIKE
                                'engine restarted while work was active%'
                    ) AS has_legacy_force_stop,
                    EXISTS (
                        SELECT 1 FROM machine_interruption_records AS interruptions
                        WHERE interruptions.job_id = jobs.job_id
                            AND interruptions.resolved_at IS NULL
                    ) AS has_unresolved_interruption,
                    EXISTS (
                        SELECT 1 FROM machine_runtime_jobs AS related
                        WHERE related.order_id = jobs.order_id
                            AND related.status NOT IN
                                ('COMPLETED', 'SCRAPPED', 'INTERRUPTED')
                    ) AS has_unfinished_jobs
                FROM machine_runtime_jobs AS jobs
                JOIN production_orders AS orders ON orders.order_id = jobs.order_id
                WHERE jobs.status = 'INTERRUPTED'
                ORDER BY jobs.created_at, jobs.job_id
                """
            ).fetchall()
        stale_jobs = [
            row
            for row in rows
            if (
                not row["has_interruption"]
                or row["has_aborted_interruption"]
                or row["has_legacy_force_stop"]
            )
            and (
                not row["has_interruption"]
                or row["order_status"] != ProductionOrderStatus.ABORTED.value
                or not row["has_aborted_interruption"]
                or row["has_unresolved_interruption"]
                or row["has_unfinished_jobs"]
            )
        ]
        if not stale_jobs:
            return

        now = self._now()
        order_ids = tuple(dict.fromkeys(row["order_id"] for row in stale_jobs))
        affected_machine_ids: set[str] = set()
        with self.database.transaction() as connection:
            for order_id in order_ids:
                affected_machine_ids.update(
                    row["machine_id"]
                    for row in connection.execute(
                        "SELECT DISTINCT machine_id FROM machine_runtime_jobs "
                        "WHERE order_id = ?",
                        (order_id,),
                    ).fetchall()
                )
            for job in stale_jobs:
                if not job["has_interruption"]:
                    station = self.configuration.station(job["machine_id"])
                    operation_index = int(job["operation_index"])
                    operation_name = (
                        "Unknown persisted operation"
                        if station is None
                        else (
                            station.operations[operation_index].name
                            if 0 <= operation_index < len(station.operations)
                            else "Cycle complete; handoff recovery required"
                        )
                    )
                    reason = (
                        "orphan interrupted job reconciled as aborted; "
                        "no interruption record was persisted"
                    )
                    interruption = MachineInterruption(
                        interruption_id=str(uuid4()),
                        job_id=job["job_id"],
                        order_id=job["order_id"],
                        machine_id=job["machine_id"],
                        subject_id=job["subject_id"],
                        operation_index=operation_index,
                        operation_name=operation_name,
                        operation_elapsed_seconds=job["operation_elapsed_seconds"],
                        total_elapsed_seconds=job["total_elapsed_seconds"],
                        interrupted_at=now,
                        reason=reason,
                        resolved_at=now,
                        disposition="ABORTED",
                        inspection_notes=(
                            "Reconciled from persisted runtime-job metadata at host startup."
                        ),
                        fault_id=None,
                    )
                    self._insert_interruption(connection, interruption)
                    self._insert_event(
                        connection,
                        FactoryEvent(
                            timestamp=now,
                            event_type="machine.work_interrupted",
                            details={
                                "interruption_id": interruption.interruption_id,
                                "job_id": job["job_id"],
                                "order_id": job["order_id"],
                                "machine_id": job["machine_id"],
                                "operation_index": operation_index,
                                "operation_name": operation_name,
                                "operation_elapsed_seconds": job[
                                    "operation_elapsed_seconds"
                                ],
                                "total_elapsed_seconds": job["total_elapsed_seconds"],
                                "reason": reason,
                                "disposition": "ABORTED",
                                "reconciled_from_persisted_metadata": True,
                            },
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE machine_interruption_records
                        SET disposition = 'ABORTED',
                            resolved_at = COALESCE(resolved_at, ?),
                            inspection_notes = CASE
                                WHEN inspection_notes = '' THEN
                                    'Legacy force-stop interruption reconciled at host startup.'
                                ELSE inspection_notes
                            END
                        WHERE job_id = ?
                            AND fault_id IS NULL
                            AND (
                                disposition = 'ABORTED'
                                OR (
                                    disposition IS NULL
                                    AND lower(reason) NOT LIKE
                                        'engine restarted while work was active%'
                                )
                            )
                        """,
                        (now.isoformat(), job["job_id"]),
                    )

            for order_id in order_ids:
                self._mark_order_aborted_on(
                    connection,
                    order_id,
                    now,
                    "reconciled stale force-stop interruption",
                )
                connection.execute(
                    """
                    UPDATE machine_runtime_jobs
                    SET status = 'SCRAPPED', updated_at = ?
                    WHERE order_id = ? AND status NOT IN
                        ('COMPLETED', 'SCRAPPED', 'INTERRUPTED')
                    """,
                    (now.isoformat(), order_id),
                )
                existing_abort = connection.execute(
                    """
                    SELECT 1 FROM factory_events
                    WHERE event_type = 'production.order_aborted'
                        AND json_extract(details_json, '$.order_id') = ?
                    LIMIT 1
                    """,
                    (order_id,),
                ).fetchone()
                if existing_abort is None:
                    self._insert_event(
                        connection,
                        FactoryEvent(
                            timestamp=now,
                            event_type="production.order_aborted",
                            details={
                                "order_id": order_id,
                                "reason": "stale interrupted job reconciled at host startup",
                                "disposition": "ABORTED / unfinished",
                                "job_ids": [
                                    row["job_id"]
                                    for row in stale_jobs
                                    if row["order_id"] == order_id
                                ],
                            },
                        ),
                    )

        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if job.order_id in order_ids:
                    runtime.remove_job(job.job_id)
        if self._status is EngineStatus.STOPPED:
            for machine_id in affected_machine_ids:
                target = self._fault_hold_state(machine_id) or MachineState.STOPPED
                if self.state_manager.state(machine_id) is not target:
                    self._transition(
                        machine_id, target, "stale interrupted job reconciliation"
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
                SELECT jobs.* FROM machine_runtime_jobs AS jobs
                JOIN production_orders AS orders ON orders.order_id = jobs.order_id
                WHERE jobs.status NOT IN (?, ?, ?)
                    AND orders.status != ?
                ORDER BY jobs.created_at, jobs.job_id
                """,
                (*terminal, ProductionOrderStatus.ABORTED.value),
            ).fetchall()
        for row in rows:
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
                status=RuntimeJobStatus(row["status"]),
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
            self._runtimes[row["machine_id"]].enqueue(job)

    @property
    def status(self) -> EngineStatus:
        """Return the production engine lifecycle state."""

        return self._status

    @property
    def auto_demo_mode(self) -> bool:
        """Return whether automatic demo QC, testing, and replenishment are enabled."""

        return self._auto_demo_mode

    def set_auto_demo_mode(self, enabled: bool) -> None:
        """Enable or disable automatic demo QC, final testing, and replenishment."""

        self._auto_demo_mode = bool(enabled)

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
        request_key: Optional[str] = None,
    ) -> tuple[str, ...]:
        """Create explicit unit orders; no products are generated without demand."""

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
        if request_key is not None and (
            not isinstance(request_key, str) or not request_key.strip()
        ):
            raise ValueError("request_key must be a non-empty string when provided")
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
            if request_key is not None:
                existing = connection.execute(
                    """
                    SELECT order_id, variant, shipping_information_json
                    FROM production_orders WHERE request_key = ?
                    ORDER BY rowid
                    """,
                    (request_key,),
                ).fetchall()
                if existing:
                    if (
                        len(existing) != quantity
                        or any(row["variant"] != lamp_variant.value for row in existing)
                        or any(
                            json.loads(row["shipping_information_json"])
                            != dict(shipping_information)
                            for row in existing
                        )
                    ):
                        raise ValueError(
                            "request_key was already used for a different production request"
                        )
                    return tuple(row["order_id"] for row in existing)
            for order_id in order_ids:
                connection.execute(
                    """
                    INSERT INTO production_orders
                        (order_id, variant, status, requested_at, updated_at,
                         shipping_information_json, request_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        lamp_variant.value,
                        ProductionOrderStatus.QUEUED.value,
                        now.isoformat(),
                        now.isoformat(),
                        shipping_json,
                        request_key,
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

    def order_clear_status(self) -> tuple[int, tuple[str, ...]]:
        """Return the number of safely clearable standalone orders and blockers."""

        with self.database.read_connection() as connection:
            return self._order_clear_status_on(connection)

    def clear_previous_orders(self, confirmation_text: str) -> int:
        """Clear safe standalone engine orders without deleting MES or QC history."""

        if confirmation_text != "CLEAR ALL ORDERS":
            raise ValueError("confirmation text must exactly match CLEAR ALL ORDERS")

        now = self._now()
        with self.database.transaction() as connection:
            order_count, blockers = self._order_clear_status_on(connection)
            if blockers:
                raise RuntimeError(
                    "Cannot clear previous orders: " + "; ".join(blockers)
                )
            order_ids = self._clearable_order_ids_on(connection)
            placeholders = ",".join("?" for _ in order_ids)
            connection.execute(
                f"DELETE FROM machine_runtime_jobs WHERE order_id IN ({placeholders})",
                order_ids,
            )
            connection.execute(
                f"DELETE FROM production_orders WHERE order_id IN ({placeholders})",
                order_ids,
            )
            self._insert_event(
                connection,
                FactoryEvent(
                    timestamp=now,
                    event_type="production.orders_cleared",
                    details={
                        "order_count": order_count,
                        "order_ids": list(order_ids),
                        "mes_history_retained": True,
                    },
                ),
            )
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(
                    "Clearing orders would leave foreign-key violations"
                )

        cleared_order_ids = set(order_ids)
        for runtime in self._runtimes.values():
            runtime.remove_terminal_jobs_for_orders(cleared_order_ids)
        return order_count

    def preview_current_order_discard(self) -> Optional[dict[str, object]]:
        """Return one unambiguous active MES order and its unfinished quantities."""

        with self.database.read_connection() as connection:
            candidates = connection.execute(
                """
                SELECT links.customer_order_id,
                       SUM(CASE WHEN jobs.status = 'RUNNING' THEN 1 ELSE 0 END)
                           AS running_job_count
                FROM mes_engine_order_links AS links
                LEFT JOIN machine_runtime_jobs AS jobs
                    ON jobs.order_id = links.engine_order_id
                JOIN production_orders AS orders
                    ON orders.order_id = links.engine_order_id
                JOIN mes_customer_orders AS customer_orders
                    ON customer_orders.customer_order_id = links.customer_order_id
                WHERE customer_orders.status = 'CONFIRMED'
                    AND orders.status NOT IN (?, ?, ?)
                GROUP BY links.customer_order_id
                ORDER BY running_job_count DESC, links.customer_order_id
                """,
                (
                    ProductionOrderStatus.ABORTED.value,
                    ProductionOrderStatus.PACKAGED.value,
                    ProductionOrderStatus.SCRAPPED.value,
                ),
            ).fetchall()
            running_candidates = [
                row for row in candidates if int(row["running_job_count"]) > 0
            ]
            selected = running_candidates or candidates
            if len(selected) != 1:
                return None
            customer_order_id = str(selected[0]["customer_order_id"])
            order = connection.execute(
                """
                SELECT orders.customer_order_id, orders.customer_id, orders.status,
                       orders.is_sample, orders.demo_run_id, orders.demo_order_number,
                       customer.name, orders.requested_delivery_at, orders.priority
                FROM mes_customer_orders AS orders
                JOIN mes_customers AS customer USING (customer_id)
                WHERE orders.customer_order_id = ?
                """,
                (customer_order_id,),
            ).fetchone()
            if order is None or order["status"] != "CONFIRMED":
                return None
            lines = connection.execute(
                """
                SELECT lines.variant, lines.ordered_quantity,
                       COALESCE((
                           SELECT COUNT(DISTINCT packages.lamp_id)
                           FROM mes_work_orders AS work
                           JOIN mes_engine_order_links AS links
                               ON links.work_order_id = work.work_order_id
                           JOIN machine_runtime_jobs AS jobs
                               ON jobs.order_id = links.engine_order_id
                               AND jobs.job_type = 'PACKAGING'
                           JOIN packaging_records AS packages
                               ON packages.lamp_id = jobs.subject_id
                           WHERE work.customer_order_id = lines.customer_order_id
                               AND work.variant = lines.variant
                       ), 0) AS packaged_quantity
                FROM mes_customer_order_lines AS lines
                WHERE lines.customer_order_id = ?
                ORDER BY lines.line_number
                """,
                (customer_order_id,),
            ).fetchall()
        remaining_lines = [
            {
                "variant": str(line["variant"]),
                "quantity": int(line["ordered_quantity"])
                - int(line["packaged_quantity"]),
                "packaged_quantity": int(line["packaged_quantity"]),
            }
            for line in lines
            if int(line["ordered_quantity"]) > int(line["packaged_quantity"])
        ]
        remaining_quantity = sum(int(line["quantity"]) for line in remaining_lines)
        if remaining_quantity <= 0:
            return None
        return {
            "customer_order_id": customer_order_id,
            "customer_name": str(order["name"]),
            "status": str(order["status"]),
            "is_sample": bool(order["is_sample"]),
            "demo_run_id": order["demo_run_id"],
            "demo_order_number": order["demo_order_number"],
            "requested_delivery_at": str(order["requested_delivery_at"]),
            "priority": str(order["priority"]),
            "remaining_lines": remaining_lines,
            "remaining_quantity": remaining_quantity,
            "packaged_quantity": sum(
                int(line["packaged_quantity"]) for line in lines
            ),
        }

    def discard_customer_order(
        self, customer_order_id: str, reason: str
    ) -> dict[str, object]:
        """Abort unfinished engine work for one MES order while retaining its history."""

        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("discard reason must not be empty")
        preview = self.preview_current_order_discard()
        if preview is None or preview["customer_order_id"] != customer_order_id:
            raise RuntimeError(
                "the selected customer order is no longer the unambiguous active order"
            )

        now = self._now()
        reason_text = reason.strip()
        aborted_order_ids: list[str] = []
        affected_machine_ids: set[str] = set()
        replacement: Optional[dict[str, object]] = None
        with self.database.transaction() as connection:
            order = connection.execute(
                """
                SELECT customer_id, status, is_sample, demo_run_id,
                       demo_order_number, requested_delivery_at, priority
                FROM mes_customer_orders WHERE customer_order_id = ?
                """,
                (customer_order_id,),
            ).fetchone()
            if order is None or order["status"] != "CONFIRMED":
                raise RuntimeError("customer order is no longer active")

            work_orders = connection.execute(
                """
                SELECT work.work_order_id, work.variant, work.ordered_quantity,
                       work.actual_completed_quantity, work.status
                FROM mes_work_orders AS work
                WHERE work.customer_order_id = ?
                ORDER BY work.work_order_id
                """,
                (customer_order_id,),
            ).fetchall()
            remaining_lines: list[dict[str, object]] = []
            packaged_by_work_order: dict[str, int] = {}
            for work in work_orders:
                packaged = int(
                    connection.execute(
                        """
                        SELECT COUNT(DISTINCT packages.lamp_id)
                        FROM mes_engine_order_links AS links
                        JOIN machine_runtime_jobs AS jobs
                            ON jobs.order_id = links.engine_order_id
                            AND jobs.job_type = 'PACKAGING'
                        JOIN packaging_records AS packages
                            ON packages.lamp_id = jobs.subject_id
                        WHERE links.work_order_id = ?
                        """,
                        (work["work_order_id"],),
                    ).fetchone()[0]
                )
                packaged_by_work_order[str(work["work_order_id"])] = packaged
                remaining = max(int(work["ordered_quantity"]) - packaged, 0)
                if remaining:
                    remaining_lines.append(
                        {"variant": str(work["variant"]), "quantity": remaining}
                    )
            if not work_orders:
                order_lines = connection.execute(
                    """
                    SELECT variant, ordered_quantity
                    FROM mes_customer_order_lines
                    WHERE customer_order_id = ?
                    ORDER BY line_number
                    """,
                    (customer_order_id,),
                ).fetchall()
                remaining_lines = [
                    {
                        "variant": str(line["variant"]),
                        "quantity": int(line["ordered_quantity"]),
                    }
                    for line in order_lines
                ]
            if not remaining_lines:
                raise RuntimeError("customer order has no unfinished quantity to discard")

            linked_orders = connection.execute(
                """
                SELECT DISTINCT links.engine_order_id, orders.status
                FROM mes_engine_order_links AS links
                JOIN production_orders AS orders
                    ON orders.order_id = links.engine_order_id
                WHERE links.customer_order_id = ?
                """,
                (customer_order_id,),
            ).fetchall()
            for linked in linked_orders:
                order_id = str(linked["engine_order_id"])
                packaged = connection.execute(
                    """
                    SELECT 1 FROM machine_runtime_jobs AS jobs
                    JOIN packaging_records AS packages
                        ON packages.lamp_id = jobs.subject_id
                    WHERE jobs.order_id = ?
                        AND jobs.job_type = 'PACKAGING'
                    LIMIT 1
                    """,
                    (order_id,),
                ).fetchone()
                if packaged is not None:
                    continue
                aborted_order_ids.append(order_id)
                jobs = connection.execute(
                    """
                    SELECT * FROM machine_runtime_jobs
                    WHERE order_id = ? ORDER BY created_at, job_id
                    """,
                    (order_id,),
                ).fetchall()
                active_runtime_jobs = [
                    job
                    for runtime in self._runtimes.values()
                    for job in runtime.jobs
                    if job.order_id == order_id
                    and job.status is RuntimeJobStatus.RUNNING
                ]
                runtime_jobs_by_id = {
                    job.job_id: job for job in active_runtime_jobs
                }
                for job_row in jobs:
                    job_id = str(job_row["job_id"])
                    machine_id = str(job_row["machine_id"])
                    runtime_job = runtime_jobs_by_id.get(job_id)
                    status = str(job_row["status"])
                    if status in ("COMPLETED", "SCRAPPED"):
                        continue
                    affected_machine_ids.add(machine_id)
                    if runtime_job is not None:
                        operation = runtime_job.current_operation
                        interruption = MachineInterruption(
                            interruption_id=str(uuid4()),
                            job_id=job_id,
                            order_id=order_id,
                            machine_id=machine_id,
                            subject_id=runtime_job.subject_id,
                            operation_index=runtime_job.current_operation_index,
                            operation_name=(
                                "Cycle complete; handoff interrupted"
                                if operation is None
                                else operation.name
                            ),
                            operation_elapsed_seconds=(
                                runtime_job.operation_elapsed_seconds
                            ),
                            total_elapsed_seconds=runtime_job.total_elapsed_seconds,
                            interrupted_at=now,
                            reason=reason_text,
                            resolved_at=now,
                            disposition="ABORTED",
                            inspection_notes=(
                                f"Customer order {customer_order_id} was discarded."
                            ),
                        )
                        self._insert_interruption(connection, interruption)
                        runtime_job.status = RuntimeJobStatus.INTERRUPTED
                        connection.execute(
                            """
                            UPDATE machine_runtime_jobs
                            SET status = 'INTERRUPTED', updated_at = ?
                            WHERE job_id = ?
                            """,
                            (now.isoformat(), job_id),
                        )
                        self._insert_event(
                            connection,
                            FactoryEvent(
                                timestamp=now,
                                event_type="machine.work_interrupted",
                                details={
                                    "interruption_id": interruption.interruption_id,
                                    "job_id": job_id,
                                    "order_id": order_id,
                                    "customer_order_id": customer_order_id,
                                    "machine_id": machine_id,
                                    "operation_name": interruption.operation_name,
                                    "operation_elapsed_seconds": (
                                        runtime_job.operation_elapsed_seconds
                                    ),
                                    "total_elapsed_seconds": (
                                        runtime_job.total_elapsed_seconds
                                    ),
                                    "reason": reason_text,
                                    "disposition": "ABORTED",
                                },
                            ),
                        )
                    elif status == "INTERRUPTED":
                        connection.execute(
                            """
                            UPDATE machine_interruption_records
                            SET disposition = 'ABORTED',
                                resolved_at = COALESCE(resolved_at, ?),
                                inspection_notes = CASE
                                    WHEN inspection_notes = '' THEN ?
                                    ELSE inspection_notes
                                END
                            WHERE job_id = ?
                            """,
                            (
                                now.isoformat(),
                                f"Customer order {customer_order_id} was discarded.",
                                job_id,
                            ),
                        )
                    else:
                        connection.execute(
                            """
                            UPDATE machine_runtime_jobs
                            SET status = 'SCRAPPED', updated_at = ?
                            WHERE job_id = ?
                            """,
                            (now.isoformat(), job_id),
                        )
                connection.execute(
                    """
                    UPDATE production_orders
                    SET status = ?, updated_at = ?
                    WHERE order_id = ?
                    """,
                    (
                        ProductionOrderStatus.ABORTED.value,
                        now.isoformat(),
                        order_id,
                    ),
                )
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="production.order_aborted",
                        details={
                            "order_id": order_id,
                            "customer_order_id": customer_order_id,
                            "reason": reason_text,
                            "disposition": "ABORTED / unfinished",
                            "job_ids": [str(job["job_id"]) for job in jobs],
                            "machine_ids": sorted(
                                {str(job["machine_id"]) for job in jobs}
                            ),
                        },
                    ),
                )

            for work in work_orders:
                work_order_id = str(work["work_order_id"])
                packaged = packaged_by_work_order[work_order_id]
                ordered = int(work["ordered_quantity"])
                old_status = str(work["status"])
                if packaged >= ordered:
                    if old_status != "COMPLETED":
                        connection.execute(
                            """
                            UPDATE mes_work_orders
                            SET actual_completed_quantity = ?, status = 'COMPLETED',
                                completion_at = COALESCE(completion_at, ?)
                            WHERE work_order_id = ?
                            """,
                            (packaged, now.isoformat(), work_order_id),
                        )
                        self._insert_work_order_history_on(
                            connection,
                            work_order_id,
                            old_status,
                            "COMPLETED",
                            now,
                            "Order discard preserved fully packaged work.",
                            customer_order_id,
                        )
                    connection.execute(
                        """
                        UPDATE mes_work_order_tracking
                        SET actual_completed_quantity = ?,
                            current_stage = 'Completed',
                            completion_at = COALESCE(completion_at, ?),
                            last_update_at = ?
                        WHERE work_order_id = ?
                        """,
                        (
                            packaged,
                            now.isoformat(),
                            now.isoformat(),
                            work_order_id,
                        ),
                    )
                    continue
                connection.execute(
                    """
                    UPDATE mes_work_orders
                    SET actual_completed_quantity = ?, status = 'CANCELLED'
                    WHERE work_order_id = ?
                    """,
                    (packaged, work_order_id),
                )
                connection.execute(
                    """
                    UPDATE mes_work_order_tracking
                    SET actual_completed_quantity = ?,
                        current_stage = 'Discarded / unfinished',
                        last_update_at = ?
                    WHERE work_order_id = ?
                    """,
                    (packaged, now.isoformat(), work_order_id),
                )
                connection.execute(
                    """
                    UPDATE mes_production_queue SET status = 'CANCELLED'
                    WHERE work_order_id = ? AND status != 'COMPLETED'
                    """,
                    (work_order_id,),
                )
                if old_status != "CANCELLED":
                    self._insert_work_order_history_on(
                        connection,
                        work_order_id,
                        old_status,
                        "CANCELLED",
                        now,
                        f"Discarded by operator: {reason_text}",
                        customer_order_id,
                    )

            connection.execute(
                """
                UPDATE mes_customer_orders
                SET status = 'CANCELLED',
                    demo_order_number = CASE
                        WHEN demo_run_id IS NULL THEN demo_order_number
                        ELSE NULL
                    END
                WHERE customer_order_id = ?
                """,
                (customer_order_id,),
            )
            connection.execute(
                """
                INSERT INTO mes_customer_order_status_history
                    (history_id, customer_order_id, from_status, to_status,
                     changed_at, details_json)
                VALUES (?, ?, 'CONFIRMED', 'CANCELLED', ?, ?)
                """,
                (
                    str(uuid4()),
                    customer_order_id,
                    now.isoformat(),
                    json.dumps(
                        {
                            "source": "operator_discard_current_order",
                            "reason": reason_text,
                            "aborted_engine_order_ids": aborted_order_ids,
                            "remaining_quantity": preview["remaining_quantity"],
                        },
                        separators=(",", ":"),
                    ),
                ),
            )
            if order["demo_run_id"] is not None:
                replacement = {
                    "run_id": str(order["demo_run_id"]),
                    "order_number": int(order["demo_order_number"]),
                    "customer_id": str(order["customer_id"]),
                    "requested_delivery_at": str(order["requested_delivery_at"]),
                    "priority": str(order["priority"]),
                    "lines": remaining_lines,
                }
                connection.execute(
                    """
                    UPDATE demo_production_runs
                    SET status = 'STOPPED', updated_at = ?
                    WHERE run_id = ? AND status = 'ACTIVE'
                    """,
                    (now.isoformat(), replacement["run_id"]),
                )
            self._insert_event(
                connection,
                FactoryEvent(
                    timestamp=now,
                    event_type="mes.demo_order_discarded",
                    details={
                        "customer_order_id": customer_order_id,
                        "reason": reason_text,
                        "discarded_at": now.isoformat(),
                        "aborted_engine_order_ids": aborted_order_ids,
                        "packaged_quantity": preview["packaged_quantity"],
                        "replacement": replacement,
                        "replacement_created": False,
                    },
                ),
            )

        aborted = set(aborted_order_ids)
        for machine_id, runtime in self._runtimes.items():
            for job in runtime.jobs:
                if job.order_id in aborted:
                    runtime.remove_job(job.job_id)
                    self._machine_pause_requested.discard(machine_id)
        for machine_id in affected_machine_ids:
            self._block_reasons.pop(machine_id, None)
        self._refresh_machine_states()
        return {
            "customer_order_id": customer_order_id,
            "aborted_engine_order_ids": aborted_order_ids,
            "remaining_quantity": preview["remaining_quantity"],
            "packaged_quantity": preview["packaged_quantity"],
            "replacement_pending": replacement is not None,
            "reason": reason_text,
        }

    @staticmethod
    def _insert_work_order_history_on(
        connection: sqlite3.Connection,
        work_order_id: str,
        from_status: str,
        to_status: str,
        now: datetime,
        reason: str,
        customer_order_id: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO mes_work_order_status_history
                (history_id, work_order_id, from_status, to_status, stage,
                 changed_at, details_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                work_order_id,
                from_status,
                to_status,
                "Discarded / unfinished" if to_status == "CANCELLED" else "Completed",
                now.isoformat(),
                json.dumps(
                    {
                        "customer_order_id": customer_order_id,
                        "reason": reason,
                    },
                    separators=(",", ":"),
                ),
            ),
        )

    def _order_clear_status_on(
        self, connection: sqlite3.Connection
    ) -> tuple[int, tuple[str, ...]]:
        order_ids = self._clearable_order_ids_on(connection)
        blockers: list[str] = []
        if self._status is not EngineStatus.STOPPED:
            blockers.append("production must be fully STOPPED")
        if any(runtime.running_jobs for runtime in self._runtimes.values()):
            blockers.append("one or more machine operations are still active")

        job_counts = {
            row["status"]: int(row["job_count"])
            for row in connection.execute(
                """
                SELECT status, COUNT(*) AS job_count
                FROM machine_runtime_jobs
                GROUP BY status
                """
            ).fetchall()
        }
        unfinished_statuses = {
            status: count
            for status, count in job_counts.items()
            if status
            not in {
                RuntimeJobStatus.COMPLETED.value,
                RuntimeJobStatus.INTERRUPTED.value,
                RuntimeJobStatus.SCRAPPED.value,
            }
        }
        if unfinished_statuses:
            summary = ", ".join(
                f"{status}: {count}"
                for status, count in sorted(unfinished_statuses.items())
            )
            blockers.append("active or waiting production jobs remain (" + summary + ")")

        unresolved_interruptions = int(
            connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records "
                "WHERE resolved_at IS NULL"
            ).fetchone()[0]
        )
        if unresolved_interruptions:
            blockers.append(
                f"{unresolved_interruptions} interrupted job(s) still require recovery"
            )

        pending_rework = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM rework_records
                WHERE status IN ('OPEN', 'AWAITING_REINSPECTION')
                """
            ).fetchone()[0]
        )
        if pending_rework:
            blockers.append(
                f"{pending_rework} component rework item(s) remain unresolved"
            )

        pending_qc = job_counts.get(RuntimeJobStatus.WAITING_QC.value, 0)
        if pending_qc:
            blockers.append(f"{pending_qc} component batch(es) still await QC")

        unfinished_orders = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM production_orders
                WHERE status NOT IN (?, ?, ?)
                """,
                (
                    ProductionOrderStatus.PACKAGED.value,
                    ProductionOrderStatus.SCRAPPED.value,
                    ProductionOrderStatus.ABORTED.value,
                ),
            ).fetchone()[0]
        )
        if unfinished_orders:
            blockers.append(
                f"{unfinished_orders} production order(s) are not complete or scrapped"
            )
        if not order_ids:
            blockers.append(
                "no standalone orders are eligible; MES-linked orders and their history are retained"
            )
        return len(order_ids), tuple(blockers)

    @staticmethod
    def _clearable_order_ids_on(
        connection: sqlite3.Connection,
    ) -> tuple[str, ...]:
        rows = connection.execute(
            """
            SELECT orders.order_id
            FROM production_orders AS orders
            WHERE NOT EXISTS (
                    SELECT 1 FROM mes_engine_order_links AS links
                    WHERE links.engine_order_id = orders.order_id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM mes_product_genealogy AS genealogy
                    WHERE genealogy.engine_order_id = orders.order_id
                )
                AND json_extract(
                    orders.shipping_information_json, '$.customer_order_id'
                ) IS NULL
                AND NOT EXISTS (
                    SELECT 1 FROM machine_interruption_records AS interruptions
                    WHERE interruptions.order_id = orders.order_id
                )
            ORDER BY orders.requested_at, orders.order_id
            """
        ).fetchall()
        return tuple(row["order_id"] for row in rows)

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

    def start(self) -> None:
        """Start eligible queued work and resume work stopped at op boundaries."""

        if self._status is EngineStatus.RUNNING:
            return
        if self._status is not EngineStatus.STOPPED:
            raise RuntimeError(f"cannot start production from {self._status.value}")
        self._machine_pause_requested.clear()
        for machine_id, runtime in self._runtimes.items():
            if machine_id in self._machine_fault_holds:
                continue
            for job in runtime.jobs:
                if job.status is RuntimeJobStatus.PAUSED:
                    job.status = RuntimeJobStatus.QUEUED
                    self._persist_job(job)
        self._status = EngineStatus.RUNNING
        if self._auto_demo_mode:
            from lampline.core.demo_bootstrap import DemoInventoryService

            DemoInventoryService(
                self.database,
                self.inventory,
                self.final_testing,
                clock=self._clock,
            ).ensure_initialized()
        self._persist_engine_state()
        self._record_event("production.started", {})
        self._schedule_work(set())
        if self._auto_demo_mode:
            self._process_auto_demo_step()

    def stop(self) -> None:
        """Request a graceful stop after every active machine's current operation."""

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
                    resolved_at=now,
                    disposition="ABORTED",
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
                            "disposition": "ABORTED",
                        },
                    ),
                )
                interruptions.append(interruption)
                job.status = RuntimeJobStatus.INTERRUPTED
            self._persist_jobs_on(connection, active, now)
            affected_order_ids = tuple(
                dict.fromkeys(interruption.order_id for interruption in interruptions)
            )
            for order_id in affected_order_ids:
                self._mark_order_aborted_on(connection, order_id, now, reason.strip())
                connection.execute(
                    """
                    UPDATE machine_runtime_jobs
                    SET status = 'SCRAPPED', updated_at = ?
                    WHERE order_id = ? AND status NOT IN
                        ('COMPLETED', 'SCRAPPED', 'INTERRUPTED')
                    """,
                    (now.isoformat(), order_id),
                )
                self._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="production.order_aborted",
                        details={
                            "order_id": order_id,
                            "reason": reason.strip(),
                            "disposition": "ABORTED / unfinished",
                        },
                    ),
                )
            self._status = EngineStatus.STOPPED
            self._persist_engine_state_on(connection, now)
        aborted_orders = {item.order_id for item in interruptions}
        for runtime in self._runtimes.values():
            for job in runtime.jobs:
                if job.order_id in aborted_orders:
                    if job.status not in (
                        RuntimeJobStatus.COMPLETED,
                        RuntimeJobStatus.SCRAPPED,
                        RuntimeJobStatus.INTERRUPTED,
                    ):
                        job.status = RuntimeJobStatus.SCRAPPED
                    runtime.remove_job(job.job_id)
        for machine_id in self._runtimes:
            target = self._fault_hold_state(machine_id) or MachineState.STOPPED
            self._transition(machine_id, target, "force stop")
        return tuple(interruptions)

    @staticmethod
    def _mark_order_aborted_on(
        connection: sqlite3.Connection,
        order_id: str,
        now: datetime,
        reason: str,
    ) -> None:
        connection.execute(
            """
            UPDATE production_orders SET status = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (
                ProductionOrderStatus.ABORTED.value,
                now.isoformat(),
                order_id,
            ),
        )
        work_orders = connection.execute(
            """
            SELECT work.work_order_id, work.status
            FROM mes_engine_order_links AS links
            JOIN mes_work_orders AS work USING (work_order_id)
            WHERE links.engine_order_id = ?
            """,
            (order_id,),
        ).fetchall()
        for work_order in work_orders:
            work_order_id = work_order["work_order_id"]
            if work_order["status"] in ("QUEUED", "IN_PROGRESS"):
                connection.execute(
                    "UPDATE mes_work_orders SET status = 'ON_HOLD' "
                    "WHERE work_order_id = ?",
                    (work_order_id,),
                )
                ProductionEngine._insert_event(
                    connection,
                    FactoryEvent(
                        timestamp=now,
                        event_type="production.order_aborted",
                        details={
                            "order_id": order_id,
                            "reason": reason,
                            "disposition": "ABORTED / unfinished",
                        },
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO mes_work_order_status_history
                        (history_id, work_order_id, from_status, to_status, stage,
                         changed_at, details_json)
                    VALUES (?, ?, ?, 'ON_HOLD', 'Aborted / unfinished', ?, ?)
                    """,
                    (
                        str(uuid4()),
                        work_order_id,
                        work_order["status"],
                        now.isoformat(),
                        json.dumps(
                            {
                                "engine_order_id": order_id,
                                "reason": reason,
                                "disposition": "ABORTED / unfinished",
                            },
                            separators=(",", ":"),
                        ),
                    ),
                )
            connection.execute(
                """
                UPDATE mes_work_order_tracking
                SET current_stage = 'Aborted / unfinished', last_update_at = ?
                WHERE work_order_id = ?
                """,
                (now.isoformat(), work_order_id),
            )
            connection.execute(
                """
                UPDATE mes_production_queue SET status = 'ON_HOLD'
                WHERE work_order_id = ? AND status IN ('QUEUED', 'IN_PROGRESS')
                """,
                (work_order_id,),
            )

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
        if self._auto_demo_mode and self._status is EngineStatus.RUNNING:
            self._process_auto_demo_step()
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
            if self._auto_demo_mode and self._status is EngineStatus.RUNNING:
                self._process_auto_demo_step()
            self._schedule_work(blocked_orders)

            if self._status is EngineStatus.STOPPING and not self._has_running_jobs():
                self._finish_stop("graceful stop completed")
                break

        self._refresh_machine_states()
        self._persist_engine_state()
        return requested - remaining

    def _process_auto_demo_step(self) -> None:
        """Process automatic demo stock replenishment, QC, and final testing."""

        from lampline.core.demo_bootstrap import DemoInventoryService
        from lampline.core.settings import (
            SimulationSettingsStore,
            automatic_final_test_outcome,
            default_final_test_results,
        )

        settings = SimulationSettingsStore(self.database).get_settings()
        if not settings.auto_demo_mode:
            return
        if settings.auto_inventory_replenishment:
            DemoInventoryService(
                self.database,
                self.inventory,
                self.final_testing,
                clock=self._clock,
            ).replenish_low_stock()
        if settings.auto_qc:
            for runtime in self._runtimes.values():
                for job in runtime.jobs:
                    if (
                        job.kind is JobKind.COMPONENT
                        and job.status is RuntimeJobStatus.WAITING_REWORK
                        and job.subject_id is not None
                    ):
                        self.complete_component_rework(
                            job.subject_id,
                            "Automated demo repair and dimensional adjustment",
                            repaired_at=self._now(),
                        )
            for pending in self.pending_component_inspections():
                job = self._component_job(pending.batch_id)
                history = self.quality.inspection_history(pending.batch_id)
                awaiting_reinspection = any(
                    record.status.value == "AWAITING_REINSPECTION"
                    for record in self.rework.rework_history(pending.batch_id)
                )
                if history and not awaiting_reinspection:
                    continue
                if job.component_batch is None or job.component_type is None:
                    raise ValueError("automatic QC is missing its component batch")
                repaired = bool(history and awaiting_reinspection)
                measurements = self.quality.simulated_measurements(
                    job.component_batch, repaired=repaired
                )
                criteria = self.quality.inspection_criteria(job.component_type)
                outcome, defect_reason, repairable = (
                    self.quality.evaluate_measurements(
                        job.component_type,
                        measurements,
                        repaired=repaired,
                    )
                )
                self.submit_component_inspection(
                    pending.batch_id,
                    outcome,
                    defect_description=(
                        "" if outcome is InspectionOutcome.PASS else defect_reason
                    ),
                    defect_reason=(
                        "" if outcome is InspectionOutcome.PASS else defect_reason
                    ),
                    repairable=repairable,
                    measured_values=measurements,
                    inspection_criteria=criteria,
                    inspected_at=self._now(),
                )
        if settings.auto_final_test:
            for order in self.list_orders():
                if order.status is ProductionOrderStatus.WAITING_FINAL_REWORK:
                    self.resubmit_after_final_rework(order.order_id)
            for pending in self.pending_final_tests():
                history = self.final_testing.test_history(pending.lamp_id)
                previously_reworked = bool(
                    history
                    and history[-1].outcome is FinalTestOutcome.REWORK_REQUIRED
                )
                if history and not previously_reworked:
                    continue
                criteria = self.final_testing.get_criteria(pending.variant)
                results = default_final_test_results(
                    pending.variant,
                    criteria,
                    repaired=previously_reworked,
                )
                outcome, defect_reason = automatic_final_test_outcome(
                    results,
                    criteria,
                    previously_reworked=previously_reworked,
                )
                self.submit_final_test_results(
                    pending.order_id,
                    results,
                    outcome,
                    defect_reason=defect_reason,
                    tested_at=self._now(),
                )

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
        measured_values: Optional[Mapping[str, object]] = None,
        inspection_criteria: Optional[Mapping[str, object]] = None,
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
                inspected_at=inspected_at or self._now(),
            )

        disposition = self.rework.process_inspection(inspection)
        replacement_queued = False
        if inspection.outcome is InspectionOutcome.PASS:
            try:
                component_bin = self.inventory.deposit(batch_id, job.component_type)
            except BinFullError:
                job.status = RuntimeJobStatus.WAITING_BIN
                self._block_reasons[job.machine_id] = "approved component BIN is full"
                self._record_event(
                    "inventory.bin_full",
                    {
                        "order_id": job.order_id,
                        "batch_id": batch_id,
                        "component_type": job.component_type.value,
                        "machine_id": job.machine_id,
                    },
                )
            except DuplicateComponentError:
                if not self._component_was_deposited(batch_id):
                    raise
                job.status = RuntimeJobStatus.COMPLETED
            else:
                job.status = RuntimeJobStatus.COMPLETED
                self._record_event(
                    "inventory.component_deposited",
                    {
                        "order_id": job.order_id,
                        "batch_id": batch_id,
                        "component_type": job.component_type.value,
                        "machine_id": job.machine_id,
                        "bin_quantity": component_bin.quantity,
                        "bin_capacity": component_bin.capacity,
                    },
                )
        elif inspection.outcome is InspectionOutcome.REWORK_REQUIRED:
            if isinstance(disposition, ScrapRecord):
                job.status = RuntimeJobStatus.SCRAPPED
                replacement_queued = self._queue_replacement_component(job)
            else:
                job.status = RuntimeJobStatus.WAITING_REWORK
        else:
            job.status = RuntimeJobStatus.SCRAPPED
            replacement_queued = self._queue_replacement_component(job)

        self._persist_job(job)
        order_status = (
            ProductionOrderStatus.COMPONENTS_IN_PROGRESS
            if replacement_queued
            else ProductionOrderStatus.SCRAPPED
        ) if job.status is RuntimeJobStatus.SCRAPPED else (
            ProductionOrderStatus.WAITING_REWORK
            if job.status is RuntimeJobStatus.WAITING_REWORK
            else ProductionOrderStatus.WAITING_QC
        )
        self._set_order_status(job.order_id, order_status)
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
                "measured_values": (
                    None if measured_values is None else dict(measured_values)
                ),
                "inspection_criteria": (
                    None if inspection_criteria is None else dict(inspection_criteria)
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

        order = self.get_order(order_id)
        if order is None or order.status is ProductionOrderStatus.ABORTED:
            raise ValueError(f"order {order_id} is not eligible for final testing")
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
            tested_at=tested_at or self._now(),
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
        self._record_event(
            "production.final_rework_completed",
            {
                "order_id": order_id,
                "lamp_id": row["lamp_id"],
                "job_id": job_id,
            },
        )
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
            if order_id in blocked_orders:
                continue
            if not self._pacing.may_release_m05():
                self._block_reasons[self.configuration.assembly_machine_id] = (
                    "M05 pacing release interval has not elapsed"
                )
                break
            try:
                record = self.assembly.assemble(
                    LampVariant(row["variant"]), assembled_at=self._now()
                )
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
            self._record_event(
                "inventory.component_consumed",
                {
                    "order_id": order_id,
                    "lamp_id": record.lamp_id,
                    "machine_id": self.configuration.assembly_machine_id,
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
            component_bin = self.inventory.deposit(job.subject_id, job.component_type)
        except BinFullError:
            job.status = RuntimeJobStatus.WAITING_BIN
            self._block_reasons[job.machine_id] = "approved component BIN is full"
        except DuplicateComponentError:
            if not self._component_was_deposited(job.subject_id):
                raise
            job.status = RuntimeJobStatus.COMPLETED
        else:
            job.status = RuntimeJobStatus.COMPLETED
            self._record_event(
                "inventory.component_deposited",
                {
                    "order_id": job.order_id,
                    "batch_id": job.subject_id,
                    "component_type": job.component_type.value,
                    "machine_id": job.machine_id,
                    "bin_quantity": component_bin.quantity,
                    "bin_capacity": component_bin.capacity,
                },
            )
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

    def _queue_replacement_component(self, failed_job: RuntimeJob) -> bool:
        if failed_job.component_type is None:
            raise ValueError("scrapped runtime job has no component type")
        now = self._now()
        with self.database.read_connection() as connection:
            previous_scraps = int(
                connection.execute(
                    """
                    SELECT COUNT(*) FROM machine_runtime_jobs
                    WHERE order_id = ? AND job_type = 'COMPONENT'
                        AND component_type = ? AND status = 'SCRAPPED'
                        AND job_id != ?
                    """,
                    (
                        failed_job.order_id,
                        failed_job.component_type.value,
                        failed_job.job_id,
                    ),
                ).fetchone()[0]
            )
        if previous_scraps >= 1:
            self._set_order_status(
                failed_job.order_id, ProductionOrderStatus.SCRAPPED
            )
            self._record_event(
                "production.component_replacement_limit_reached",
                {
                    "order_id": failed_job.order_id,
                    "component_type": failed_job.component_type.value,
                    "scrapped_batch_id": failed_job.subject_id,
                    "replacement_limit": 1,
                },
            )
            return False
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
        return True

    def _create_downstream_job(
        self, order_id: str, kind: JobKind, machine_id: str, subject_id: str
    ) -> str:
        order = self.get_order(order_id)
        if order is None or order.status is ProductionOrderStatus.ABORTED:
            raise ValueError(f"order {order_id} is aborted and cannot proceed downstream")
        job = self._create_runtime_job(
            order_id, kind, machine_id, subject_id, status=RuntimeJobStatus.QUEUED
        )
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
        order = self.get_order(job.order_id)
        if order is None or order.status is ProductionOrderStatus.ABORTED:
            job.status = RuntimeJobStatus.SCRAPPED
            self._persist_job(job)
            return
        existing = self.packaging.get_package(job.subject_id)
        if existing is not None:
            package = existing
        else:
            order = self.get_order(job.order_id)
            if order is None:
                raise ValueError(f"unknown production order: {job.order_id}")
            try:
                package = self.packaging.package(
                    job.subject_id,
                    order.shipping_information,
                    packaged_at=self._now(),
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
        if not any(row["order_id"] not in blocked_orders for row in rows):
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
            if current is not target:
                if target is MachineState.BLOCKED_WAITING:
                    self._record_event(
                        "machine.blocked",
                        {"machine_id": machine_id, "reason": reason},
                    )
                elif current is MachineState.BLOCKED_WAITING and target in (
                    MachineState.RUNNING,
                    MachineState.IDLE,
                ):
                    self._record_event(
                        "machine.resumed",
                        {"machine_id": machine_id, "reason": reason},
                    )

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
        self, connection: sqlite3.Connection, now: datetime
    ) -> None:
        connection.execute(
            """
            UPDATE engine_runtime_state
            SET status = ?, simulation_time_seconds = ?, speed = ?,
                last_assembly_release_seconds = ?, updated_at = ?
            WHERE singleton_id = 1
            """,
            (
                self._status.value,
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
                None if item.resolved_at is None else item.resolved_at.isoformat(),
                item.disposition,
                item.inspection_notes,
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