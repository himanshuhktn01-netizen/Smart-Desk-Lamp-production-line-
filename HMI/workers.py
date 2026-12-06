"""Worker-thread ownership for the database, engine, and fault services."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QElapsedTimer, QObject, QThread, QTimer, Signal, Slot

from HMI.demo_production import BasicLampDemoProduction
from e10.producer import TelemetryProducer
from e10.telemetry import (
    InfluxDBTelemetrySink,
    PersistentTelemetryBuffer,
    TelemetryConfig,
    TelemetryDeliveryWorker,
    TelemetryError,
    TelemetryHealth,
    redact_telemetry_secrets,
)
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.production.fault_manager import AuthorizationCheck, FaultManager
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


@dataclass
class RuntimeServices:
    """Services created and accessed only on the HMI worker thread."""

    database: Database
    engine: ProductionEngine
    fault_manager: FaultManager
    telemetry_producer: TelemetryProducer | None = None
    telemetry_delivery_worker: TelemetryDeliveryWorker | None = None
    telemetry_sample_interval_seconds: float = 5.0
    telemetry_error: str | None = None
    telemetry_health: TelemetryHealth = field(default_factory=TelemetryHealth)
    demo_production: BasicLampDemoProduction | None = None


RuntimeFactory = Callable[[], RuntimeServices]


def create_runtime_services(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    *,
    fault_authorize: AuthorizationCheck | None = None,
) -> RuntimeServices:
    """Construct persistent services; call this only from the worker thread."""

    database = Database(database_path)
    try:
        engine = ProductionEngine(database, fault_authorize=fault_authorize)
        fault_manager = engine.fault_manager
    except Exception:
        database.close()
        raise
    services = RuntimeServices(
        database,
        engine,
        fault_manager,
        demo_production=BasicLampDemoProduction(engine),
    )
    enabled_value = os.environ.get("E10_ENABLED", "false").strip().casefold()
    if enabled_value not in {"true", "false"}:
        services.telemetry_error = "E10_ENABLED must be set to 'true' or 'false'."
    elif enabled_value == "true":
        services.telemetry_health.set_enabled(True)
        buffer: PersistentTelemetryBuffer | None = None
        try:
            config = TelemetryConfig.from_environment()
            buffer = PersistentTelemetryBuffer(config.buffer_path)
            services.telemetry_producer = TelemetryProducer(database, buffer)
            services.telemetry_delivery_worker = TelemetryDeliveryWorker(
                buffer,
                InfluxDBTelemetrySink(config),
                batch_size=config.batch_size,
                retry_interval_seconds=config.retry_interval_seconds,
                health=services.telemetry_health,
            )
            services.telemetry_sample_interval_seconds = (
                config.sample_interval_seconds
            )
        except (OSError, sqlite3.Error, TelemetryError, ValueError) as error:
            services.telemetry_producer = None
            services.telemetry_delivery_worker = None
            message = redact_telemetry_secrets(str(error))
            services.telemetry_error = message
            services.telemetry_health.record_error(message)
            if buffer is not None:
                try:
                    buffer.close()
                except (OSError, sqlite3.Error, TelemetryError) as close_error:
                    services.telemetry_error += (
                        "; telemetry buffer cleanup failed: "
                        + redact_telemetry_secrets(str(close_error))
                    )
    return services


class HMIWorker(QObject):
    """Own and operate all database-backed services on its QThread."""

    snapshot_ready = Signal(object)
    error_occurred = Signal(str)
    operation_completed = Signal(str)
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
        self._next_telemetry_at = 0.0

    @Slot()
    def initialize(self) -> None:
        """Create services and timer after the worker enters its thread."""

        try:
            self._services = self._runtime_factory()
            if self._services.telemetry_error is not None:
                self.error_occurred.emit(
                    f"E10 telemetry is unavailable: {self._services.telemetry_error}"
                )
            if self._services.telemetry_delivery_worker is not None:
                self._services.telemetry_delivery_worker.on_error = (
                    lambda message: self.error_occurred.emit(
                        "E10 telemetry delivery failed; records remain buffered: "
                        + message
                    )
                )
                self._services.telemetry_delivery_worker.start()
            self._timer = QTimer(self)
            self._timer.setInterval(self._interval_ms)
            self._timer.timeout.connect(self._on_tick)
            self._timer.start()
            self._elapsed_timer = QElapsedTimer()
            self._elapsed_timer.start()
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(
                "Unable to initialize production services: "
                + redact_telemetry_secrets(str(error))
            )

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
        try:
            engine = services.engine
            if action == "start":
                if services.demo_production is None:
                    engine.start()
                else:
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
            elif action == "resolve_interruption":
                engine.resolve_interruption(
                    args[0],
                    approved=args[1],
                    operator_id=args[2],
                    inspection_notes=args[3],
                    disposition="resume",
                )
            else:
                raise ValueError(f"Unknown HMI action: {action}")
            self.operation_completed.emit(action)
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(
                f"{action.replace('_', ' ').title()} failed: "
                + redact_telemetry_secrets(str(error))
            )

    @Slot()
    def shutdown(self) -> None:
        """Stop the worker timer and close its database without stopping production."""

        if self._closed:
            self.closed.emit()
            return
        self._closed = True
        if self._timer is not None:
            self._timer.stop()
        if self._services is not None:
            delivery_worker = self._services.telemetry_delivery_worker
            producer = self._services.telemetry_producer
            if delivery_worker is not None:
                try:
                    delivery_worker.stop()
                except TelemetryError as error:
                    self.error_occurred.emit(
                        "E10 telemetry shutdown failed: "
                        + redact_telemetry_secrets(str(error))
                    )
            if producer is not None and (
                delivery_worker is None or not delivery_worker.is_alive
            ):
                try:
                    producer.close()
                except (OSError, sqlite3.Error, TelemetryError) as error:
                    self.error_occurred.emit(
                        "E10 telemetry buffer close failed: "
                        + redact_telemetry_secrets(str(error))
                    )
            try:
                self._services.database.close()
            except Exception as error:
                self.error_occurred.emit(
                    f"Database close failed: {redact_telemetry_secrets(str(error))}"
                )
        self.closed.emit()
        thread = self.thread()
        if isinstance(thread, QThread):
            thread.quit()

    def _on_tick(self) -> None:
        services = self._services
        if services is None:
            return
        try:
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
            self._collect_telemetry_if_due(services)
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(
                f"Production update failed: {redact_telemetry_secrets(str(error))}"
            )

    def _collect_telemetry_if_due(self, services: RuntimeServices) -> None:
        producer = services.telemetry_producer
        if producer is None:
            return
        now = time.monotonic()
        if now < self._next_telemetry_at:
            return
        self._next_telemetry_at = (
            now + services.telemetry_sample_interval_seconds
        )
        try:
            producer.collect(services.engine)
        except (OSError, sqlite3.Error, TelemetryError, ValueError) as error:
            message = redact_telemetry_secrets(str(error))
            services.telemetry_health.record_error(message)
            self.error_occurred.emit(
                "E10 telemetry collection failed; production continues: " + message
            )

    def _publish_snapshot(self) -> None:
        services = self._services
        if services is None:
            return
        try:
            self.snapshot_ready.emit(self._make_snapshot(services))
        except Exception as error:
            self.error_occurred.emit(
                "Unable to read production data: "
                + redact_telemetry_secrets(str(error))
            )

    @staticmethod
    def _make_snapshot(services: RuntimeServices) -> dict[str, object]:
        """Build a value-only view without exposing services to the GUI thread."""

        engine = services.engine
        orders = engine.list_orders()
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
                           interruptions.inspection_notes,
                           (
                               SELECT json_extract(audit.details_json, '$.operator_id')
                               FROM factory_events AS audit
                               WHERE audit.event_type =
                                   'machine.interruption_recovery_approved'
                                 AND json_extract(
                                     audit.details_json, '$.interruption_id'
                                 ) = interruptions.interruption_id
                               ORDER BY audit.timestamp DESC LIMIT 1
                           ) AS recovery_operator_id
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
        recovery_items = [
            {
                "interruption_id": item.interruption_id,
                "job_id": item.job_id,
                "order_id": item.order_id,
                "subject_id": item.subject_id,
                "variant": item.variant.value,
                "job_type": item.job_type.value,
                "machine_id": item.machine_id,
                "machine_name": item.machine_name,
                "operation_index": item.operation_index,
                "operation_name": item.operation_name,
                "operation_elapsed_seconds": item.operation_elapsed_seconds,
                "total_elapsed_seconds": item.total_elapsed_seconds,
                "total_operations": item.total_operations,
                "completed_operations": item.completed_operations,
                "progress_percent": item.progress_percent,
                "interrupted_at": item.interrupted_at.isoformat(),
                "reason": item.reason,
                "material_consumption": [
                    {"material_name": material, "quantity": quantity}
                    for material, quantity in item.material_consumption
                ],
                "component_genealogy": [
                    {"component_type": component, "batch_id": batch_id}
                    for component, batch_id in item.component_genealogy
                ],
            }
            for item in engine.interruption_recovery_items()
        ]
        for lamp in completed_lamps:
            lamp["shipping_information"] = json.loads(
                lamp.pop("shipping_information_json")
            )
        engine_status = engine.status.value
        demo_run = (
            services.demo_production.snapshot()
            if services.demo_production is not None
            else {
                "run_id": None,
                "status": "NOT_STARTED",
                "order_count": 0,
                "completed_order_count": 0,
                "lamp_quantity": 0,
                "completed_lamp_count": 0,
                "orders": [],
            }
        )
        production_state = (
            "COMPLETED"
            if engine_status == EngineStatus.STOPPED.value
            and demo_run.get("status") == "COMPLETED"
            else engine_status
        )
        snapshot = {
            "engine_status": engine_status,
            "production_state": production_state,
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
            "recovery_required": engine.status is EngineStatus.RECOVERY_REQUIRED,
            "recovery_items": recovery_items,
            "faults": faults,
            "fault_history": fault_history,
            "active_fault_count": active_fault_count,
            "demo_run": demo_run,
        }
        pending_count = (
            0
            if services.telemetry_producer is None
            else services.telemetry_producer.buffer.pending_count
        )
        snapshot["e10_health"] = services.telemetry_health.snapshot(pending_count)
        return snapshot