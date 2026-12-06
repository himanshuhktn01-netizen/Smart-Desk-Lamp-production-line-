"""Worker-thread ownership for the database, engine, and fault services."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QElapsedTimer, QObject, QThread, QTimer, Signal, Slot

from CMMS.config import DEFAULT_MAINTENANCE_DATABASE_PATH
from CMMS.controllers.maintenance_controller import MaintenanceController
from CMMS.models import MaintenanceExecutionStatus
from CMMS.reporting import build_maintenance_report, export_maintenance_report
from CMMS.services.maintenance_service import MaintenanceService
from HMI.demo_production import BasicLampDemoProduction
from lampline.core.engine import (
    EngineStatus,
    MaintenanceInterlockStatus,
    ProductionEngine,
)
from lampline.production.fault_manager import AuthorizationCheck, FaultManager
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


@dataclass
class RuntimeServices:
    """Services created and accessed only on the HMI worker thread."""

    database: Database
    engine: ProductionEngine
    fault_manager: FaultManager
    maintenance_service: MaintenanceService | None = None
    maintenance_controller: MaintenanceController | None = None
    maintenance_error: str | None = None
    demo_production: BasicLampDemoProduction | None = None


RuntimeFactory = Callable[[], RuntimeServices]


def create_runtime_services(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    *,
    fault_authorize: AuthorizationCheck | None = None,
    maintenance_database_path: str | Path | None = None,
) -> RuntimeServices:
    """Construct persistent services; call this only from the worker thread."""

    database = Database(database_path)
    try:
        engine = ProductionEngine(database, fault_authorize=fault_authorize)
        fault_manager = engine.fault_manager
    except Exception:
        database.close()
        raise
    if maintenance_database_path is None:
        if Path(database_path).resolve() == Path(DEFAULT_DATABASE_PATH).resolve():
            maintenance_database_path = DEFAULT_MAINTENANCE_DATABASE_PATH
        else:
            path = Path(database_path)
            maintenance_database_path = path.with_name(f"{path.stem}.cmms.db")
    maintenance_service = None
    maintenance_controller = None
    maintenance_error = None
    try:
        maintenance_service = MaintenanceService(
            maintenance_database_path,
            production_database_path=database.path,
            simulation_seconds=engine.simulation_time_seconds,
        )
        maintenance_controller = MaintenanceController(maintenance_service)
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
        maintenance_error = f"Maintenance services are unavailable: {error}"
    return RuntimeServices(
        database,
        engine,
        fault_manager,
        maintenance_service,
        maintenance_controller,
        maintenance_error,
        BasicLampDemoProduction(engine),
    )


class HMIWorker(QObject):
    """Own and operate all database-backed services on its QThread."""

    snapshot_ready = Signal(object)
    error_occurred = Signal(str)
    operation_completed = Signal(str)
    maintenance_history_ready = Signal(object)
    maintenance_report_finished = Signal(str)
    closed = Signal()

    def __init__(
        self,
        runtime_factory: RuntimeFactory,
        *,
        interval_ms: int = 250,
    ) -> None:
        super().__init__()
        self._runtime_factory = runtime_factory
        self._interval_ms = interval_ms
        self._services: RuntimeServices | None = None
        self._timer: QTimer | None = None
        self._elapsed_timer: QElapsedTimer | None = None
        self._closed = False
        self._maintenance_reconciliation_error: str | None = None
        self._background_tasks = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="cmms-background",
        )

    @Slot()
    def initialize(self) -> None:
        """Create services and timer after the worker enters its thread."""

        try:
            self._services = self._runtime_factory()
            if (
                self._services.maintenance_service is None
                and self._services.maintenance_error is not None
            ):
                self._maintenance_reconciliation_error = (
                    self._services.maintenance_error
                )
            try:
                self._reconcile_maintenance_interlocks(self._services)
            except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
                self._maintenance_reconciliation_error = str(error)
                self.error_occurred.emit(
                    f"Maintenance interlocks could not be restored: {error}"
                )
            self._timer = QTimer(self)
            self._timer.setInterval(self._interval_ms)
            self._timer.timeout.connect(self._on_tick)
            self._timer.start()
            self._elapsed_timer = QElapsedTimer()
            self._elapsed_timer.start()
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"Unable to initialize production services: {error}")

    @Slot()
    def refresh(self) -> None:
        """Publish a fresh immutable-by-convention data snapshot."""

        self._publish_snapshot()

    @Slot(str, object)
    def dispatch(self, action: str, arguments: object) -> None:
        """Execute one approved UI action in the worker thread."""

        services = self._services
        if services is None:
            self.error_occurred.emit("Production services are not available.")
            return
        args = arguments if isinstance(arguments, tuple) else ()
        if action in {"load_machine_history", "export_maintenance_report"}:
            try:
                maintenance = self._require_maintenance_service(services)
                if action == "load_machine_history":
                    filters = args[0] if args and isinstance(args[0], dict) else {}
                    request_id = filters.get("request_id")
                    future = self._background_tasks.submit(
                        maintenance.machine_maintenance_history,
                        machine_id=filters.get("machine_id") or None,
                        work_type=filters.get("work_type") or None,
                        status=filters.get("status") or None,
                        start_date=filters.get("start_date") or None,
                        end_date=filters.get("end_date") or None,
                    )
                    future.add_done_callback(
                        lambda result: self._on_machine_history_loaded(
                            result, request_id
                        )
                    )
                else:
                    (
                        report_type,
                        destination,
                        start_date,
                        end_date,
                        machine_id,
                        work_order_id,
                    ) = args
                    simulation_seconds = services.engine.simulation_time_seconds
                    future = self._background_tasks.submit(
                        self._generate_maintenance_report,
                        maintenance,
                        report_type,
                        destination,
                        simulation_seconds,
                        start_date,
                        end_date,
                        machine_id,
                        work_order_id,
                    )
                    future.add_done_callback(self._on_maintenance_report_generated)
            except Exception as error:
                self.error_occurred.emit(
                    f"{action.replace('_', ' ').title()} failed: {error}"
                )
            return
        try:
            engine = services.engine
            if action == "start":
                if self._maintenance_reconciliation_error is not None:
                    raise RuntimeError(
                        "maintenance interlocks must be restored before production starts"
                    )
                if services.demo_production is None:
                    raise RuntimeError("demo production service is unavailable")
                services.demo_production.start()
            elif action == "stop":
                engine.stop()
            elif action == "force_stop":
                engine.force_stop(*args)
            elif action == "reset":
                engine.reset()
            elif action == "set_simulation_speed":
                engine.set_simulation_speed(*args)
            elif action == "pause":
                engine.hold()
            elif action == "resume":
                engine.resume()
            elif action == "pause_machine":
                engine.pause_machine(*args)
            elif action == "resume_machine":
                engine.resume(*args)
            elif action == "update_preventive_plan":
                if services.maintenance_service is None:
                    raise RuntimeError(
                        services.maintenance_error
                        or "Maintenance services are unavailable."
                    )
                services.maintenance_service.update_preventive_plan(
                    args[0],
                    simulation_seconds=engine.simulation_time_seconds,
                    actor_id=args[1],
                    enabled=args[2],
                    schedule_weekday=args[3],
                    estimated_duration_minutes=args[4],
                    recurrence_interval_days=args[5],
                    instructions=args[6],
                )
            elif action == "transition_maintenance_work_order":
                if services.maintenance_service is None:
                    raise RuntimeError(
                        services.maintenance_error
                        or "Maintenance services are unavailable."
                    )
                services.maintenance_service.transition_work_order(
                    args[0],
                    args[1],
                    actor_id=args[2],
                    completion_summary="" if len(args) < 4 else args[3],
                    inspection_findings="" if len(args) < 5 else args[4],
                    signoff_technician_id=None if len(args) < 6 else args[5],
                )
            elif action == "request_engine_maintenance":
                maintenance = self._require_maintenance_service(services)
                maintenance.request_engine_maintenance(
                    args[0],
                    simulation_seconds=engine.simulation_time_seconds,
                    actor_id=args[1],
                )
                self._reconcile_maintenance_interlocks(services)
            elif action == "start_engine_maintenance":
                maintenance = self._require_maintenance_service(services)
                request = next(
                    (
                        item
                        for item in maintenance.list_engine_maintenance_requests()
                        if item.work_order_id == args[0]
                    ),
                    None,
                )
                if request is None:
                    raise ValueError("work order has no maintenance execution request")
                if any(
                    job.status.value == "RUNNING"
                    for job in engine.machine_jobs(request.machine_id)
                ):
                    raise RuntimeError(
                        "finish the machine's active production operation first"
                    )
                maintenance.start_engine_maintenance(
                    args[0],
                    actor_id=args[1],
                )
                self._reconcile_maintenance_interlocks(services)
            elif action == "complete_engine_maintenance":
                maintenance = self._require_maintenance_service(services)
                maintenance.complete_engine_maintenance(
                    args[0],
                    completion_summary=args[1],
                    inspection_findings=args[2],
                    signoff_technician_id=args[3],
                    actor_id=args[4],
                    simulation_seconds=engine.simulation_time_seconds,
                )
                self._reconcile_maintenance_interlocks(services)
            elif action == "release_engine_maintenance":
                maintenance = self._require_maintenance_service(services)
                request = next(
                    (
                        item
                        for item in maintenance.list_engine_maintenance_requests()
                        if item.work_order_id == args[0]
                    ),
                    None,
                )
                if request is None:
                    raise ValueError("work order has no maintenance execution request")
                if request.status is not MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE:
                    raise ValueError(
                        "complete the maintenance work order before machine release"
                    )
                engine.release_maintenance(request.machine_id, request.request_id)
                maintenance.mark_engine_maintenance_released(
                    request.request_id,
                    actor_id=args[1],
                )
                self._reconcile_maintenance_interlocks(services)
            elif action == "create_corrective_work_order":
                if services.maintenance_service is None:
                    raise RuntimeError(
                        services.maintenance_error
                        or "Maintenance services are unavailable."
                    )
                services.maintenance_service.create_corrective_work_order(
                    machine_id=args[0],
                    summary=args[1],
                    description=args[2],
                    priority=args[3],
                    due_at=args[4],
                    planned_duration_minutes=args[5],
                    repair_instructions=args[6],
                    actor_id=args[7],
                )
            elif action == "create_technician":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.create_technician(
                    technician_id=args[0],
                    name=args[1],
                    role=args[2],
                    email=args[3],
                    phone=args[4],
                    skills=tuple(args[5]),
                    actor_id=args[6],
                )
            elif action == "update_technician":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.update_technician(
                    args[0],
                    name=args[1],
                    role=args[2],
                    email=args[3],
                    phone=args[4],
                    skills=tuple(args[5]),
                    status=args[6],
                    availability=args[7],
                    actor_id=args[8],
                )
            elif action == "assign_technician":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.assign_technician(
                    args[0], args[1], actor_id=args[2]
                )
            elif action == "unassign_technician":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.unassign_technician(
                    args[0], args[1], actor_id=args[2]
                )
            elif action == "reassign_technician":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.reassign_technician(
                    args[0], args[1], args[2], actor_id=args[3]
                )
            elif action == "record_checklist_result":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.record_checklist_result(
                    args[0],
                    args[1],
                    notes=args[2],
                    corrective_action=args[3],
                    completed_by=args[4],
                )
            elif action == "create_spare_part":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.create_spare_part(
                    part_id=args[0],
                    name=args[1],
                    description=args[2],
                    on_hand=args[3],
                    minimum_stock=args[4],
                    compatible_machine_ids=tuple(args[5]),
                    actor_id=args[6],
                )
            elif action == "adjust_spare_part_stock":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.adjust_spare_part_stock(
                    args[0], args[1], actor_id=args[2], notes=args[3]
                )
            elif action == "reserve_spare_part":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.reserve_spare_part(
                    args[0], args[1], args[2], actor_id=args[3]
                )
            elif action == "consume_spare_part":
                if services.maintenance_service is None:
                    raise RuntimeError(services.maintenance_error or "CMMS unavailable.")
                services.maintenance_service.consume_spare_part(
                    args[0], actor_id=args[1], notes=args[2]
                )
            elif action == "acknowledge_fault":
                services.fault_manager.acknowledge_fault(*args)
            elif action == "resolve_fault":
                services.fault_manager.resolve_fault(
                    args[0],
                    args[1],
                    inspection_notes=args[2],
                    disposition=args[3],
                )
            elif action == "close_notification":
                services.fault_manager.close_notification(*args)
            elif action == "resume_after_resolution":
                services.fault_manager.resume_after_resolution(*args)
            else:
                raise ValueError(f"Unknown HMI action: {action}")
            self.operation_completed.emit(action)
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"{action.replace('_', ' ').title()} failed: {error}")

    @Slot()
    def shutdown(self) -> None:
        """Stop the worker timer and close its database without stopping production."""

        if self._closed:
            self.closed.emit()
            return
        self._closed = True
        if self._timer is not None:
            self._timer.stop()
        self._background_tasks.shutdown(wait=True)
        if self._services is not None:
            try:
                self._services.database.close()
            except Exception as error:
                self.error_occurred.emit(f"Database close failed: {error}")
        self.closed.emit()
        thread = self.thread()
        if isinstance(thread, QThread):
            thread.quit()

    @staticmethod
    def _generate_maintenance_report(
        maintenance: MaintenanceService,
        report_type: str,
        destination: str,
        simulation_seconds: float,
        start_date: str,
        end_date: str,
        machine_id: str,
        work_order_id: str,
    ) -> str:
        report = build_maintenance_report(
            maintenance.reporting_records(),
            report_type,
            simulation_seconds=simulation_seconds,
            start_date=start_date or None,
            end_date=end_date or None,
            machine_id=machine_id or None,
            work_order_id=work_order_id or None,
        )
        return str(export_maintenance_report(report, destination))

    def _on_machine_history_loaded(
        self,
        future: Future[tuple[dict[str, object], ...]],
        request_id: object,
    ) -> None:
        try:
            self.maintenance_history_ready.emit(
                {"request_id": request_id, "rows": future.result()}
            )
        except Exception as error:
            self.error_occurred.emit(f"Machine maintenance history failed: {error}")

    def _on_maintenance_report_generated(self, future: Future[str]) -> None:
        try:
            destination = future.result()
        except Exception as error:
            self.error_occurred.emit(f"Maintenance report export failed: {error}")
        else:
            self.maintenance_report_finished.emit(destination)

    def _on_tick(self) -> None:
        services = self._services
        if services is None:
            return
        try:
            if services.maintenance_service is not None:
                try:
                    self._reconcile_maintenance_interlocks(services)
                except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
                    self._maintenance_reconciliation_error = str(error)
                    self.error_occurred.emit(
                        f"Maintenance interlock reconciliation failed: {error}"
                    )
            elapsed = (
                self._interval_ms / 1000
                if self._elapsed_timer is None
                else self._elapsed_timer.restart() / 1000
            )
            status = services.engine.status
            if status in (EngineStatus.RUNNING, EngineStatus.STOPPING):
                services.engine.advance(elapsed)
            if services.demo_production is not None:
                services.demo_production.tick()
            if services.maintenance_service is not None:
                try:
                    services.maintenance_service.ingest_production_fault_events(
                        services.database,
                        services.engine.fault_manager,
                    )
                    services.maintenance_service.run_preventive_scheduler(
                        services.engine.simulation_time_seconds
                    )
                except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
                    self.error_occurred.emit(
                        f"Preventive maintenance scheduling failed: {error}"
                    )
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"Production update failed: {error}")

    @staticmethod
    def _require_maintenance_service(services: RuntimeServices) -> MaintenanceService:
        if services.maintenance_service is None:
            raise RuntimeError(
                services.maintenance_error or "Maintenance services are unavailable."
            )
        return services.maintenance_service

    def _reconcile_maintenance_interlocks(
        self, services: RuntimeServices
    ) -> None:
        maintenance = services.maintenance_service
        if maintenance is None:
            return
        engine = services.engine
        for request in maintenance.list_engine_maintenance_requests(active_only=True):
            disposition = engine.request_maintenance(
                request.machine_id,
                request.request_id,
            )
            if disposition is MaintenanceInterlockStatus.BLOCKED_BY_FAULT:
                blocking_reason = self._machine_maintenance_block_reason(
                    services, request.machine_id
                )
            else:
                blocking_reason = ""
            maintenance.update_engine_maintenance_status(
                request.request_id,
                MaintenanceExecutionStatus(disposition.value),
                blocking_reason=blocking_reason,
            )
        self._maintenance_reconciliation_error = None

    @staticmethod
    def _machine_maintenance_block_reason(
        services: RuntimeServices, machine_id: str
    ) -> str:
        blocking_faults = [
            fault
            for fault in services.fault_manager.list_faults(active_only=True)
            if fault.machine_id == machine_id
            and (
                getattr(fault, "requires_maintenance", False)
                or fault.severity.value in {"CRITICAL", "EMERGENCY"}
            )
        ]
        if blocking_faults:
            return "; ".join(
                f"{fault.severity.value} fault {fault.fault_id}: {fault.description}"
                for fault in blocking_faults
            )
        return "Machine is in Fault state and requires authorized recovery."

    def _publish_snapshot(self) -> None:
        services = self._services
        if services is None:
            return
        try:
            self.snapshot_ready.emit(self._make_snapshot(services))
        except Exception as error:
            self.error_occurred.emit(f"Unable to read production data: {error}")

    @staticmethod
    def _make_snapshot(services: RuntimeServices) -> dict[str, object]:
        """Build a value-only view without exposing services to the GUI thread."""

        engine = services.engine
        orders = engine.list_orders()
        demo_production = (
            services.demo_production.snapshot()
            if services.demo_production is not None
            else {
                "run_id": None,
                "order_id": None,
                "target_quantity": 0,
                "packaged_quantity": 0,
                "production_state": (
                    "READY"
                    if engine.status is EngineStatus.STOPPED
                    else engine.status.value
                ),
            }
        )
        with services.database.read_connection() as connection:
            packaged_orders = {
                row["order_id"]
                for row in connection.execute(
                    """
                    SELECT DISTINCT jobs.order_id
                    FROM machine_runtime_jobs AS jobs
                    JOIN packaging_records AS packages
                        ON packages.lamp_id = jobs.subject_id
                    WHERE jobs.job_type = 'PACKAGING'
                    """
                )
            }
            component_inspections = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT component_batch_id AS batch_id, machine_id, inspected_at,
                           result, defect_description, defect_reason, repairable
                    FROM component_quality_inspections
                    ORDER BY inspection_sequence DESC LIMIT 50
                    """
                )
            ]
            final_test_records = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT lamp_id, variant, outcome, tested_at, defect_reason
                    FROM final_test_records
                    ORDER BY test_sequence DESC LIMIT 50
                    """
                )
            ]
            rework_records = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT rework_id, component_batch_id, defect_reason,
                           repair_actions, assigned_to, created_at, repaired_at,
                           completed_at, status
                    FROM rework_records
                    ORDER BY created_at DESC LIMIT 50
                    """
                )
            ]
            scrap_records = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT scrap_id, component_batch_id, reason, source, scrapped_at
                    FROM scrap_records
                    ORDER BY scrapped_at DESC LIMIT 50
                    """
                )
            ]
            completed_lamps = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT lamps.lamp_id, lamps.variant, lamps.assembled_at,
                           packages.package_id, packages.packaged_at,
                           packages.shipping_information_json
                    FROM finished_lamps AS lamps
                    JOIN packaging_records AS packages ON packages.lamp_id = lamps.lamp_id
                    ORDER BY packages.packaged_at DESC LIMIT 200
                    """
                )
            ]
            genealogy = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT genealogy.lamp_id, lamps.variant, genealogy.component_type,
                           genealogy.component_batch_id, assembly.assembled_at
                    FROM assembly_component_genealogy AS genealogy
                    JOIN finished_lamps AS lamps ON lamps.lamp_id = genealogy.lamp_id
                    JOIN assembly_records AS assembly
                        ON assembly.assembly_id = genealogy.assembly_id
                    ORDER BY assembly.assembled_at DESC, genealogy.component_type
                    LIMIT 800
                    """
                )
            ]
            interruptions = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT interruptions.interruption_id, interruptions.fault_id,
                           interruptions.order_id, interruptions.machine_id,
                           interruptions.subject_id, interruptions.operation_name,
                           interruptions.operation_elapsed_seconds,
                           interruptions.total_elapsed_seconds,
                           interruptions.interrupted_at, interruptions.reason,
                           interruptions.resolved_at, interruptions.disposition,
                           interruptions.inspection_notes
                    FROM machine_interruption_records AS interruptions
                    ORDER BY interruptions.interrupted_at DESC LIMIT 200
                    """
                )
            ]
        order_rows = [
            {
                "order_id": order.order_id,
                "variant": order.variant.value,
                "status": order.status.value,
                "requested_at": order.requested_at.isoformat(),
                "updated_at": order.updated_at.isoformat(),
                "shipping": dict(order.shipping_information),
                "packaged": order.order_id in packaged_orders,
            }
            for order in orders
        ]
        faults = tuple(services.fault_manager.list_faults(active_only=False))
        fault_held_machines = {
            fault.machine_id
            for fault in faults
            if fault.active
            and fault.machine_id is not None
            and fault.severity.value in {"CRITICAL", "EMERGENCY"}
        }
        faults_by_machine: dict[str, list[dict[str, object]]] = {}
        for fault in faults:
            if fault.machine_id is None:
                continue
            faults_by_machine.setdefault(fault.machine_id, []).append(
                {
                    "fault_id": fault.fault_id,
                    "severity": fault.severity.value,
                    "description": fault.description,
                    "active": fault.active,
                    "requires_maintenance": getattr(
                        fault, "requires_maintenance", False
                    ),
                    "recovery_required": getattr(
                        fault, "requires_operator_recovery", False
                    ),
                }
            )
        machines: list[dict[str, object]] = []
        for station in engine.configuration.stations:
            jobs = engine.machine_jobs(station.machine_id)
            active_job = next(
                (job for job in jobs if job.status.value == "RUNNING"),
                next((job for job in jobs if job.status.value not in {"COMPLETED", "SCRAPPED", "INTERRUPTED"}), None),
            )
            operation_duration = (
                None
                if active_job is None
                or active_job.current_operation_index >= len(station.operations)
                else station.operations[active_job.current_operation_index].duration_seconds
            )
            machines.append(
                {
                    "machine_id": station.machine_id,
                    "name": station.name,
                    "state": engine.machine_state(station.machine_id).value,
                    "engine_status": engine.status.value,
                    "fault_recovery_required": station.machine_id in fault_held_machines,
                    "outstanding_faults": tuple(
                        fault
                        for fault in faults_by_machine.get(station.machine_id, ())
                        if fault["active"] or fault["requires_maintenance"]
                    ),
                    "maintenance_request_id": engine.maintenance_request_id(
                        station.machine_id
                    ),
                    "cycle_time_seconds": engine.machine_cycle_time(station.machine_id),
                    "capacity": engine.machine_capacity(station.machine_id),
                    "available_capacity": engine.machine_available_capacity(station.machine_id),
                    "operation": (
                        None if active_job is None else active_job.current_operation_name
                    ),
                    "operation_elapsed_seconds": (
                        None if active_job is None else active_job.operation_elapsed_seconds
                    ),
                    "operation_duration_seconds": operation_duration,
                    "job": (
                        None
                        if active_job is None
                        else {
                            "order_id": active_job.order_id,
                            "status": active_job.status.value,
                            "elapsed_seconds": active_job.total_elapsed_seconds,
                            "operation_index": active_job.current_operation_index,
                            "completed_operations": active_job.completed_operations,
                        }
                    ),
                }
            )
        bins = [
            {
                "component": item.component_type.value,
                "machine_id": item.machine_id,
                "quantity": item.quantity,
                "capacity": item.capacity,
                "available_capacity": item.available_capacity,
            }
            for item in engine.inventory.list_bins()
        ]
        materials = [
            {
                "material_name": item.material_name,
                "quantity": item.quantity,
                "unit": item.unit,
            }
            for item in engine.inventory.list_material_stock()
        ]
        pending_components = [
            {
                "order_id": item.order_id,
                "batch_id": item.batch_id,
                "component": item.component_type.value,
                "machine_id": item.machine_id,
            }
            for item in engine.pending_component_inspections()
        ]
        pending_final = [
            {
                "order_id": item.order_id,
                "lamp_id": item.lamp_id,
                "variant": item.variant.value,
            }
            for item in engine.pending_final_tests()
        ]
        active_fault_count = sum(bool(getattr(fault, "active", False)) for fault in faults)
        fault_history = tuple(
            {
                "fault_id": entry.fault_id,
                "action": entry.action,
                "actor_id": entry.actor_id,
                "occurred_at": entry.occurred_at.isoformat(),
                "details": dict(entry.details),
            }
            for fault in faults
            for entry in services.fault_manager.list_history(fault.fault_id)
        )
        for lamp in completed_lamps:
            lamp["shipping_information"] = json.loads(
                lamp.pop("shipping_information_json")
            )
        if services.maintenance_controller is None:
            maintenance_snapshot: dict[str, object] = {
                "error": (
                    services.maintenance_error
                    or "Maintenance services are unavailable in this runtime."
                ),
                "summary": {},
                "machines": [],
                "work_orders": [],
                "plans": [],
                "requests": [],
                "technicians": [],
                "history": [],
            }
        else:
            production_states = {
                station.machine_id: engine.machine_state(station.machine_id).value
                for station in engine.configuration.stations
            }
            machine_contexts = {
                str(machine["machine_id"]): {
                    "active_operation": machine["operation"],
                    "active_job": machine["job"],
                    "outstanding_faults": machine["outstanding_faults"],
                    "maintenance_request_id": machine["maintenance_request_id"],
                }
                for machine in machines
            }
            try:
                maintenance_snapshot = (
                    services.maintenance_controller.dashboard_snapshot(
                        production_states,
                        machine_contexts=machine_contexts,
                        simulation_seconds=engine.simulation_time_seconds,
                    )
                )
            except (OSError, RuntimeError, sqlite3.Error, ValueError) as error:
                maintenance_snapshot = {
                    "error": f"Maintenance data is unavailable: {error}",
                    "summary": {},
                    "machines": [],
                    "work_orders": [],
                    "plans": [],
                    "requests": [],
                    "technicians": [],
                    "history": [],
                }
        return {
            "engine_status": engine.status.value,
            "production_state": demo_production["production_state"],
            "demo_production": demo_production,
            "simulation_time": engine.simulation_time_seconds,
            "output_count": engine.actual_output_count(),
            "pacing": {
                "target_lamps_per_hour": engine.pacing.target_lamps_per_hour,
                "release_interval_seconds": engine.pacing.release_interval_seconds,
                "simulation_speed": engine.pacing.simulation_speed,
            },
            "orders": order_rows,
            "machines": machines,
            "bins": bins,
            "materials": materials,
            "pending_component_inspections": pending_components,
            "pending_final_tests": pending_final,
            "component_inspections": component_inspections,
            "final_test_records": final_test_records,
            "rework_records": rework_records,
            "scrap_records": scrap_records,
            "completed_lamps": completed_lamps,
            "genealogy": genealogy,
            "interruptions": interruptions,
            "faults": faults,
            "fault_history": fault_history,
            "active_fault_count": active_fault_count,
            "maintenance": maintenance_snapshot,
        }
