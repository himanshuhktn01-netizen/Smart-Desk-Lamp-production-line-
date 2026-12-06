"""Central orchestration for the adaptive smart desk lamp production line."""

from __future__ import annotations

import json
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
from lampline.production.rework import ReworkManager, ReworkRecord, ScrapRecord
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)
from lampline.storage.database import Database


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
        max_component_replacements: int = 2,
    ) -> None:
        if (
            isinstance(max_component_replacements, bool)
            or not isinstance(max_component_replacements, int)
            or max_component_replacements < 0
        ):
            raise ValueError("max_component_replacements must be a non-negative integer")
        self.database = database
        self.configuration = configuration
        self._clock = clock
        self.max_component_replacements = max_component_replacements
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
        self._recover_unclean_run()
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
        assembly_station = self.configuration.station(
            self.configuration.assembly_machine_id
        )
        if assembly_station is None:
            raise ValueError("the configured assembly station is missing")
        self._pacing = ProductionPacing(
            simulation_speed=row["speed"],
            simulation_time_seconds=row["simulation_time_seconds"],
            last_m05_release_seconds=row["last_assembly_release_seconds"],
            release_interval_seconds=(
                assembly_station.cycle_time_seconds
                / self._runtimes[assembly_station.machine_id].capacity
            ),
        )

    def _recover_unclean_run(self) -> None:
        with self.database.read_connection() as connection:
            active_rows = connection.execute(
                "SELECT * FROM machine_runtime_jobs WHERE status = 'RUNNING' "
                "ORDER BY created_at, job_id"
            ).fetchall()
        unclean = bool(active_rows) or self._status in (
            EngineStatus.RUNNING,
            EngineStatus.STOPPING,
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
                        "engine restarted while work was active; inspection required",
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
        self._status = EngineStatus.STOPPED
        for machine_id in self._runtimes:
            target = self._fault_hold_state(machine_id) or MachineState.STOPPED
            if self.state_manager.state(machine_id) is not target:
                self._transition(machine_id, target, "unclean engine recovery")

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
        use_approved_fifo_stock: bool = False,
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
        if not isinstance(use_approved_fifo_stock, bool):
            raise ValueError("use_approved_fifo_stock must be a bool")
        if use_approved_fifo_stock and quantity != 1:
            raise ValueError("approved FIFO allocation is limited to one lamp per request")
        if not isinstance(shipping_information, Mapping) or not shipping_information:
            raise ValueError("shipping information must be a non-empty mapping")
        if use_approved_fifo_stock and any(
            order.status
            not in {
                ProductionOrderStatus.PACKAGED,
                ProductionOrderStatus.SCRAPPED,
            }
            for order in self.list_orders()
        ):
            raise RuntimeError(
                "approved FIFO allocation requires no unfinished production orders"
            )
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
        if use_approved_fifo_stock:
            self.allocate_approved_fifo_stock(order_ids)
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        return order_ids

    def allocate_approved_fifo_stock(self, order_ids: Iterable[str]) -> None:
        """Assign unreserved FIFO BIN batches to queued component jobs."""

        selected_order_ids = tuple(dict.fromkeys(order_ids))
        if not selected_order_ids:
            return
        order_statuses = {
            order.order_id: order.status for order in self.list_orders()
        }
        missing_order_ids = set(selected_order_ids) - order_statuses.keys()
        if missing_order_ids:
            raise ValueError(f"unknown production order: {min(missing_order_ids)}")
        terminal_statuses = {
            ProductionOrderStatus.PACKAGED,
            ProductionOrderStatus.SCRAPPED,
        }
        active_statuses = {
            status.value
            for status in ProductionOrderStatus
            if status not in terminal_statuses
        }

        for route in self.configuration.component_routes:
            stock = self.inventory.get_bin(route.component)
            if not stock.batch_ids:
                continue
            with self.database.read_connection() as connection:
                allocated_rows = connection.execute(
                    """
                    SELECT json_extract(events.details_json, '$.batch_id') AS batch_id
                    FROM factory_events AS events
                    JOIN production_orders AS orders
                        ON orders.order_id = json_extract(events.details_json, '$.order_id')
                    WHERE events.event_type = 'production.component_allocated_from_bin'
                        AND json_extract(events.details_json, '$.component_type') = ?
                        AND orders.status IN ({})
                    """.format(",".join("?" for _ in active_statuses)),
                    (route.component.value, *sorted(active_statuses)),
                ).fetchall()
            reserved_batch_ids = {
                row["batch_id"]
                for row in allocated_rows
                if row["batch_id"] in stock.batch_ids
            }
            available_batch_ids = tuple(
                batch_id
                for batch_id in stock.batch_ids
                if batch_id not in reserved_batch_ids
            )
            runtime = self._runtimes[route.machine_id]
            jobs_by_order = {
                job.order_id: job
                for job in runtime.jobs
                if job.kind is JobKind.COMPONENT
                and job.component_type is route.component
                and job.status is RuntimeJobStatus.QUEUED
                and job.subject_id is None
                and job.order_id in selected_order_ids
            }
            candidate_jobs = [
                jobs_by_order[order_id]
                for order_id in selected_order_ids
                if order_id in jobs_by_order
            ]
            for job, batch_id in zip(candidate_jobs, available_batch_ids):
                job.status = RuntimeJobStatus.COMPLETED
                self._persist_job(job)
                self._record_event(
                    "production.component_allocated_from_bin",
                    {
                        "order_id": job.order_id,
                        "component_type": route.component.value,
                        "batch_id": batch_id,
                    },
                )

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
        """Return the persisted order count and blockers for a safe order clear."""

        with self.database.read_connection() as connection:
            return self._order_clear_status_on(connection)

    def clear_previous_orders(self, confirmation_text: str) -> int:
        """Delete orders and their direct FK dependents in one audited transaction."""

        if confirmation_text != "CLEAR ALL ORDERS":
            raise ValueError("confirmation text must exactly match CLEAR ALL ORDERS")

        now = self._now()
        with self.database.transaction() as connection:
            order_count, blockers = self._order_clear_status_on(connection)
            if blockers:
                raise RuntimeError(
                    "Cannot clear previous orders: " + "; ".join(blockers)
                )

            order_ids = tuple(
                row["order_id"]
                for row in connection.execute(
                    "SELECT order_id FROM production_orders ORDER BY requested_at, order_id"
                ).fetchall()
            )
            if order_ids:
                connection.execute(
                    "DELETE FROM machine_interruption_records "
                    "WHERE order_id IN (SELECT order_id FROM production_orders)"
                )
                connection.execute(
                    "DELETE FROM machine_runtime_jobs "
                    "WHERE order_id IN (SELECT order_id FROM production_orders)"
                )
                connection.execute("DELETE FROM production_orders")

            self._insert_event(
                connection,
                FactoryEvent(
                    timestamp=now,
                    event_type="production.orders_cleared",
                    details={
                        "order_count": order_count,
                        "order_ids": list(order_ids),
                    },
                ),
            )
            foreign_key_violations = connection.execute(
                "PRAGMA foreign_key_check"
            ).fetchall()
            if foreign_key_violations:
                raise RuntimeError(
                    "Clearing orders would leave foreign-key violations"
                )

        cleared_order_ids = set(order_ids)
        for runtime in self._runtimes.values():
            runtime.remove_terminal_jobs_for_orders(cleared_order_ids)
        return order_count

    def _order_clear_status_on(
        self, connection: sqlite3.Connection
    ) -> tuple[int, tuple[str, ...]]:
        """Evaluate both persisted and in-memory production interlocks."""

        order_count = int(
            connection.execute("SELECT COUNT(*) FROM production_orders").fetchone()[0]
        )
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
        active_count = job_counts.get(RuntimeJobStatus.RUNNING.value, 0)
        if active_count and not any(
            "operations are still active" in blocker for blocker in blockers
        ):
            blockers.append("one or more machine operations are still active")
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
        in_memory_unfinished = sum(
            1
            for runtime in self._runtimes.values()
            for job in runtime.jobs
            if job.status
            not in {
                RuntimeJobStatus.COMPLETED,
                RuntimeJobStatus.INTERRUPTED,
                RuntimeJobStatus.SCRAPPED,
            }
        )
        if unfinished_statuses or in_memory_unfinished:
            status_summary = ", ".join(
                f"{status}: {count}"
                for status, count in sorted(unfinished_statuses.items())
            )
            detail = (
                f" ({status_summary})"
                if status_summary
                else f" ({in_memory_unfinished} in-memory job(s))"
            )
            blockers.append("active or waiting production jobs remain" + detail)

        unresolved_interruptions = int(
            connection.execute(
                """
                SELECT COUNT(*) FROM machine_interruption_records
                WHERE resolved_at IS NULL
                """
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
                WHERE status NOT IN (?, ?)
                """,
                (
                    ProductionOrderStatus.PACKAGED.value,
                    ProductionOrderStatus.SCRAPPED.value,
                ),
            ).fetchone()[0]
        )
        if unfinished_orders:
            blockers.append(
                f"{unfinished_orders} production order(s) are not complete or scrapped"
            )
        return order_count, tuple(blockers)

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
        if not self._has_pending_production_demand():
            return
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
            self._status = EngineStatus.STOPPED
            self._persist_engine_state_on(connection, now)
        for machine_id in self._runtimes:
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
            self._persist_runtime_and_clock(active)
            for job in completed:
                if job.status is RuntimeJobStatus.RUNNING:
                    self._handle_completed_job(job)
            self._schedule_work(blocked_orders)

            if self._status is EngineStatus.STOPPING and not self._has_running_jobs():
                self._finish_stop("graceful stop completed")
                break

        if self._status is EngineStatus.RUNNING:
            self._stop_when_no_pending_demand()
        if self._status is not EngineStatus.STOPPED:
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
        decision_source: Optional[str] = None,
        decision_reason: str = "",
        simulated_measurements: Optional[Mapping[str, object]] = None,
    ) -> QualityInspection:
        """Persist an explicit QC decision and route approved/failed batches."""

        if decision_source is not None and not decision_source.strip():
            raise ValueError("decision_source must not be blank")
        if simulated_measurements is not None:
            if not isinstance(simulated_measurements, Mapping):
                raise ValueError("simulated_measurements must be a mapping")
            try:
                json.dumps(dict(simulated_measurements), allow_nan=False)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "simulated_measurements must be JSON serializable"
                ) from error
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
        replacement_queued = True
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
            if isinstance(disposition, ScrapRecord):
                job.status = RuntimeJobStatus.SCRAPPED
                replacement_queued = self._queue_replacement_component(
                    job,
                    decision_source=decision_source,
                    decision_reason=decision_reason,
                )
            else:
                job.status = RuntimeJobStatus.WAITING_REWORK
        else:
            job.status = RuntimeJobStatus.SCRAPPED
            replacement_queued = self._queue_replacement_component(
                job,
                decision_source=decision_source,
                decision_reason=decision_reason,
            )

        self._persist_job(job)
        self._set_order_status(
            job.order_id,
            (
                ProductionOrderStatus.COMPONENTS_IN_PROGRESS
                if (
                    inspection.outcome is InspectionOutcome.SCRAP_REQUIRED
                    or isinstance(disposition, ScrapRecord)
                )
                else (
                    ProductionOrderStatus.WAITING_REWORK
                    if inspection.outcome is InspectionOutcome.REWORK_REQUIRED
                    else ProductionOrderStatus.WAITING_QC
                )
            ),
        )
        event_details: dict[str, object] = {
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
            "disposition_type": (
                "rework"
                if isinstance(disposition, ReworkRecord)
                else "scrap"
                if isinstance(disposition, ScrapRecord)
                else None
            ),
            "decision_source": decision_source or "operator",
            "decision_reason": decision_reason,
        }
        if simulated_measurements is not None:
            event_details["simulated_measurements"] = dict(simulated_measurements)
        self._record_event(
            "quality.component_inspected",
            event_details,
        )
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
        if not replacement_queued:
            self._mark_order_scrapped_if_replacement_exhausted(job.order_id)
        return inspection

    def complete_component_rework(
        self,
        batch_id: str,
        repair_actions: str,
        *,
        repaired_at: Optional[datetime] = None,
        decision_source: Optional[str] = None,
    ) -> ReworkRecord:
        """Record external repair actions and return the batch for QC reinspection."""

        if decision_source is not None and not decision_source.strip():
            raise ValueError("decision_source must not be blank")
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
                "decision_source": decision_source or "operator",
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
        decision_source: Optional[str] = None,
        decision_reason: str = "",
        simulated_measurements: Optional[Mapping[str, object]] = None,
    ) -> FinalTestRecord:
        """Persist explicit M06 results; only PASS queues packaging."""

        if decision_source is not None and not decision_source.strip():
            raise ValueError("decision_source must not be blank")
        if simulated_measurements is not None:
            if not isinstance(simulated_measurements, Mapping):
                raise ValueError("simulated_measurements must be a mapping")
            try:
                json.dumps(dict(simulated_measurements), allow_nan=False)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "simulated_measurements must be JSON serializable"
                ) from error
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
        event_details: dict[str, object] = {
            "order_id": order_id,
            "lamp_id": record.lamp_id,
            "test_id": record.test_id,
            "outcome": record.outcome.value,
            "defect_reason": record.defect_reason,
            "decision_source": decision_source or "operator",
            "decision_reason": decision_reason,
        }
        if simulated_measurements is not None:
            event_details["simulated_measurements"] = dict(simulated_measurements)
        self._record_event(
            "quality.final_test_recorded",
            event_details,
        )
        if self._status is EngineStatus.RUNNING:
            self._schedule_work(set())
            self._stop_when_no_pending_demand()
        return record

    def resubmit_after_final_rework(
        self,
        order_id: str,
        *,
        repair_actions: str = "",
        decision_source: Optional[str] = None,
    ) -> str:
        """Queue a full M06 re-test after externally completed product rework."""

        if decision_source is not None and not decision_source.strip():
            raise ValueError("decision_source must not be blank")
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
        if repair_actions or decision_source is not None:
            self._record_event(
                "production.final_rework_completed",
                {
                    "order_id": order_id,
                    "lamp_id": row["lamp_id"],
                    "repair_actions": repair_actions,
                    "decision_source": decision_source or "operator",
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
        elif (
            self._status is EngineStatus.STOPPED
            and not self._has_pending_production_demand()
        ):
            self._transition(
                machine_id,
                MachineState.IDLE,
                "fault recovery completed with no pending production demand",
            )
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
                            break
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
        if any(
            self.inventory.get_bin(component).quantity < quantity
            for component, quantity in self.configuration.required_components
        ):
            self._block_reasons[self.configuration.assembly_machine_id] = (
                "one or more approved component BINs are empty"
            )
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
                SELECT orders.order_id
                FROM production_orders AS orders
                JOIN machine_runtime_jobs AS jobs ON jobs.order_id = orders.order_id
                WHERE orders.status IN (?, ?, ?, ?, ?)
                    AND jobs.job_type = 'COMPONENT'
                    AND jobs.status = 'COMPLETED'
                GROUP BY orders.order_id
                HAVING COUNT(DISTINCT jobs.component_type) = ?
                """,
                (
                    ProductionOrderStatus.QUEUED.value,
                    ProductionOrderStatus.COMPONENTS_IN_PROGRESS.value,
                    ProductionOrderStatus.WAITING_COMPONENTS.value,
                    ProductionOrderStatus.WAITING_QC.value,
                    ProductionOrderStatus.WAITING_REWORK.value,
                    len(ComponentType),
                ),
            ).fetchall()
        for row in rows:
            self._set_order_status(
                row["order_id"], ProductionOrderStatus.COMPONENTS_READY
            )

    def _queue_replacement_component(
        self,
        failed_job: RuntimeJob,
        *,
        decision_source: Optional[str] = None,
        decision_reason: str = "",
    ) -> bool:
        if failed_job.component_type is None:
            raise ValueError("scrapped runtime job has no component type")
        previous_attempts = sum(
            1
            for runtime in self._runtimes.values()
            for candidate in runtime.jobs
            if candidate.order_id == failed_job.order_id
            and candidate.kind is JobKind.COMPONENT
            and candidate.component_type is failed_job.component_type
        )
        replacements_already_created = max(previous_attempts - 1, 0)
        if replacements_already_created >= self.max_component_replacements:
            self._record_event(
                "production.component_replacement_limit_reached",
                {
                    "order_id": failed_job.order_id,
                    "component_type": failed_job.component_type.value,
                    "scrapped_batch_id": failed_job.subject_id,
                    "replacement_limit": self.max_component_replacements,
                    "decision_source": decision_source or "system",
                    "decision_reason": decision_reason,
                },
            )
            return False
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
                        "decision_source": decision_source or "system",
                        "decision_reason": decision_reason,
                    },
                ),
            )
        self._runtimes[route.machine_id].enqueue(replacement)
        return True

    def _mark_order_scrapped_if_replacement_exhausted(self, order_id: str) -> None:
        order = self.get_order(order_id)
        if order is None or order.status not in {
            ProductionOrderStatus.COMPONENTS_IN_PROGRESS,
            ProductionOrderStatus.WAITING_COMPONENTS,
        }:
            return
        terminal_jobs = {
            RuntimeJobStatus.COMPLETED,
            RuntimeJobStatus.INTERRUPTED,
            RuntimeJobStatus.SCRAPPED,
        }
        order_jobs = [
            job
            for runtime in self._runtimes.values()
            for job in runtime.jobs
            if job.order_id == order_id
        ]
        if order_jobs and all(job.status in terminal_jobs for job in order_jobs):
            self._set_order_status(order_id, ProductionOrderStatus.SCRAPPED)

    def _create_downstream_job(
        self, order_id: str, kind: JobKind, machine_id: str, subject_id: str
    ) -> str:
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

    def _has_pending_production_demand(self) -> bool:
        terminal_statuses = (
            ProductionOrderStatus.PACKAGED.value,
            ProductionOrderStatus.SCRAPPED.value,
        )
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM production_orders
                WHERE status NOT IN (?, ?)
                LIMIT 1
                """,
                terminal_statuses,
            ).fetchone()
        return row is not None

    def _stop_when_no_pending_demand(self) -> None:
        if (
            self._status is EngineStatus.RUNNING
            and not self._has_pending_production_demand()
        ):
            self._finish_stop("no pending production demand")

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

    def _persist_runtime_and_clock(self, jobs: Iterable[RuntimeJob]) -> None:
        now = self._now()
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