"""Database-record-derived CMMS analytics and machine history read models."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Mapping, Sequence

from CMMS.scheduling import factory_datetime


_ACTIVE_STATUSES = {"OPEN", "IN_PROGRESS", "ON_HOLD"}


def build_maintenance_analytics(
    records: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    simulation_seconds: float,
    upcoming_schedules: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    """Calculate dashboard metrics without blending factory time and UTC."""

    machines = records.get("machines", ())
    names = {
        str(machine["machine_id"]): str(machine.get("name", ""))
        for machine in machines
    }
    work_orders = records.get("work_orders", ())
    preventive = [
        order
        for order in work_orders
        if order.get("work_type") == "PREVENTIVE"
    ]
    scheduled_preventive = [
        order
        for order in preventive
        if _float_or_none(order.get("scheduled_simulation_seconds")) is not None
        and float(order["scheduled_simulation_seconds"]) <= simulation_seconds
        and order.get("status") != "CANCELLED"
    ]
    completed_preventive = [
        order for order in scheduled_preventive if order.get("status") == "COMPLETED"
    ]
    active_preventive = [
        order
        for order in scheduled_preventive
        if order.get("status") in _ACTIVE_STATUSES
    ]
    overdue_by_machine: dict[str, int] = defaultdict(int)
    scheduled_and_completed_by_machine: dict[str, dict[str, int]] = defaultdict(
        lambda: {"scheduled": 0, "completed": 0}
    )
    pm_duration_by_machine: dict[str, list[int]] = defaultdict(list)
    for order in scheduled_preventive:
        machine_id = str(order["machine_id"])
        scheduled_and_completed_by_machine[machine_id]["scheduled"] += 1
        if order.get("status") == "COMPLETED":
            scheduled_and_completed_by_machine[machine_id]["completed"] += 1
        if (
            order.get("status") in _ACTIVE_STATUSES
            and _preventive_status(order, simulation_seconds) == "OVERDUE"
        ):
            overdue_by_machine[machine_id] += 1
        duration = _int_or_none(order.get("actual_duration_minutes"))
        if order.get("status") == "COMPLETED" and duration is not None:
            pm_duration_by_machine[machine_id].append(duration)

    completed_total = len(completed_preventive)
    scheduled_total = len(scheduled_preventive)
    compliance = (
        None
        if scheduled_total == 0
        else completed_total * 100.0 / scheduled_total
    )

    corrective_orders = [
        order
        for order in work_orders
        if order.get("work_type") == "CORRECTIVE"
    ]
    breakdowns_by_machine: dict[str, int] = defaultdict(int)
    corrective_distribution: dict[str, int] = defaultdict(int)
    corrective_statuses: dict[str, int] = defaultdict(int)
    corrective_durations: list[int] = []
    for order in corrective_orders:
        machine_id = str(order["machine_id"])
        corrective_distribution[machine_id] += 1
        corrective_statuses[str(order.get("status", "UNKNOWN"))] += 1
        if order.get("source_fault_id"):
            breakdowns_by_machine[machine_id] += 1
        duration = _int_or_none(order.get("actual_duration_minutes"))
        if order.get("status") == "COMPLETED" and duration is not None:
            corrective_durations.append(duration)

    stock_levels = [
        {
            "part_id": str(part["part_id"]),
            "name": str(part.get("name", "")),
            "on_hand": int(part.get("on_hand", 0)),
            "minimum_stock": int(part.get("minimum_stock", 0)),
            "reserved_quantity": int(part.get("reserved_quantity", 0)),
            "available_quantity": int(part.get("on_hand", 0))
            - int(part.get("reserved_quantity", 0)),
        }
        for part in records.get("spare_parts", ())
    ]
    low_stock_parts = [
        part
        for part in stock_levels
        if part["available_quantity"] <= part["minimum_stock"]
    ]
    order_machine = {
        str(order["work_order_id"]): str(order["machine_id"])
        for order in work_orders
    }
    consumption_by_machine: dict[str, int] = defaultdict(int)
    consumption_by_work_order: dict[str, int] = defaultdict(int)
    for movement in records.get("part_movements", ()):
        if movement.get("movement_type") != "CONSUMPTION":
            continue
        work_order_id = movement.get("work_order_id")
        quantity = abs(int(movement.get("quantity_delta", 0)))
        if not work_order_id:
            continue
        order_id = str(work_order_id)
        consumption_by_work_order[order_id] += quantity
        machine_id = order_machine.get(order_id)
        if machine_id is not None:
            consumption_by_machine[machine_id] += quantity

    work_order_by_id = {
        str(order["work_order_id"]): order for order in work_orders
    }
    technician_orders: dict[str, set[str]] = defaultdict(set)
    active_technician_orders: dict[str, set[str]] = defaultdict(set)
    technician_names = {
        str(tech["technician_id"]): str(tech.get("name", ""))
        for tech in records.get("technicians", ())
    }
    for assignment in records.get("assignments", ()):
        technician_id = str(assignment["technician_id"])
        work_order_id = str(assignment["work_order_id"])
        technician_orders[technician_id].add(work_order_id)
        order = work_order_by_id.get(work_order_id)
        if assignment.get("unassigned_at") is None and order is not None:
            if order.get("status") in _ACTIVE_STATUSES:
                active_technician_orders[technician_id].add(work_order_id)
    technician_performance = []
    for technician in records.get("technicians", ()):
        technician_id = str(technician["technician_id"])
        assigned_ids = technician_orders[technician_id]
        completed_ids = {
            work_order_id
            for work_order_id in assigned_ids
            if work_order_by_id.get(work_order_id, {}).get("status") == "COMPLETED"
        }
        recorded_minutes = sum(
            duration
            for work_order_id in completed_ids
            if (
                duration := _int_or_none(
                    work_order_by_id[work_order_id].get("actual_duration_minutes")
                )
            )
            is not None
        )
        technician_performance.append(
            {
                "technician_id": technician_id,
                "name": technician_names.get(technician_id, ""),
                "assigned_work_orders": len(assigned_ids),
                "completed_work_orders": len(completed_ids),
                "active_workload": len(active_technician_orders[technician_id]),
                "actual_recorded_minutes": recorded_minutes,
            }
        )

    return {
        "definitions": {
            "preventive_compliance": (
                "Completed preventive work orders divided by non-cancelled "
                "preventive work orders scheduled at or before the current "
                "simulated factory time; future schedules and cancelled orders "
                "are excluded."
            ),
            "mttr": (
                "Mean actual_duration_minutes for completed corrective work "
                "orders that have a recorded duration. Duration uses real UTC "
                "start/completion timestamps, not simulated factory time."
            ),
            "time_bases": (
                "Preventive schedule and due status use persisted simulated "
                "factory time in seconds. Maintenance activity, completion and "
                "assignment timestamps use real UTC."
            ),
            "technician_duration": (
                "Each technician receives the full actual duration of a "
                "completed assigned work order; totals may overlap when "
                "multiple technicians share an order."
            ),
        },
        "preventive": {
            "scheduled": scheduled_total,
            "completed": completed_total,
            "open": len(active_preventive),
            "compliance_percent": compliance,
            "upcoming_workload": len(upcoming_schedules),
            "overdue_by_machine": [
                {
                    "machine_id": machine_id,
                    "machine_name": names.get(machine_id, ""),
                    "overdue": overdue_by_machine.get(machine_id, 0),
                }
                for machine_id in sorted(names)
            ],
            "duration_by_machine": [
                {
                    "machine_id": machine_id,
                    "machine_name": names.get(machine_id, ""),
                    "average_minutes": (
                        sum(pm_duration_by_machine[machine_id])
                        / len(pm_duration_by_machine[machine_id])
                        if pm_duration_by_machine[machine_id]
                        else None
                    ),
                    "completed_orders_with_duration": len(
                        pm_duration_by_machine[machine_id]
                    ),
                }
                for machine_id in sorted(names)
            ],
            "scheduled_vs_completed_by_machine": [
                {
                    "machine_id": machine_id,
                    "machine_name": names.get(machine_id, ""),
                    **scheduled_and_completed_by_machine[machine_id],
                }
                for machine_id in sorted(names)
            ],
        },
        "corrective": {
            "breakdowns_by_machine": [
                {
                    "machine_id": machine_id,
                    "machine_name": names.get(machine_id, ""),
                    "breakdowns": breakdowns_by_machine.get(machine_id, 0),
                }
                for machine_id in sorted(names)
            ],
            "work_order_distribution": {
                "preventive": len(preventive),
                "corrective": len(corrective_orders),
            },
            "work_orders_by_status": dict(sorted(corrective_statuses.items())),
            "work_orders_by_machine": [
                {
                    "machine_id": machine_id,
                    "machine_name": names.get(machine_id, ""),
                    "corrective_work_orders": corrective_distribution.get(
                        machine_id, 0
                    ),
                }
                for machine_id in sorted(names)
            ],
            "mttr_minutes": (
                sum(corrective_durations) / len(corrective_durations)
                if corrective_durations
                else None
            ),
            "mttr_sample_size": len(corrective_durations),
        },
        "spare_parts": {
            "stock_levels": stock_levels,
            "low_stock_items": low_stock_parts,
            "consumption_by_machine": [
                {
                    "machine_id": machine_id,
                    "machine_name": names.get(machine_id, ""),
                    "quantity": consumption_by_machine.get(machine_id, 0),
                }
                for machine_id in sorted(names)
            ],
            "consumption_by_work_order": [
                {
                    "work_order_id": work_order_id,
                    "machine_id": order_machine.get(work_order_id, ""),
                    "quantity": quantity,
                }
                for work_order_id, quantity in sorted(consumption_by_work_order.items())
            ],
        },
        "technicians": technician_performance,
    }


def build_machine_history(
    records: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    machine_id: str | None = None,
    work_type: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[dict[str, object], ...]:
    """Join work orders to persisted request, checklist, parts and audit data."""

    machine_names = {
        str(machine["machine_id"]): str(machine.get("name", ""))
        for machine in records.get("machines", ())
    }
    orders = {
        str(order["work_order_id"]): order
        for order in records.get("work_orders", ())
        if machine_id is None or order.get("machine_id") == machine_id
    }
    requests = {
        str(request["request_id"]): request
        for request in records.get("corrective_requests", ())
    }
    engine_requests = {
        str(request["work_order_id"]): request
        for request in records.get("engine_requests", ())
    }
    technicians = {
        str(technician["technician_id"]): str(technician.get("name", ""))
        for technician in records.get("technicians", ())
    }
    assignments: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for assignment in records.get("assignments", ()):
        assignments[str(assignment["work_order_id"])].append(assignment)
    checklists: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for item in records.get("checklist_items", ()):
        checklists[str(item["work_order_id"])].append(item)
    parts_by_id = {
        str(part["part_id"]): str(part.get("name", ""))
        for part in records.get("spare_parts", ())
    }
    consumed: dict[str, list[str]] = defaultdict(list)
    for movement in records.get("part_movements", ()):
        if (
            movement.get("movement_type") == "CONSUMPTION"
            and movement.get("work_order_id") is not None
        ):
            consumed[str(movement["work_order_id"])].append(
                f"{parts_by_id.get(str(movement['part_id']), movement['part_id'])} "
                f"(x{abs(int(movement.get('quantity_delta', 0)))})"
            )

    rows: list[dict[str, object]] = []
    for work_order_id, order in orders.items():
        kind = str(order["work_type"])
        lifecycle_status = str(order["status"])
        if work_type and kind != work_type:
            continue
        if status and lifecycle_status != status:
            continue
        scheduled_seconds = _float_or_none(
            order.get("scheduled_simulation_seconds")
        )
        scheduled_factory_time = (
            None
            if scheduled_seconds is None
            else factory_datetime(scheduled_seconds).isoformat()
        )
        filter_date = (
            None
            if kind == "PREVENTIVE"
            else str(order.get("created_at") or "")
        )
        if kind == "PREVENTIVE" and scheduled_factory_time:
            filter_date = scheduled_factory_time
        if not _date_in_range(filter_date, start_date, end_date):
            continue
        checklist = checklists.get(work_order_id, [])
        completed_checklist = sum(
            item.get("result") == "COMPLETED" for item in checklist
        )
        required_checklist = sum(bool(item.get("is_required")) for item in checklist)
        checklist_detail = "; ".join(
            f"{item.get('description')}: {item.get('result')}"
            + (f" — {item.get('notes')}" if item.get("notes") else "")
            for item in checklist
        )
        assigned_names = sorted(
            {
                technicians.get(str(item["technician_id"]), "")
                for item in assignments.get(work_order_id, [])
            }
        )
        current_technicians = sorted(
            {
                technicians.get(str(item["technician_id"]), "")
                for item in assignments.get(work_order_id, [])
                if item.get("unassigned_at") is None
            }
        )
        corrective = requests.get(str(order.get("request_id")))
        engine_request = engine_requests.get(work_order_id, {})
        rows.append(
            {
                "event_type": "WORK_ORDER",
                "timestamp_utc": order.get("completed_at") or order.get("created_at"),
                "machine_id": order.get("machine_id"),
                "machine_name": machine_names.get(str(order.get("machine_id")), ""),
                "work_type": kind,
                "work_order_id": work_order_id,
                "request_id": order.get("request_id"),
                "status": lifecycle_status,
                "priority": order.get("priority"),
                "source_fault_id": order.get("source_fault_id"),
                "source_event_id": order.get("source_event_id"),
                "maintenance_request_status": engine_request.get("status"),
                "maintenance_request_timeline": " → ".join(
                    str(engine_request[key])
                    for key in (
                        "requested_at",
                        "started_at",
                        "completed_at",
                        "released_at",
                    )
                    if engine_request.get(key)
                ),
                "scheduled_factory_time": scheduled_factory_time,
                "started_at_utc": order.get("started_at"),
                "completed_at_utc": order.get("completed_at"),
                "technicians": ", ".join(name for name in assigned_names if name),
                "current_technicians": ", ".join(
                    name for name in current_technicians if name
                ),
                "checklist_results": (
                    f"{completed_checklist}/{required_checklist} required complete"
                    if checklist
                    else "No checklist items"
                ),
                "checklist_items": tuple(
                    {
                        "description": item.get("description"),
                        "required": bool(item.get("is_required")),
                        "result": item.get("result"),
                        "notes": item.get("notes"),
                        "corrective_action": item.get("corrective_action"),
                        "completed_by": item.get("completed_by"),
                    }
                    for item in checklist
                ),
                "checklist_detail": checklist_detail,
                "spare_parts_consumed": ", ".join(consumed.get(work_order_id, [])),
                "actual_duration_minutes": order.get("actual_duration_minutes"),
                "completion_summary": order.get("completion_summary", ""),
                "inspection_findings": order.get("inspection_findings", ""),
                "maintenance_notes": (
                    order.get("repair_instructions")
                    or order.get("instructions")
                    or order.get("work_description")
                    or ""
                ),
                "signoff_technician_id": order.get("signoff_technician_id"),
                "breakdown_summary": (
                    None if corrective is None else corrective.get("summary")
                ),
                "fault_reference": (
                    order.get("source_fault_id")
                    or order.get("source_event_id")
                    or (None if corrective is None else corrective.get("source_fault_id"))
                ),
                "maintenance_downtime": "Not recorded",
            }
        )

    for request in records.get("corrective_requests", ()):
        if machine_id is not None and request.get("machine_id") != machine_id:
            continue
        if work_type and work_type != "CORRECTIVE":
            continue
        if status and request.get("status") != status:
            continue
        if any(order.get("request_id") == request.get("request_id") for order in orders.values()):
            continue
        if not _date_in_range(
            str(request.get("created_at") or ""), start_date, end_date
        ):
            continue
        rows.append(
            {
                "event_type": "CORRECTIVE_REQUEST",
                "timestamp_utc": request.get("created_at"),
                "machine_id": request.get("machine_id"),
                "machine_name": machine_names.get(str(request.get("machine_id")), ""),
                "work_type": "CORRECTIVE",
                "work_order_id": None,
                "request_id": request.get("request_id"),
                "status": request.get("status"),
                "priority": request.get("priority"),
                "source_fault_id": request.get("source_fault_id"),
                "source_event_id": request.get("source_event_id"),
                "fault_reference": (
                    request.get("source_fault_id") or request.get("source_event_id")
                ),
                "breakdown_summary": request.get("summary"),
                "maintenance_downtime": "Not recorded",
            }
        )

    for event in records.get("history", ()):
        event_machine = event.get("machine_id")
        if machine_id is not None and event_machine != machine_id:
            continue
        event_order_id = event.get("work_order_id")
        linked_order = orders.get(str(event_order_id)) if event_order_id else None
        if event_order_id and linked_order is None:
            continue
        if work_type and linked_order is not None:
            if linked_order.get("work_type") != work_type:
                continue
        if status and event.get("new_status") != status:
            continue
        if not _date_in_range(
            str(event.get("occurred_at") or ""), start_date, end_date
        ):
            continue
        rows.append(
            {
                "event_type": "AUDIT_EVENT",
                "timestamp_utc": event.get("occurred_at"),
                "machine_id": event_machine,
                "machine_name": machine_names.get(str(event_machine), ""),
                "work_type": (
                    None if linked_order is None else linked_order.get("work_type")
                ),
                "work_order_id": event_order_id,
                "request_id": None,
                "status": event.get("new_status"),
                "action": event.get("action"),
                "actor_id": event.get("actor_id"),
                "details": event.get("details_json"),
                "maintenance_downtime": "Not recorded",
            }
        )
    rows.sort(
        key=lambda row: (
            str(row.get("timestamp_utc") or ""),
            str(row.get("work_order_id") or row.get("request_id") or ""),
            str(row.get("event_type") or ""),
        ),
        reverse=True,
    )
    return tuple(rows)


def _preventive_status(
    order: Mapping[str, object], simulation_seconds: float
) -> str:
    scheduled_seconds = _float_or_none(order.get("scheduled_simulation_seconds"))
    planned_minutes = _int_or_none(order.get("planned_duration_minutes"))
    if scheduled_seconds is None or planned_minutes is None:
        return "UPCOMING"
    if simulation_seconds < scheduled_seconds:
        return "UPCOMING"
    if simulation_seconds <= scheduled_seconds + planned_minutes * 60:
        return "DUE"
    return "OVERDUE"


def _date_in_range(
    timestamp: str | None,
    start_date: str | None,
    end_date: str | None,
) -> bool:
    if not start_date and not end_date:
        return True
    if not timestamp:
        return False
    record_date = date.fromisoformat(timestamp[:10])
    first = date.fromisoformat(start_date) if start_date else None
    last = date.fromisoformat(end_date) if end_date else None
    return (first is None or record_date >= first) and (
        last is None or record_date <= last
    )


def _float_or_none(value: object) -> float | None:
    if value is None:
        return None
    return float(value)


def _int_or_none(value: object) -> int | None:
    if value is None:
        return None
    return int(value)
