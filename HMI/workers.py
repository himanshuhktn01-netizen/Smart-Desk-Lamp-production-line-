"""Worker-thread ownership for the database, engine, and fault services."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QElapsedTimer, QObject, QThread, QTimer, Signal, Slot

from HMI.demo_production import (
    BasicLampDemoAutomation,
    DEMO_LOGICAL_ORDER_COUNT_KEY,
    DEMO_LOGICAL_ORDER_KEY,
    DEMO_LOGICAL_ORDER_NUMBER_KEY,
    DEMO_ORDER_QUANTITY_KEY,
    DEMO_RUN_KEY,
    DEMO_SOURCE_KEY,
    DEMO_SOURCE_VALUE,
    DEMO_TOTAL_QUANTITY,
    ensure_basic_lamp_demo_demand,
)
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.production.fault_manager import AuthorizationCheck, FaultManager
from lampline.production.runtime_estimate import estimate_production_runtime
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


@dataclass
class RuntimeServices:
    """Services created and accessed only on the HMI worker thread."""

    database: Database
    engine: ProductionEngine
    fault_manager: FaultManager
    demo_automation: BasicLampDemoAutomation | None = None


RuntimeFactory = Callable[[], RuntimeServices]


def create_runtime_services(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    *,
    fault_authorize: AuthorizationCheck | None = None,
    max_component_replacements: int = 2,
) -> RuntimeServices:
    """Construct persistent services; call this only from the worker thread."""

    database = Database(database_path)
    try:
        engine = ProductionEngine(
            database,
            fault_authorize=fault_authorize,
            max_component_replacements=max_component_replacements,
        )
        fault_manager = engine.fault_manager
        demo_automation = BasicLampDemoAutomation(engine)
    except Exception:
        database.close()
        raise
    return RuntimeServices(database, engine, fault_manager, demo_automation)


class HMIWorker(QObject):
    """Own and operate all database-backed services on its QThread."""

    snapshot_ready = Signal(object)
    order_clear_preflight_ready = Signal(object)
    orders_cleared = Signal(int)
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

    @Slot()
    def initialize(self) -> None:
        """Create services and timer after the worker enters its thread."""

        try:
            self._services = self._runtime_factory()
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
        try:
            engine = services.engine
            if action == "inspect_order_clear":
                order_count, blockers = engine.order_clear_status()
                self.order_clear_preflight_ready.emit(
                    {"order_count": order_count, "blockers": blockers}
                )
                return
            if action == "start":
                ensure_basic_lamp_demo_demand(engine)
                engine.start()
            elif action == "stop":
                engine.stop()
            elif action == "force_stop":
                engine.force_stop(*args)
            elif action == "reset":
                engine.reset()
            elif action == "clear_previous_orders":
                self.orders_cleared.emit(engine.clear_previous_orders(*args))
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
            elif action == "quality_decision":
                engine.submit_component_inspection(
                    *args[:2],
                    defect_description=args[2],
                    defect_reason=args[3],
                    repairable=args[4],
                )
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
        if self._services is not None:
            try:
                self._services.database.close()
            except Exception as error:
                self.error_occurred.emit(f"Database close failed: {error}")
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
                if services.demo_automation is not None:
                    services.demo_automation.step()
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"Production update failed: {error}")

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
        demo_order_ids = {
            order.order_id
            for order in orders
            if order.shipping_information.get(DEMO_SOURCE_KEY) == DEMO_SOURCE_VALUE
        }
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
                    ORDER BY inspection_sequence DESC
                    """
                )
            ]
            final_test_records = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT lamp_id, variant, outcome, tested_at, defect_reason
                    FROM final_test_records
                    ORDER BY test_sequence DESC
                    """
                )
            ]
            automatic_quality_decisions = [
                {
                    "event_type": row["event_type"],
                    "timestamp": row["timestamp"],
                    "details": json.loads(row["details_json"]),
                }
                for row in connection.execute(
                    """
                    SELECT event_type, timestamp, details_json
                    FROM factory_events
                    WHERE event_type IN (
                        'quality.component_inspected',
                        'quality.component_repair_completed',
                        'quality.final_test_recorded',
                        'production.final_rework_completed',
                        'production.component_replacement_queued',
                        'production.component_replacement_limit_reached'
                    )
                        AND json_extract(details_json, '$.decision_source') = 'automatic_demo'
                        ORDER BY timestamp DESC
                    """
                )
            ]
            latest_component_inspections = {
                row["component_batch_id"]: dict(row)
                for row in connection.execute(
                    """
                    SELECT inspection.component_batch_id, inspection.result,
                           inspection.defect_description, inspection.defect_reason
                    FROM component_quality_inspections AS inspection
                    JOIN (
                        SELECT component_batch_id, MAX(inspection_sequence) AS latest_sequence
                        FROM component_quality_inspections
                        GROUP BY component_batch_id
                    ) AS latest
                        ON latest.latest_sequence = inspection.inspection_sequence
                    """
                )
            }
            rework_records = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT rework_id, component_batch_id, defect_reason,
                           repair_actions, assigned_to, created_at, repaired_at,
                           completed_at, status
                    FROM rework_records
                    ORDER BY created_at DESC
                    """
                )
            ]
            scrap_records = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT scrap_id, component_batch_id, reason, source, scrapped_at
                    FROM scrap_records
                    ORDER BY scrapped_at DESC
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
                    ORDER BY packages.packaged_at DESC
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
                    ORDER BY interruptions.interrupted_at DESC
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
        demo_runs: dict[str, list[dict[str, object]]] = {}
        for order in order_rows:
            shipping = order["shipping"]
            if (
                not isinstance(shipping, dict)
                or shipping.get(DEMO_SOURCE_KEY) != DEMO_SOURCE_VALUE
            ):
                continue
            run_id = shipping.get(DEMO_RUN_KEY)
            run_key = run_id if isinstance(run_id, str) else "legacy"
            demo_runs.setdefault(run_key, []).append(order)
        active_run_ids = [
            run_id
            for run_id, run_orders in demo_runs.items()
            if any(
                order["status"] not in {"PACKAGED", "SCRAPPED"}
                for order in run_orders
            )
        ]
        current_run_id = (
            active_run_ids[0]
            if active_run_ids
            else next(reversed(demo_runs), None)
        )
        current_run_orders = (
            [] if current_run_id is None else demo_runs[current_run_id]
        )
        current_run_order_ids = {
            order["order_id"] for order in current_run_orders
        }
        current_run_decisions = [
            item
            for item in automatic_quality_decisions
            if item["details"].get("order_id") in current_run_order_ids
        ]
        logical_groups: dict[str, list[dict[str, object]]] = {}
        for index, order in enumerate(current_run_orders, start=1):
            shipping = order["shipping"]
            logical_id = (
                shipping.get(DEMO_LOGICAL_ORDER_KEY)
                if isinstance(shipping, dict)
                else None
            )
            logical_key = logical_id if isinstance(logical_id, str) else str(index)
            logical_groups.setdefault(logical_key, []).append(order)
        logical_orders = []
        for logical_id, unit_orders in logical_groups.items():
            shipping = unit_orders[0]["shipping"]
            shipping = shipping if isinstance(shipping, dict) else {}
            logical_orders.append(
                {
                    "logical_order_id": logical_id,
                    "order_number": shipping.get(
                        DEMO_LOGICAL_ORDER_NUMBER_KEY, len(logical_orders) + 1
                    ),
                    "quantity": shipping.get(DEMO_ORDER_QUANTITY_KEY, len(unit_orders)),
                    "packaged_lamps": sum(
                        order["status"] == "PACKAGED" for order in unit_orders
                    ),
                    "scrapped_lamps": sum(
                        order["status"] == "SCRAPPED" for order in unit_orders
                    ),
                    "remaining_lamps": sum(
                        order["status"] not in {"PACKAGED", "SCRAPPED"}
                        for order in unit_orders
                    ),
                    "statuses": [order["status"] for order in unit_orders],
                }
            )
        first_shipping = (
            current_run_orders[0]["shipping"]
            if current_run_orders
            and isinstance(current_run_orders[0]["shipping"], dict)
            else {}
        )
        total_quantity = int(
            first_shipping.get("demo_total_quantity", len(current_run_orders))
        )
        logical_order_count = int(
            first_shipping.get(
                DEMO_LOGICAL_ORDER_COUNT_KEY,
                len(logical_groups),
            )
        )
        packaged_demo_lamps = sum(
            order["status"] == "PACKAGED" for order in current_run_orders
        )
        demo_summary = {
            "run_id": current_run_id,
            "total_quantity": total_quantity,
            "logical_order_count": logical_order_count,
            "production_order_count": len(current_run_orders),
            "packaged_lamps": packaged_demo_lamps,
            "remaining_quantity": max(0, total_quantity - packaged_demo_lamps),
            "logical_orders": logical_orders,
        }
        runtime_estimate = estimate_production_runtime(
            DEMO_TOTAL_QUANTITY,
            simulation_speed=engine.pacing.simulation_speed,
            configuration=engine.configuration,
            release_interval_seconds=engine.pacing.release_interval_seconds,
            machine_capacities={
                station.machine_id: engine.machine_capacity(station.machine_id)
                for station in engine.configuration.stations
            },
        )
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
                "inspection_details": (
                    f"Cycle {item.total_elapsed_seconds:.1f}s; "
                    + (
                        "initial inspection"
                        if item.batch_id not in latest_component_inspections
                        else "previous result: "
                        + str(latest_component_inspections[item.batch_id]["result"])
                        + "; "
                        + str(
                            latest_component_inspections[item.batch_id][
                                "defect_description"
                            ]
                        )
                        + " "
                        + str(
                            latest_component_inspections[item.batch_id][
                                "defect_reason"
                            ]
                        )
                    )
                ),
            }
            for item in engine.pending_component_inspections()
            if item.order_id not in demo_order_ids
        ]
        pending_final = [
            {
                "order_id": item.order_id,
                "lamp_id": item.lamp_id,
                "variant": item.variant.value,
            }
            for item in engine.pending_final_tests()
            if item.order_id not in demo_order_ids
        ]
        automatic_demo = {
            "enabled": True,
            "run": demo_summary,
            "current_orders": [
                {
                    "order_id": order.order_id,
                    "status": order.status.value,
                    "variant": order.variant.value,
                }
                for order in orders
                if order.order_id in current_run_order_ids
            ],
            "component_inspections": sum(
                item["event_type"] == "quality.component_inspected"
                for item in current_run_decisions
            ),
            "rework_count": sum(
                item["event_type"]
                in {
                    "quality.component_repair_completed",
                    "production.final_rework_completed",
                }
                for item in current_run_decisions
            ),
            "scrap_count": sum(
                item["event_type"] == "quality.component_inspected"
                and (
                    item["details"].get("disposition_type") == "scrap"
                    or item["details"].get("outcome") == "SCRAP_REQUIRED"
                )
                for item in current_run_decisions
            ),
            "automatic_quality_decisions": automatic_quality_decisions,
        }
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
        return {
            "engine_status": engine.status.value,
            "simulation_time": engine.simulation_time_seconds,
            "output_count": engine.actual_output_count(),
            "pacing": {
                "target_lamps_per_hour": engine.pacing.target_lamps_per_hour,
                "release_interval_seconds": engine.pacing.release_interval_seconds,
                "simulation_speed": engine.pacing.simulation_speed,
            },
            "runtime_estimate": {
                "quantity": runtime_estimate.quantity,
                "simulated_duration_seconds": runtime_estimate.simulated_duration_seconds,
                "real_duration_seconds": runtime_estimate.real_duration_seconds,
                "startup_overhead_seconds": runtime_estimate.startup_overhead_seconds,
                "pipeline_overhead_seconds": runtime_estimate.pipeline_overhead_seconds,
                "throughput_interval_seconds": runtime_estimate.throughput_interval_seconds,
                "bottleneck_machine_id": runtime_estimate.bottleneck_machine_id,
            },
            "orders": order_rows,
            "machines": machines,
            "bins": bins,
            "materials": materials,
            "pending_component_inspections": pending_components,
            "pending_final_tests": pending_final,
            "automatic_demo": automatic_demo,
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
        }