"""Shared JSON-serializable snapshot builder for operator HMI and IPC."""

from __future__ import annotations

import json
from typing import Any

from lampline.core.notifications import FactoryNotificationService
from lampline.core.settings import SimulationSettingsStore
from lampline.storage.database import Database


def build_demo_run_snapshot(database: Database) -> dict[str, object] | None:
    """Return persisted run progress, including lamp quantities, for either HMI."""

    with database.read_connection() as connection:
        row = connection.execute(
            """
            SELECT run.*,
                   COALESCE((
                       SELECT SUM(lines.ordered_quantity)
                       FROM mes_customer_orders AS orders
                       JOIN mes_customer_order_lines AS lines
                           ON lines.customer_order_id = orders.customer_order_id
                       WHERE orders.demo_run_id = run.run_id
                           AND orders.demo_order_number IS NOT NULL
                   ), 0)
                   + COALESCE((
                       SELECT COUNT(DISTINCT packages.lamp_id)
                       FROM machine_runtime_jobs AS jobs
                       JOIN packaging_records AS packages
                           ON packages.lamp_id = jobs.subject_id
                       JOIN mes_engine_order_links AS links
                           ON links.engine_order_id = jobs.order_id
                       JOIN mes_customer_orders AS orders
                           ON orders.customer_order_id = links.customer_order_id
                       WHERE jobs.job_type = 'PACKAGING'
                           AND orders.demo_run_id = run.run_id
                           AND orders.demo_order_number IS NULL
                   ), 0)
                   + COALESCE((
                       SELECT SUM(CAST(json_extract(line.value, '$.quantity') AS INTEGER))
                       FROM factory_events AS events,
                            json_each(events.details_json, '$.replacement.lines') AS line
                       WHERE events.event_type = 'mes.demo_order_discarded'
                           AND json_extract(events.details_json, '$.replacement.run_id')
                               = run.run_id
                           AND json_extract(events.details_json, '$.replacement_created') = 0
                   ), 0) AS planned_lamp_quantity
            FROM demo_production_runs AS run
            ORDER BY run.rowid DESC LIMIT 1
            """
        ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["remaining_orders"] = max(10 - int(row["generated_order_count"]), 0)
    result["remaining_lamp_quantity"] = max(
        int(row["planned_lamp_quantity"]) - int(row["packaged_quantity"]),
        0,
    )
    return result


def build_engine_snapshot(database: Database, engine: Any) -> dict[str, object]:
    """Build a JSON-serializable production snapshot from the authoritative engine."""

    orders = engine.list_orders()
    notifications_service = FactoryNotificationService(database)
    notifications = [
        {
            "notification_id": item.notification_id,
            "dedup_key": item.dedup_key,
            "timestamp": item.timestamp.isoformat(),
            "event_type": item.event_type,
            "severity": item.severity.value,
            "message": item.message,
            "machine_id": item.machine_id,
            "order_id": item.order_id,
            "component_id": item.component_id,
            "acknowledged": item.acknowledged,
        }
        for item in notifications_service.list_notifications(limit=100)
    ]
    settings = SimulationSettingsStore(database).get_settings()

    with database.read_connection() as connection:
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
                SELECT inspection_id, component_batch_id AS batch_id, machine_id,
                       inspected_at, result, defect_description, defect_reason,
                       repairable
                FROM component_quality_inspections
                ORDER BY inspection_sequence DESC LIMIT 50
                """
            )
        ]
        measurement_events = connection.execute(
            """
            SELECT details_json FROM factory_events
            WHERE event_type = 'quality.component_inspected'
            ORDER BY timestamp DESC LIMIT 100
            """
        ).fetchall()
        measurements_by_inspection: dict[str, dict[str, object]] = {}
        for event in measurement_events:
            details = json.loads(event["details_json"])
            inspection_id = details.get("inspection_id")
            if isinstance(inspection_id, str):
                measurements_by_inspection[inspection_id] = details
        for inspection in component_inspections:
            details = measurements_by_inspection.get(inspection["inspection_id"], {})
            if details.get("measured_values") is not None:
                inspection["measured_values"] = details["measured_values"]
                inspection["inspection_criteria"] = details.get(
                    "inspection_criteria", {}
                )
        final_test_records = [
            dict(row)
            for row in connection.execute(
                """
                SELECT test_id, lamp_id, variant, outcome, tested_at, defect_reason
                FROM final_test_records
                ORDER BY test_sequence DESC LIMIT 50
                """
            )
        ]
        for record in final_test_records:
            operations = connection.execute(
                """
                SELECT operation_name, passed, measured_values_json, defect_reason
                FROM final_test_operation_records
                WHERE test_id = ? ORDER BY operation_index
                """,
                (record["test_id"],),
            ).fetchall()
            record["operations"] = [
                {
                    "operation_name": operation["operation_name"],
                    "passed": bool(operation["passed"]),
                    "measured_values": json.loads(
                        operation["measured_values_json"]
                    ),
                    "defect_reason": operation["defect_reason"],
                }
                for operation in operations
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
        latest_diagnostic = connection.execute(
            """
            SELECT event_type, details_json FROM factory_events
            WHERE event_type IN (
                'system.coordinator_failed', 'system.coordinator_recovered',
                'system.engine_execution_failed', 'system.engine_recovered'
            )
            ORDER BY rowid DESC LIMIT 1
            """
        ).fetchone()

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
    faults = tuple(engine.fault_manager.list_faults(active_only=False))
    fault_held_machines = {
        fault.machine_id
        for fault in faults
        if fault.active
        and fault.machine_id is not None
        and fault.severity.value in {"CRITICAL", "EMERGENCY"}
    }
    demo_run = build_demo_run_snapshot(database)
    machines: list[dict[str, object]] = []
    for station in engine.configuration.stations:
        jobs = engine.machine_jobs(station.machine_id)
        active_job = next(
            (job for job in jobs if job.status.value == "RUNNING"),
            next(
                (
                    job
                    for job in jobs
                    if job.status.value not in {"COMPLETED", "SCRAPPED", "INTERRUPTED"}
                ),
                None,
            ),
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
                        "completed_operations": list(active_job.completed_operations),
                    }
                ),
            }
        )
    active_job = next(
        (
            machine["job"]
            for machine in machines
            if isinstance(machine["job"], dict)
            and machine["job"].get("status")
            not in {"COMPLETED", "SCRAPPED", "INTERRUPTED"}
        ),
        None,
    )
    active_order = None
    if isinstance(active_job, dict):
        active_order = next(
            (
                item
                for item in order_rows
                if item["order_id"] == str(active_job["order_id"])
            ),
            None,
        )
    if active_order is None:
        active_order = next(
            (
                item
                for item in order_rows
                if item["status"] not in {"PACKAGED", "SCRAPPED", "ABORTED"}
            ),
            None,
        )
    current_order = None
    if active_order is not None:
        order_id = str(active_order["order_id"])
        shipping = active_order["shipping"]
        work_order_id = str(shipping.get("work_order_id", ""))
        with database.read_connection() as connection:
            work_order = (
                connection.execute(
                    """
                    SELECT planned_quantity, actual_completed_quantity, variant
                    FROM mes_work_orders WHERE work_order_id = ?
                    """,
                    (work_order_id,),
                ).fetchone()
                if work_order_id
                else None
            )
        current_order = {
            "engine_order_id": order_id,
            "engine_order_status": str(active_order["status"]),
            "customer_order_id": str(shipping.get("customer_order_id", "")),
            "work_order_id": work_order_id,
            "variant": (
                str(work_order["variant"])
                if work_order is not None
                else str(active_order["variant"])
            ),
            "planned_quantity": (
                int(work_order["planned_quantity"])
                if work_order is not None
                else 1
            ),
            "actual_completed_quantity": (
                int(work_order["actual_completed_quantity"])
                if work_order is not None
                else 0
            ),
        }
    engine_diagnostic = None
    if latest_diagnostic is not None and latest_diagnostic["event_type"].endswith(
        "_failed"
    ):
        diagnostic_details = json.loads(latest_diagnostic["details_json"])
        engine_diagnostic = {
            "source": str(latest_diagnostic["event_type"]),
            "message": str(diagnostic_details.get("message", "Unknown Host failure")),
            "retry_in_seconds": diagnostic_details.get("retry_in_seconds"),
        }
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
    fault_history = [
        {
            "fault_id": entry.fault_id,
            "action": entry.action,
            "actor_id": entry.actor_id,
            "occurred_at": entry.occurred_at.isoformat(),
            "details": dict(entry.details),
        }
        for fault in faults
        for entry in engine.fault_manager.list_history(fault.fault_id)
    ]
    for lamp in completed_lamps:
        lamp["shipping_information"] = json.loads(
            lamp.pop("shipping_information_json")
        )
    return {
        "engine_status": engine.status.value,
        "engine_diagnostic": engine_diagnostic,
        "auto_demo_mode": settings.auto_demo_mode,
        "demo_run": demo_run,
        "current_order": current_order,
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
        "active_fault_count": active_fault_count,
        "fault_history": fault_history,
        "notifications": notifications,
    }
