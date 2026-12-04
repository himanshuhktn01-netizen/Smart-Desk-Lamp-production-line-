"""SQLite operations for CMMS records and atomic audit history."""

from __future__ import annotations

import json
import sqlite3
import uuid

from CMMS.database import MaintenanceDatabase
from CMMS.errors import ConcurrentUpdateError, DuplicateRecordError
from CMMS.models import (
    ChecklistResult,
    CorrectiveMaintenanceRequest,
    HistoryEntityType,
    MaintenanceHistoryRecord,
    MaintenanceWorkOrder,
    MachineMaintenanceRecord,
    PlanStatus,
    PreventiveScheduleStatus,
    PreventiveMaintenancePlan,
    Priority,
    RequestStatus,
    Technician,
    TechnicianAvailability,
    TechnicianAssignment,
    TechnicianStatus,
    WorkOrderChecklistItem,
    WorkOrderStatus,
    WorkOrderType,
    ChecklistTemplate,
    ChecklistTemplateItem,
    MaintenanceExecutionRequest,
    MaintenanceExecutionStatus,
    PartReservationStatus,
    SparePart,
    SparePartMovement,
    SparePartReservation,
)
from CMMS.scheduling import (
    SECONDS_PER_FACTORY_DAY,
    factory_datetime,
    next_scheduled_day,
)


class MaintenanceRepository:
    """Persist maintenance records without opening the production database."""

    def __init__(self, database: MaintenanceDatabase) -> None:
        self.database = database

    def list_machines(self) -> tuple[MachineMaintenanceRecord, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM maintenance_machines ORDER BY machine_id"
            )
            return tuple(_machine(row) for row in rows)

    def dashboard_records(
        self,
        *,
        now: str,
        upcoming_limit: str,
        simulation_seconds: float,
    ) -> tuple[
        tuple[MachineMaintenanceRecord, ...],
        tuple[PreventiveMaintenancePlan, ...],
        tuple[CorrectiveMaintenanceRequest, ...],
        tuple[MaintenanceWorkOrder, ...],
        tuple[Technician, ...],
        tuple[MaintenanceHistoryRecord, ...],
        dict[str, int],
        dict[str, int],
        dict[str, int],
    ]:
        """Read a consistent HMI view using one short-lived connection."""

        with self.database.read_connection() as connection:
            machines = tuple(
                _machine(row)
                for row in connection.execute(
                    "SELECT * FROM maintenance_machines ORDER BY machine_id"
                )
            )
            plans = tuple(
                _plan(row)
                for row in connection.execute(
                    """
                    SELECT * FROM preventive_maintenance_plans
                    ORDER BY created_at DESC, plan_id LIMIT 100
                    """
                )
            )
            requests = tuple(
                _request(row)
                for row in connection.execute(
                    """
                    SELECT * FROM corrective_maintenance_requests
                    ORDER BY created_at DESC, request_id LIMIT 100
                    """
                )
            )
            work_orders = tuple(
                _work_order(row)
                for row in connection.execute(
                    """
                    SELECT * FROM maintenance_work_orders
                    ORDER BY created_at DESC, work_order_id LIMIT 100
                    """
                )
            )
            technicians = tuple(
                _technician(row)
                for row in connection.execute(
                    "SELECT * FROM maintenance_technicians ORDER BY name, technician_id"
                )
            )
            history = tuple(
                _history(row)
                for row in connection.execute(
                    """
                    SELECT * FROM maintenance_activity_history
                    ORDER BY occurred_at DESC, history_id DESC LIMIT 100
                    """
                )
            )
            summary_row = connection.execute(
                """
                SELECT
                    SUM(CASE WHEN status IN ('OPEN', 'IN_PROGRESS', 'ON_HOLD')
                              AND due_at IS NOT NULL
                              AND due_at >= ? AND due_at <= ?
                             AND work_type = 'CORRECTIVE'
                             THEN 1 ELSE 0 END) AS upcoming,
                    SUM(CASE WHEN status IN ('OPEN', 'IN_PROGRESS', 'ON_HOLD')
                              AND due_at IS NOT NULL AND due_at < ?
                              AND work_type = 'CORRECTIVE'
                             THEN 1 ELSE 0 END) AS overdue,
                    SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status IN ('OPEN', 'IN_PROGRESS', 'ON_HOLD')
                             THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN work_type = 'CORRECTIVE'
                              AND status IN ('OPEN', 'IN_PROGRESS', 'ON_HOLD')
                             THEN 1 ELSE 0 END) AS corrective_active,
                    SUM(CASE WHEN work_type = 'CORRECTIVE'
                              AND status = 'COMPLETED'
                             THEN 1 ELSE 0 END) AS corrective_completed
                FROM maintenance_work_orders
                """,
                (now, upcoming_limit, now),
            ).fetchone()
            breakdown_row = connection.execute(
                """
                SELECT COUNT(*) AS active_breakdowns
                FROM corrective_maintenance_requests
                WHERE status IN ('OPEN', 'UNDER_REVIEW')
                """
            ).fetchone()
            preventive_row = connection.execute(
                """
                SELECT
                    SUM(CASE WHEN status IN ('OPEN', 'ON_HOLD')
                              AND scheduled_simulation_seconds > ?
                             THEN 1 ELSE 0 END) AS upcoming,
                    SUM(CASE WHEN status IN ('OPEN', 'ON_HOLD')
                              AND scheduled_simulation_seconds <= ?
                              AND scheduled_simulation_seconds
                                  + planned_duration_minutes * 60 >= ?
                             THEN 1 ELSE 0 END) AS due,
                    SUM(CASE WHEN status IN ('OPEN', 'ON_HOLD')
                              AND scheduled_simulation_seconds
                                  + planned_duration_minutes * 60 < ?
                             THEN 1 ELSE 0 END) AS overdue,
                    SUM(CASE WHEN status = 'IN_PROGRESS'
                             THEN 1 ELSE 0 END) AS in_progress,
                    SUM(CASE WHEN status = 'COMPLETED'
                             THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status = 'CANCELLED'
                             THEN 1 ELSE 0 END) AS cancelled
                FROM maintenance_work_orders
                WHERE work_type = 'PREVENTIVE'
                """,
                (
                    simulation_seconds,
                    simulation_seconds,
                    simulation_seconds,
                    simulation_seconds,
                ),
            ).fetchone()
            plan_counts = {
                row["machine_id"]: int(row["plan_count"])
                for row in connection.execute(
                    """
                    SELECT machine_id, COUNT(*) AS plan_count
                    FROM preventive_maintenance_plans
                    GROUP BY machine_id
                    """
                )
            }
            active_work_order_counts = {
                row["machine_id"]: int(row["work_order_count"])
                for row in connection.execute(
                    """
                    SELECT machine_id, COUNT(*) AS work_order_count
                    FROM maintenance_work_orders
                    WHERE status IN ('OPEN', 'IN_PROGRESS', 'ON_HOLD')
                    GROUP BY machine_id
                    """
                )
            }
            summary = {
                key: int(summary_row[key] or 0)
                for key in (
                    "upcoming",
                    "overdue",
                    "completed",
                    "active",
                    "corrective_active",
                    "corrective_completed",
                )
            }
            summary["active_breakdowns"] = int(
                breakdown_row["active_breakdowns"] or 0
            )
            summary["preventive"] = {
                key: int(preventive_row[key] or 0)
                for key in (
                    "upcoming",
                    "due",
                    "overdue",
                    "in_progress",
                    "completed",
                    "cancelled",
                )
            }
            return (
                machines,
                plans,
                requests,
                work_orders,
                technicians,
                history,
                summary,
                plan_counts,
                active_work_order_counts,
            )

    def analytics_records(self) -> dict[str, tuple[dict[str, object], ...]]:
        """Read the rows needed for dashboard analytics without report history."""

        tables = {
            "machines": "maintenance_machines",
            "work_orders": "maintenance_work_orders",
            "technicians": "maintenance_technicians",
            "assignments": "maintenance_work_order_assignments",
            "spare_parts": "maintenance_spare_parts",
            "part_movements": "maintenance_spare_part_movements",
            "corrective_requests": "corrective_maintenance_requests",
        }
        with self.database.read_connection() as connection:
            return {
                key: tuple(
                    dict(row)
                    for row in connection.execute(
                        f"SELECT * FROM {table} ORDER BY rowid"
                    )
                )
                for key, table in tables.items()
            }

    def reporting_records(self) -> dict[str, tuple[dict[str, object], ...]]:
        """Read complete CMMS records for on-demand history and report output."""

        tables = {
            "machines": "maintenance_machines",
            "plans": "preventive_maintenance_plans",
            "schedule_progress": "maintenance_schedule_progress",
            "corrective_requests": "corrective_maintenance_requests",
            "work_orders": "maintenance_work_orders",
            "technicians": "maintenance_technicians",
            "assignments": "maintenance_work_order_assignments",
            "history": "maintenance_activity_history",
            "checklist_items": "maintenance_work_order_checklist_items",
            "spare_parts": "maintenance_spare_parts",
            "part_compatibility": "maintenance_spare_part_compatibility",
            "part_reservations": "maintenance_spare_part_reservations",
            "part_movements": "maintenance_spare_part_movements",
            "engine_requests": "maintenance_engine_requests",
        }
        with self.database.read_connection() as connection:
            return {
                key: tuple(
                    dict(row)
                    for row in connection.execute(
                        f"SELECT * FROM {table} ORDER BY rowid"
                    )
                )
                for key, table in tables.items()
            }

    def get_machine(self, machine_id: str) -> MachineMaintenanceRecord | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_machines WHERE machine_id = ?",
                (machine_id,),
            ).fetchone()
            return None if row is None else _machine(row)

    def list_plans(self) -> tuple[PreventiveMaintenancePlan, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM preventive_maintenance_plans
                ORDER BY created_at DESC, plan_id
                """
            )
            return tuple(_plan(row) for row in rows)

    def get_plan(self, plan_id: str) -> PreventiveMaintenancePlan | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM preventive_maintenance_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            return None if row is None else _plan(row)

    def get_next_occurrence_day(self, plan_id: str) -> int | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT next_occurrence_day
                FROM maintenance_schedule_progress WHERE plan_id = ?
                """,
                (plan_id,),
            ).fetchone()
            return None if row is None else int(row["next_occurrence_day"])

    def transition_plan(
        self,
        plan: PreventiveMaintenancePlan,
        *,
        expected_status: PlanStatus,
        actor_id: str,
        simulation_seconds: float,
    ) -> PreventiveMaintenancePlan:
        with self.database.transaction() as connection:
            if plan.enabled and plan.status is PlanStatus.ACTIVE:
                _assert_no_duplicate_active_schedule(
                    connection, plan, excluding_plan_id=plan.plan_id
                )
            cursor = connection.execute(
                """
                UPDATE preventive_maintenance_plans
                SET status = ?, updated_at = ?
                WHERE plan_id = ? AND status = ?
                """,
                (
                    plan.status.value,
                    plan.updated_at,
                    plan.plan_id,
                    expected_status.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    "preventive plan changed before its transition was saved"
                )
            if plan.enabled and plan.status is PlanStatus.ACTIVE:
                _ensure_schedule_progress(
                    connection,
                    plan,
                    simulation_seconds=simulation_seconds,
                    updated_at=plan.updated_at,
                )
            else:
                connection.execute(
                    "DELETE FROM maintenance_schedule_progress WHERE plan_id = ?",
                    (plan.plan_id,),
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.PREVENTIVE_PLAN,
                entity_id=plan.plan_id,
                machine_id=plan.machine_id,
                action="status_changed",
                actor_id=actor_id,
                previous_status=expected_status.value,
                new_status=plan.status.value,
                occurred_at=plan.updated_at,
            )
        return plan

    def ensure_schedule_progress(
        self, simulation_seconds: float, *, updated_at: str
    ) -> None:
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT plans.* FROM preventive_maintenance_plans AS plans
                LEFT JOIN maintenance_schedule_progress AS progress
                    ON progress.plan_id = plans.plan_id
                WHERE plans.status = 'ACTIVE' AND plans.enabled = 1
                    AND progress.plan_id IS NULL
                """
            ).fetchall()
            for row in rows:
                plan = _plan(row)
                if plan.estimated_duration_minutes is None:
                    continue
                _ensure_schedule_progress(
                    connection,
                    plan,
                    simulation_seconds=simulation_seconds,
                    updated_at=updated_at,
                )

    def get_configuration(self, key: str) -> str | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT config_value FROM maintenance_configuration
                WHERE config_key = ?
                """,
                (key,),
            ).fetchone()
            return None if row is None else str(row["config_value"])

    def set_configuration(
        self, key: str, value: str, *, actor_id: str, updated_at: str
    ) -> None:
        with self.database.transaction() as connection:
            exists = connection.execute(
                """
                SELECT 1 FROM maintenance_configuration WHERE config_key = ?
                """,
                (key,),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO maintenance_configuration
                    (config_key, config_value, updated_by, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(config_key) DO UPDATE SET
                    config_value = excluded.config_value,
                    updated_by = excluded.updated_by,
                    updated_at = excluded.updated_at
                """,
                (key, value, actor_id, updated_at),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.CONFIGURATION,
                entity_id=key,
                action="updated" if exists else "created",
                actor_id=actor_id,
                occurred_at=updated_at,
            )

    def create_plan(
        self,
        plan: PreventiveMaintenancePlan,
        *,
        actor_id: str,
        next_occurrence_day: int,
    ) -> PreventiveMaintenancePlan:
        with self.database.transaction() as connection:
            if plan.enabled and plan.status is PlanStatus.ACTIVE:
                _assert_no_duplicate_active_schedule(connection, plan)
            connection.execute(
                """
                INSERT INTO preventive_maintenance_plans
                    (plan_id, machine_id, name, description, status,
                     estimated_duration_minutes, created_at, updated_at,
                     schedule_weekday, recurrence_interval_days, enabled,
                     instructions, priority, schedule_time_seconds)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.plan_id,
                    plan.machine_id,
                    plan.name,
                    plan.description,
                    plan.status.value,
                    plan.estimated_duration_minutes,
                    plan.created_at,
                    plan.updated_at,
                    plan.schedule_weekday,
                    plan.recurrence_interval_days,
                    int(plan.enabled),
                    plan.instructions,
                    plan.priority.value,
                    plan.schedule_time_seconds,
                ),
            )
            if plan.enabled and plan.status is PlanStatus.ACTIVE:
                connection.execute(
                    """
                    INSERT INTO maintenance_schedule_progress
                        (plan_id, next_occurrence_day, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (plan.plan_id, next_occurrence_day, plan.created_at),
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.PREVENTIVE_PLAN,
                entity_id=plan.plan_id,
                machine_id=plan.machine_id,
                action="created",
                actor_id=actor_id,
                new_status=plan.status.value,
                details={
                    "name": plan.name,
                    "weekday": plan.schedule_weekday,
                    "recurrence_interval_days": plan.recurrence_interval_days,
                    "duration_minutes": plan.estimated_duration_minutes,
                    "enabled": plan.enabled,
                },
                occurred_at=plan.created_at,
            )
        return plan

    def update_plan(
        self,
        plan: PreventiveMaintenancePlan,
        *,
        expected_updated_at: str,
        next_occurrence_day: int,
        actor_id: str,
    ) -> PreventiveMaintenancePlan:
        with self.database.transaction() as connection:
            if plan.status is PlanStatus.ACTIVE and plan.enabled:
                _assert_no_duplicate_active_schedule(
                    connection, plan, excluding_plan_id=plan.plan_id
                )
            cursor = connection.execute(
                """
                UPDATE preventive_maintenance_plans
                SET name = ?, description = ?, estimated_duration_minutes = ?,
                    schedule_weekday = ?, recurrence_interval_days = ?,
                    enabled = ?, instructions = ?, priority = ?,
                    schedule_time_seconds = ?, updated_at = ?
                WHERE plan_id = ? AND updated_at = ?
                """,
                (
                    plan.name,
                    plan.description,
                    plan.estimated_duration_minutes,
                    plan.schedule_weekday,
                    plan.recurrence_interval_days,
                    int(plan.enabled),
                    plan.instructions,
                    plan.priority.value,
                    plan.schedule_time_seconds,
                    plan.updated_at,
                    plan.plan_id,
                    expected_updated_at,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    "preventive plan changed before its configuration was saved"
                )
            if plan.enabled and plan.status is PlanStatus.ACTIVE:
                connection.execute(
                    """
                    INSERT INTO maintenance_schedule_progress
                        (plan_id, next_occurrence_day, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(plan_id) DO UPDATE SET
                        next_occurrence_day = excluded.next_occurrence_day,
                        updated_at = excluded.updated_at
                    """,
                    (plan.plan_id, next_occurrence_day, plan.updated_at),
                )
            else:
                connection.execute(
                    "DELETE FROM maintenance_schedule_progress WHERE plan_id = ?",
                    (plan.plan_id,),
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.PREVENTIVE_PLAN,
                entity_id=plan.plan_id,
                machine_id=plan.machine_id,
                action="configuration_updated",
                actor_id=actor_id,
                previous_status=expected_updated_at,
                new_status=plan.updated_at,
                details={
                    "weekday": plan.schedule_weekday,
                    "recurrence_interval_days": plan.recurrence_interval_days,
                    "duration_minutes": plan.estimated_duration_minutes,
                    "instructions": plan.instructions,
                    "priority": plan.priority.value,
                    "enabled": plan.enabled,
                },
                occurred_at=plan.updated_at,
            )
        return plan

    def generate_due_preventive_orders(
        self, simulation_seconds: float, *, created_at: str
    ) -> tuple[MaintenanceWorkOrder, ...]:
        """Create due occurrences and advance each persisted cursor atomically."""

        created: list[MaintenanceWorkOrder] = []
        with self.database.transaction() as connection:
            plans = connection.execute(
                """
                SELECT plans.*, progress.next_occurrence_day
                FROM preventive_maintenance_plans AS plans
                JOIN maintenance_schedule_progress AS progress
                    ON progress.plan_id = plans.plan_id
                WHERE plans.status = 'ACTIVE' AND plans.enabled = 1
                ORDER BY plans.machine_id, plans.plan_id
                """
            ).fetchall()
            for row in plans:
                plan = _plan(row)
                occurrence_day = int(row["next_occurrence_day"])
                recurrence = plan.recurrence_interval_days
                while (
                    occurrence_day * SECONDS_PER_FACTORY_DAY
                    + plan.schedule_time_seconds
                    <= simulation_seconds
                ):
                    scheduled_seconds = (
                        occurrence_day * SECONDS_PER_FACTORY_DAY
                        + plan.schedule_time_seconds
                    )
                    occurrence_id = f"{plan.plan_id}:{occurrence_day}"
                    work_order = MaintenanceWorkOrder(
                        work_order_id=f"pm-{uuid.uuid4().hex}",
                        machine_id=plan.machine_id,
                        work_type=WorkOrderType.PREVENTIVE,
                        status=WorkOrderStatus.OPEN,
                        plan_id=plan.plan_id,
                        scheduled_occurrence_id=occurrence_id,
                        due_at=factory_datetime(scheduled_seconds).isoformat(),
                        created_at=created_at,
                        updated_at=created_at,
                        scheduled_simulation_seconds=scheduled_seconds,
                        planned_duration_minutes=plan.estimated_duration_minutes,
                        priority=plan.priority,
                        instructions=plan.instructions,
                        schedule_status=PreventiveScheduleStatus.DUE,
                    )
                    cursor = connection.execute(
                        """
                        INSERT OR IGNORE INTO maintenance_work_orders
                            (work_order_id, machine_id, work_type, status, plan_id,
                             request_id, scheduled_occurrence_id, due_at, started_at,
                             completed_at, created_at, updated_at,
                             scheduled_simulation_seconds, planned_duration_minutes,
                             priority, instructions, schedule_status)
                        VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            work_order.work_order_id,
                            work_order.machine_id,
                            work_order.work_type.value,
                            work_order.status.database_value,
                            work_order.plan_id,
                            work_order.scheduled_occurrence_id,
                            work_order.due_at,
                            work_order.created_at,
                            work_order.updated_at,
                            work_order.scheduled_simulation_seconds,
                            work_order.planned_duration_minutes,
                            work_order.priority.value,
                            work_order.instructions,
                            work_order.schedule_status.value,
                        ),
                    )
                    if cursor.rowcount == 1:
                        self._insert_history(
                            connection,
                            entity_type=HistoryEntityType.WORK_ORDER,
                            entity_id=work_order.work_order_id,
                            machine_id=work_order.machine_id,
                            work_order_id=work_order.work_order_id,
                            action="preventive_work_order_created",
                            actor_id="preventive-scheduler",
                            new_status=work_order.schedule_status.value,
                            details={
                                "plan_id": plan.plan_id,
                                "machine_name": _machine_name(connection, plan.machine_id),
                                "scheduled_at": work_order.due_at,
                                "scheduled_simulation_seconds": scheduled_seconds,
                                "planned_duration_minutes": plan.estimated_duration_minutes,
                                "priority": plan.priority.value,
                                "instructions": plan.instructions,
                            },
                            occurred_at=created_at,
                        )
                        created.append(work_order)
                        _instantiate_checklists(connection, work_order, created_at)
                    occurrence_day += recurrence
                connection.execute(
                    """
                    UPDATE maintenance_schedule_progress
                    SET next_occurrence_day = ?, updated_at = ?
                    WHERE plan_id = ?
                    """,
                    (occurrence_day, created_at, plan.plan_id),
                )
        return tuple(created)

    def get_fault_event_cursor(self, source_key: str) -> tuple[str, str] | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT last_timestamp, last_event_id
                FROM maintenance_fault_event_cursors WHERE source_key = ?
                """,
                (source_key,),
            ).fetchone()
        if row is None or row["last_timestamp"] is None:
            return None
        return str(row["last_timestamp"]), str(row["last_event_id"])

    def process_fault_event(
        self,
        *,
        source_key: str,
        event_id: str,
        event_timestamp: str,
        event_type: str,
        fault_id: str | None,
        machine_id: str | None,
        severity: str | None,
        description: str,
        fault_code: str,
        reason: str,
        fault_timestamp: str | None,
        requires_maintenance: bool,
        priority: Priority | None,
        processed_at: str,
    ) -> bool:
        """Atomically record one source event and, when eligible, its work order."""

        if (
            not source_key.strip()
            or not event_id.strip()
            or not event_type.strip()
            or not processed_at.strip()
        ):
            raise ValueError("source, event, type, and processing time are required")
        eligible = bool(
            requires_maintenance
            and severity in {"Warning", "Critical", "Emergency"}
            and machine_id
            and fault_id
        )
        with self.database.transaction() as connection:
            existing_event = connection.execute(
                """
                SELECT request_id, work_order_id
                FROM maintenance_processed_fault_events
                WHERE source_event_id = ?
                """,
                (event_id,),
            ).fetchone()
            if existing_event is not None:
                _advance_fault_cursor(
                    connection, source_key, event_timestamp, event_id, processed_at
                )
                return False

            request_id: str | None = None
            work_order_id: str | None = None
            created_new = False
            if eligible:
                assert machine_id is not None and severity is not None
                existing_request = connection.execute(
                    """
                    SELECT * FROM corrective_maintenance_requests
                    WHERE source_fault_id = ? OR source_event_id = ?
                    ORDER BY created_at LIMIT 1
                    """,
                    (fault_id, event_id),
                ).fetchone()
                if existing_request is None:
                    request_id = f"request-{uuid.uuid4().hex}"
                    work_order_id = f"work-order-{uuid.uuid4().hex}"
                    request_priority = priority or _priority_for_severity(severity)
                    request_description = description.strip()
                    connection.execute(
                        """
                        INSERT INTO corrective_maintenance_requests
                            (request_id, machine_id, summary, description, priority,
                             status, source_event_id, reported_by, created_at,
                             updated_at, source_fault_id, source_fault_severity,
                             source_fault_code, source_reason, source_timestamp)
                        VALUES (?, ?, ?, ?, ?, 'CONVERTED', ?, 'production-fault-intake',
                                ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            request_id,
                            machine_id,
                            request_description or f"Production fault {fault_id}",
                            request_description,
                            request_priority.value,
                            event_id,
                            processed_at,
                            processed_at,
                            fault_id,
                            severity,
                            fault_code,
                            reason,
                            fault_timestamp or event_timestamp,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO maintenance_work_orders
                            (work_order_id, machine_id, work_type, status, plan_id,
                             request_id, scheduled_occurrence_id, due_at, started_at,
                             completed_at, created_at, updated_at,
                             scheduled_simulation_seconds, planned_duration_minutes,
                             priority, instructions, schedule_status, status_detail,
                             work_description, repair_instructions, inspection_findings,
                             completion_summary, actual_duration_minutes,
                             signoff_technician_id, source_fault_id, source_event_id)
                        VALUES (?, ?, 'CORRECTIVE', 'OPEN', NULL, ?, NULL, NULL, NULL,
                                NULL, ?, ?, NULL, NULL, ?, '', NULL, '', ?, ?, '', '',
                                NULL, NULL, ?, ?)
                        """,
                        (
                            work_order_id,
                            machine_id,
                            request_id,
                            processed_at,
                            processed_at,
                            request_priority.value,
                            request_description,
                            f"Investigate {severity.lower()} fault {fault_code or fault_id}.",
                            fault_id,
                            event_id,
                        ),
                    )
                    self._insert_history(
                        connection,
                        entity_type=HistoryEntityType.CORRECTIVE_REQUEST,
                        entity_id=request_id,
                        machine_id=machine_id,
                        action="created_from_production_fault",
                        actor_id="production-fault-intake",
                        new_status=RequestStatus.CONVERTED.value,
                        details={
                            "fault_id": fault_id,
                            "event_id": event_id,
                            "severity": severity,
                            "fault_code": fault_code,
                            "reason": reason,
                            "source_timestamp": fault_timestamp or event_timestamp,
                            "requires_maintenance": True,
                            "work_order_id": work_order_id,
                        },
                        occurred_at=processed_at,
                    )
                    self._insert_history(
                        connection,
                        entity_type=HistoryEntityType.WORK_ORDER,
                        entity_id=work_order_id,
                        machine_id=machine_id,
                        work_order_id=work_order_id,
                        action="created_from_production_fault",
                        actor_id="production-fault-intake",
                        new_status=WorkOrderStatus.OPEN.value,
                        details={
                            "request_id": request_id,
                            "fault_id": fault_id,
                            "event_id": event_id,
                            "severity": severity,
                        },
                        occurred_at=processed_at,
                    )
                    work_order = MaintenanceWorkOrder(
                        work_order_id=work_order_id,
                        machine_id=machine_id,
                        work_type=WorkOrderType.CORRECTIVE,
                        status=WorkOrderStatus.OPEN,
                        request_id=request_id,
                        created_at=processed_at,
                        updated_at=processed_at,
                        priority=request_priority,
                        work_description=request_description,
                        repair_instructions=(
                            f"Investigate {severity.lower()} fault "
                            f"{fault_code or fault_id}."
                        ),
                        source_fault_id=fault_id,
                        source_event_id=event_id,
                    )
                    _instantiate_checklists(connection, work_order, processed_at)
                    created_new = True
                else:
                    request_id = str(existing_request["request_id"])
                    if (
                        existing_request["source_fault_id"] not in (None, fault_id)
                        or existing_request["machine_id"] != machine_id
                    ):
                        raise DuplicateRecordError(
                            "source fault or event is already linked to another machine"
                        )
                    existing_order = connection.execute(
                        """
                        SELECT work_order_id FROM maintenance_work_orders
                        WHERE request_id = ?
                        """,
                        (request_id,),
                    ).fetchone()
                    if existing_order is None:
                        raise RuntimeError(
                            "processed corrective request has no linked work order"
                        )
                    work_order_id = str(existing_order["work_order_id"])

            if event_type.startswith("fault."):
                connection.execute(
                    """
                    INSERT INTO maintenance_processed_fault_events
                        (source_event_id, source_fault_id, event_type, eligible,
                         request_id, work_order_id, processed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        fault_id,
                        event_type,
                        int(eligible),
                        request_id,
                        work_order_id,
                        processed_at,
                    ),
                )
            _advance_fault_cursor(
                connection, source_key, event_timestamp, event_id, processed_at
            )
        return created_new

    def list_requests(self) -> tuple[CorrectiveMaintenanceRequest, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM corrective_maintenance_requests
                ORDER BY created_at DESC, request_id
                """
            )
            return tuple(_request(row) for row in rows)

    def get_request(self, request_id: str) -> CorrectiveMaintenanceRequest | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM corrective_maintenance_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return None if row is None else _request(row)

    def create_request(
        self,
        request: CorrectiveMaintenanceRequest,
        *,
        actor_id: str,
    ) -> CorrectiveMaintenanceRequest:
        with self.database.transaction() as connection:
            if (
                request.source_event_id is not None
                or request.source_fault_id is not None
            ):
                existing = connection.execute(
                    """
                    SELECT * FROM corrective_maintenance_requests
                    WHERE (? IS NOT NULL AND source_event_id = ?)
                       OR (? IS NOT NULL AND source_fault_id = ?)
                    ORDER BY created_at LIMIT 1
                    """,
                    (
                        request.source_event_id,
                        request.source_event_id,
                        request.source_fault_id,
                        request.source_fault_id,
                    ),
                ).fetchone()
                if existing is not None:
                    existing_record = _request(existing)
                    if (
                        existing_record.machine_id != request.machine_id
                        or (
                            request.source_fault_id is not None
                            and existing_record.source_fault_id != request.source_fault_id
                        )
                    ):
                        from CMMS.errors import DuplicateRecordError

                        raise DuplicateRecordError(
                            "source fault or event is already linked to another request"
                        )
                    return existing_record
            connection.execute(
                """
                INSERT INTO corrective_maintenance_requests
                    (request_id, machine_id, summary, description, priority, status,
                     source_event_id, reported_by, created_at, updated_at,
                     source_fault_id, source_fault_severity, source_fault_code,
                     source_reason, source_timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.request_id,
                    request.machine_id,
                    request.summary,
                    request.description,
                    request.priority.value,
                    request.status.value,
                    request.source_event_id,
                    request.reported_by,
                    request.created_at,
                    request.updated_at,
                    request.source_fault_id,
                    request.source_fault_severity,
                    request.source_fault_code,
                    request.source_reason,
                    request.source_timestamp,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.CORRECTIVE_REQUEST,
                entity_id=request.request_id,
                machine_id=request.machine_id,
                action="created",
                actor_id=actor_id,
                new_status=request.status.value,
                details={"summary": request.summary, "priority": request.priority.value},
                occurred_at=request.created_at,
            )
        return request

    def transition_request(
        self,
        request: CorrectiveMaintenanceRequest,
        *,
        expected_status: RequestStatus,
        actor_id: str,
    ) -> CorrectiveMaintenanceRequest:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE corrective_maintenance_requests
                SET status = ?, updated_at = ?
                WHERE request_id = ? AND status = ?
                """,
                (
                    request.status.value,
                    request.updated_at,
                    request.request_id,
                    expected_status.value,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    "corrective request changed before its transition was saved"
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.CORRECTIVE_REQUEST,
                entity_id=request.request_id,
                machine_id=request.machine_id,
                action="status_changed",
                actor_id=actor_id,
                previous_status=expected_status.value,
                new_status=request.status.value,
                occurred_at=request.updated_at,
            )
        return request

    def list_work_orders(self) -> tuple[MaintenanceWorkOrder, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM maintenance_work_orders
                ORDER BY created_at DESC, work_order_id
                """
            )
            return tuple(_work_order(row) for row in rows)

    def get_work_order(self, work_order_id: str) -> MaintenanceWorkOrder | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            return None if row is None else _work_order(row)

    def get_work_order_by_request(
        self, request_id: str
    ) -> MaintenanceWorkOrder | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_work_orders WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return None if row is None else _work_order(row)

    def get_work_order_by_occurrence(
        self, occurrence_id: str
    ) -> MaintenanceWorkOrder | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM maintenance_work_orders
                WHERE scheduled_occurrence_id = ?
                """,
                (occurrence_id,),
            ).fetchone()
            return None if row is None else _work_order(row)

    def create_engine_request(
        self,
        *,
        request_id: str,
        work_order_id: str,
        machine_id: str,
        requested_at: str,
        actor_id: str,
    ) -> MaintenanceExecutionRequest:
        with self.database.transaction() as connection:
            existing = connection.execute(
                """
                SELECT * FROM maintenance_engine_requests
                WHERE work_order_id = ?
                """,
                (work_order_id,),
            ).fetchone()
            if existing is not None:
                record = _maintenance_engine_request(existing)
                if record.machine_id != machine_id:
                    raise DuplicateRecordError(
                        "work order already has a maintenance request for another machine"
                    )
                if record.status in {
                    MaintenanceExecutionStatus.RELEASED,
                    MaintenanceExecutionStatus.CANCELLED,
                }:
                    raise DuplicateRecordError(
                        "completed maintenance request cannot be reused"
                    )
                return record
            other_request = connection.execute(
                """
                SELECT request_id FROM maintenance_engine_requests
                WHERE machine_id = ? AND status NOT IN ('RELEASED', 'CANCELLED')
                LIMIT 1
                """,
                (machine_id,),
            ).fetchone()
            if other_request is not None:
                raise DuplicateRecordError(
                    f"machine {machine_id} already has an active maintenance request"
                )
            request = MaintenanceExecutionRequest(
                request_id=request_id,
                work_order_id=work_order_id,
                machine_id=machine_id,
                status=MaintenanceExecutionStatus.REQUESTED,
                requested_at=requested_at,
                updated_at=requested_at,
            )
            connection.execute(
                """
                INSERT INTO maintenance_engine_requests
                    (request_id, work_order_id, machine_id, status, requested_at,
                     updated_at, started_at, completed_at, released_at,
                     blocking_reason)
                VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, '')
                """,
                (
                    request.request_id,
                    request.work_order_id,
                    request.machine_id,
                    request.status.value,
                    request.requested_at,
                    request.updated_at,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=work_order_id,
                machine_id=machine_id,
                work_order_id=work_order_id,
                action="maintenance_request_created",
                actor_id=actor_id,
                new_status=request.status.value,
                details={"maintenance_request_id": request.request_id},
                occurred_at=requested_at,
            )
            return request

    def get_engine_request(
        self, request_id: str
    ) -> MaintenanceExecutionRequest | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_engine_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        return None if row is None else _maintenance_engine_request(row)

    def get_engine_request_for_work_order(
        self, work_order_id: str
    ) -> MaintenanceExecutionRequest | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_engine_requests WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
        return None if row is None else _maintenance_engine_request(row)

    def list_engine_requests(
        self, *, active_only: bool = False
    ) -> tuple[MaintenanceExecutionRequest, ...]:
        query = "SELECT * FROM maintenance_engine_requests"
        if active_only:
            query += " WHERE status NOT IN ('RELEASED', 'CANCELLED')"
        query += " ORDER BY requested_at, request_id"
        with self.database.read_connection() as connection:
            rows = connection.execute(query).fetchall()
        return tuple(_maintenance_engine_request(row) for row in rows)

    def update_engine_request(
        self,
        request: MaintenanceExecutionRequest,
        *,
        expected_updated_at: str,
        actor_id: str,
    ) -> MaintenanceExecutionRequest:
        with self.database.transaction() as connection:
            current_row = connection.execute(
                "SELECT * FROM maintenance_engine_requests WHERE request_id = ?",
                (request.request_id,),
            ).fetchone()
            if current_row is None:
                raise ValueError(f"maintenance request not found: {request.request_id}")
            current = _maintenance_engine_request(current_row)
            if current.updated_at != expected_updated_at:
                raise ConcurrentUpdateError(
                    "maintenance request changed before its transition was saved"
                )
            if current.machine_id != request.machine_id or (
                current.work_order_id != request.work_order_id
            ):
                raise ValueError("maintenance request identity cannot be changed")
            if (
                current.status is request.status
                and current.blocking_reason == request.blocking_reason
            ):
                return current
            cursor = connection.execute(
                """
                UPDATE maintenance_engine_requests
                SET status = ?, updated_at = ?, started_at = ?, completed_at = ?,
                    released_at = ?, blocking_reason = ?
                WHERE request_id = ? AND updated_at = ?
                """,
                (
                    request.status.value,
                    request.updated_at,
                    request.started_at,
                    request.completed_at,
                    request.released_at,
                    request.blocking_reason,
                    request.request_id,
                    expected_updated_at,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    "maintenance request changed before its transition was saved"
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=request.work_order_id,
                machine_id=request.machine_id,
                work_order_id=request.work_order_id,
                action=(
                    "maintenance_request_status_changed"
                    if current.status is not request.status
                    else "maintenance_request_restriction_changed"
                ),
                actor_id=actor_id,
                previous_status=current.status.value,
                new_status=request.status.value,
                details={
                    "maintenance_request_id": request.request_id,
                    "blocking_reason": request.blocking_reason,
                },
                occurred_at=request.updated_at,
            )
            return request

    def create_work_order(
        self, work_order: MaintenanceWorkOrder, *, actor_id: str
    ) -> MaintenanceWorkOrder:
        with self.database.transaction() as connection:
            if work_order.request_id is not None:
                existing = connection.execute(
                    "SELECT * FROM maintenance_work_orders WHERE request_id = ?",
                    (work_order.request_id,),
                ).fetchone()
                if existing is not None:
                    existing_order = _work_order(existing)
                    if (
                        existing_order.machine_id != work_order.machine_id
                        or existing_order.work_type is not work_order.work_type
                        or existing_order.plan_id != work_order.plan_id
                        or existing_order.request_id != work_order.request_id
                    ):
                        raise DuplicateRecordError(
                            "request is already linked to a different work order"
                        )
                    return existing_order
            if work_order.scheduled_occurrence_id is not None:
                existing = connection.execute(
                    """
                    SELECT * FROM maintenance_work_orders
                    WHERE scheduled_occurrence_id = ?
                    """,
                    (work_order.scheduled_occurrence_id,),
                ).fetchone()
                if existing is not None:
                    existing_order = _work_order(existing)
                    if (
                        existing_order.machine_id != work_order.machine_id
                        or existing_order.work_type is not work_order.work_type
                        or existing_order.plan_id != work_order.plan_id
                        or existing_order.request_id != work_order.request_id
                    ):
                        raise DuplicateRecordError(
                            "scheduled occurrence is already linked to a different work order"
                        )
                    return existing_order
            if work_order.plan_id is not None:
                plan_row = connection.execute(
                    """
                    SELECT machine_id, status FROM preventive_maintenance_plans
                    WHERE plan_id = ?
                    """,
                    (work_order.plan_id,),
                ).fetchone()
                if plan_row is None:
                    raise ValueError("preventive plan does not exist")
                if plan_row["machine_id"] != work_order.machine_id:
                    raise ValueError("work order machine must match its plan")
                if plan_row["status"] != PlanStatus.ACTIVE.value:
                    raise ValueError(
                        "only active preventive plans can create work orders"
                    )
            if work_order.request_id is not None:
                request_row = connection.execute(
                    """
                    SELECT * FROM corrective_maintenance_requests
                    WHERE request_id = ?
                    """,
                    (work_order.request_id,),
                ).fetchone()
                if request_row is None:
                    raise ValueError("corrective request does not exist")
                request = _request(request_row)
                if request.machine_id != work_order.machine_id:
                    raise ValueError("work order machine must match its request")
                if request.status in {RequestStatus.CONVERTED, RequestStatus.CANCELLED}:
                    raise ValueError(
                        f"cannot create work order from a {request.status.value.lower()} request"
                    )
                connection.execute(
                    """
                    UPDATE corrective_maintenance_requests
                    SET status = ?, updated_at = ?
                    WHERE request_id = ? AND status = ?
                    """,
                    (
                        RequestStatus.CONVERTED.value,
                        work_order.created_at,
                        request.request_id,
                        request.status.value,
                    ),
                )
                self._insert_history(
                    connection,
                    entity_type=HistoryEntityType.CORRECTIVE_REQUEST,
                    entity_id=request.request_id,
                    machine_id=request.machine_id,
                    action="converted_to_work_order",
                    actor_id=actor_id,
                    previous_status=request.status.value,
                    new_status=RequestStatus.CONVERTED.value,
                    details={"work_order_id": work_order.work_order_id},
                    occurred_at=work_order.created_at,
                )
            connection.execute(
                """
                INSERT INTO maintenance_work_orders
                    (work_order_id, machine_id, work_type, status, plan_id, request_id,
                     scheduled_occurrence_id, due_at, started_at, completed_at,
                     created_at, updated_at, scheduled_simulation_seconds,
                     planned_duration_minutes, priority, instructions, schedule_status,
                     status_detail, work_description, repair_instructions,
                     inspection_findings, completion_summary, actual_duration_minutes,
                     signoff_technician_id, source_fault_id, source_event_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?)
                """,
                (
                    work_order.work_order_id,
                    work_order.machine_id,
                    work_order.work_type.value,
                    work_order.status.database_value,
                    work_order.plan_id,
                    work_order.request_id,
                    work_order.scheduled_occurrence_id,
                    work_order.due_at,
                    work_order.started_at,
                    work_order.completed_at,
                    work_order.created_at,
                    work_order.updated_at,
                    work_order.scheduled_simulation_seconds,
                    work_order.planned_duration_minutes,
                    work_order.priority.value,
                    work_order.instructions,
                    (
                        None
                        if work_order.schedule_status is None
                        else work_order.schedule_status.value
                    ),
                    (
                        "WAITING_FOR_PARTS"
                        if work_order.status is WorkOrderStatus.WAITING_FOR_PARTS
                        else ""
                    ),
                    work_order.work_description,
                    work_order.repair_instructions,
                    work_order.inspection_findings,
                    work_order.completion_summary,
                    work_order.actual_duration_minutes,
                    work_order.signoff_technician_id,
                    work_order.source_fault_id,
                    work_order.source_event_id,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=work_order.work_order_id,
                machine_id=work_order.machine_id,
                work_order_id=work_order.work_order_id,
                action="created",
                actor_id=actor_id,
                new_status=                work_order.status.database_value,
                details={
                    "work_type": work_order.work_type.value,
                    "scheduled_occurrence_id": work_order.scheduled_occurrence_id,
                    "scheduled_simulation_seconds": work_order.scheduled_simulation_seconds,
                    "planned_duration_minutes": work_order.planned_duration_minutes,
                    "priority": work_order.priority.value,
                    "source_fault_id": work_order.source_fault_id,
                },
                occurred_at=work_order.created_at,
            )
            _instantiate_checklists(connection, work_order, work_order.created_at)
        return work_order

    def transition_work_order(
        self,
        work_order: MaintenanceWorkOrder,
        *,
        expected_status: WorkOrderStatus,
        actor_id: str,
    ) -> MaintenanceWorkOrder:
        with self.database.transaction() as connection:
            execution_row = connection.execute(
                """
                SELECT * FROM maintenance_engine_requests
                WHERE work_order_id = ?
                """,
                (work_order.work_order_id,),
            ).fetchone()
            execution_request = (
                None
                if execution_row is None
                else _maintenance_engine_request(execution_row)
            )
            if work_order.status is WorkOrderStatus.COMPLETED:
                incomplete = connection.execute(
                    """
                    SELECT COUNT(*) FROM maintenance_work_order_checklist_items
                    WHERE work_order_id = ? AND is_required = 1 AND result = 'PENDING'
                    """,
                    (work_order.work_order_id,),
                ).fetchone()[0]
                if incomplete:
                    raise ValueError(
                        "mandatory checklist items must be completed before sign-off"
                    )
            if (
                (
                    work_order.work_type is WorkOrderType.CORRECTIVE
                    or execution_request is not None
                )
                and work_order.status is WorkOrderStatus.COMPLETED
            ):
                if not work_order.completion_summary.strip():
                    raise ValueError("maintenance work requires a completion summary")
                if work_order.signoff_technician_id is None:
                    raise ValueError("maintenance work requires technician sign-off")
                signoff = connection.execute(
                    """
                    SELECT 1 FROM maintenance_work_order_assignments AS assignments
                    JOIN maintenance_technicians AS technicians
                        ON technicians.technician_id = assignments.technician_id
                    WHERE assignments.work_order_id = ?
                        AND assignments.technician_id = ?
                        AND assignments.unassigned_at IS NULL
                        AND technicians.status = 'ACTIVE'
                    LIMIT 1
                    """,
                    (
                        work_order.work_order_id,
                        work_order.signoff_technician_id,
                    ),
                ).fetchone()
                if signoff is None:
                    raise ValueError(
                        "sign-off technician must be actively assigned to this work order"
                    )
            if (
                execution_request is not None
                and work_order.status is WorkOrderStatus.IN_PROGRESS
                and execution_request.status
                not in {
                    MaintenanceExecutionStatus.READY_FOR_MAINTENANCE,
                    MaintenanceExecutionStatus.BLOCKED_BY_FAULT,
                    MaintenanceExecutionStatus.IN_MAINTENANCE,
                }
            ):
                raise ValueError(
                    "machine must be ready for maintenance before work can start"
                )
            if (
                execution_request is not None
                and work_order.status is WorkOrderStatus.COMPLETED
                and execution_request.status
                is not MaintenanceExecutionStatus.IN_MAINTENANCE
            ):
                raise ValueError(
                    "maintenance must be in progress before it can be completed"
                )
            if (
                execution_request is not None
                and work_order.status is WorkOrderStatus.CANCELLED
                and execution_request.status
                not in {
                    MaintenanceExecutionStatus.CANCELLED,
                    MaintenanceExecutionStatus.RELEASED,
                }
            ):
                raise ValueError(
                    "active engine maintenance requests cannot be cancelled"
                )
            cursor = connection.execute(
                """
                UPDATE maintenance_work_orders
                SET status = ?, status_detail = ?, started_at = ?, completed_at = ?,
                    updated_at = ?, schedule_status = ?, inspection_findings = ?,
                    completion_summary = ?, actual_duration_minutes = ?,
                    signoff_technician_id = ?
                WHERE work_order_id = ? AND status = ?
                """,
                (
                    work_order.status.database_value,
                    (
                        "WAITING_FOR_PARTS"
                        if work_order.status is WorkOrderStatus.WAITING_FOR_PARTS
                        else ""
                    ),
                    work_order.started_at,
                    work_order.completed_at,
                    work_order.updated_at,
                    (
                        None
                        if work_order.schedule_status is None
                        else work_order.schedule_status.value
                    ),
                    work_order.inspection_findings,
                    work_order.completion_summary,
                    work_order.actual_duration_minutes,
                    work_order.signoff_technician_id,
                    work_order.work_order_id,
                    expected_status.database_value,
                ),
            )
            if cursor.rowcount != 1:
                raise ConcurrentUpdateError(
                    "work order changed before its transition was saved"
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=work_order.work_order_id,
                machine_id=work_order.machine_id,
                work_order_id=work_order.work_order_id,
                action="status_changed",
                actor_id=actor_id,
                previous_status=expected_status.value,
                new_status=work_order.status.value,
                details={
                    "schedule_status": (
                        None
                        if work_order.schedule_status is None
                        else work_order.schedule_status.value
                    ),
                    "completion_summary": work_order.completion_summary,
                    "actual_duration_minutes": work_order.actual_duration_minutes,
                    "signoff_technician_id": work_order.signoff_technician_id,
                },
                occurred_at=work_order.updated_at,
            )
            if (
                execution_request is not None
                and work_order.status is WorkOrderStatus.IN_PROGRESS
                and execution_request.status
                is not MaintenanceExecutionStatus.IN_MAINTENANCE
            ):
                updated_request = execution_request.transition_to(
                    MaintenanceExecutionStatus.IN_MAINTENANCE,
                    work_order.updated_at,
                )
                connection.execute(
                    """
                    UPDATE maintenance_engine_requests
                    SET status = ?, updated_at = ?, started_at = ?, blocking_reason = ''
                    WHERE request_id = ?
                    """,
                    (
                        updated_request.status.value,
                        updated_request.updated_at,
                        updated_request.started_at,
                        updated_request.request_id,
                    ),
                )
                self._insert_history(
                    connection,
                    entity_type=HistoryEntityType.WORK_ORDER,
                    entity_id=work_order.work_order_id,
                    machine_id=work_order.machine_id,
                    work_order_id=work_order.work_order_id,
                    action="maintenance_started",
                    actor_id=actor_id,
                    previous_status=execution_request.status.value,
                    new_status=updated_request.status.value,
                    details={"maintenance_request_id": updated_request.request_id},
                    occurred_at=work_order.updated_at,
                )
            elif (
                execution_request is not None
                and work_order.status is WorkOrderStatus.COMPLETED
            ):
                updated_request = execution_request.transition_to(
                    MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE,
                    work_order.updated_at,
                )
                connection.execute(
                    """
                    UPDATE maintenance_engine_requests
                    SET status = ?, updated_at = ?, completed_at = ?
                    WHERE request_id = ?
                    """,
                    (
                        updated_request.status.value,
                        updated_request.updated_at,
                        updated_request.completed_at,
                        updated_request.request_id,
                    ),
                )
                self._insert_history(
                    connection,
                    entity_type=HistoryEntityType.WORK_ORDER,
                    entity_id=work_order.work_order_id,
                    machine_id=work_order.machine_id,
                    work_order_id=work_order.work_order_id,
                    action="maintenance_completed_awaiting_release",
                    actor_id=actor_id,
                    previous_status=execution_request.status.value,
                    new_status=updated_request.status.value,
                    details={"maintenance_request_id": updated_request.request_id},
                    occurred_at=work_order.updated_at,
                )
        return work_order

    def refresh_preventive_statuses(
        self, simulation_seconds: float, *, occurred_at: str
    ) -> int:
        """Persist simulated due/overdue changes and append corresponding history."""

        updated_count = 0
        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT * FROM maintenance_work_orders
                WHERE work_type = 'PREVENTIVE'
                  AND status IN ('OPEN', 'ON_HOLD')
                """
            ).fetchall()
            for row in rows:
                work_order = _work_order(row)
                next_status = work_order.preventive_status(simulation_seconds)
                if work_order.schedule_status is next_status:
                    continue
                connection.execute(
                    """
                    UPDATE maintenance_work_orders
                    SET schedule_status = ?, updated_at = ?
                    WHERE work_order_id = ?
                    """,
                    (next_status.value, occurred_at, work_order.work_order_id),
                )
                self._insert_history(
                    connection,
                    entity_type=HistoryEntityType.WORK_ORDER,
                    entity_id=work_order.work_order_id,
                    machine_id=work_order.machine_id,
                    work_order_id=work_order.work_order_id,
                    action="schedule_status_changed",
                    actor_id="preventive-scheduler",
                    previous_status=(
                        None
                        if work_order.schedule_status is None
                        else work_order.schedule_status.value
                    ),
                    new_status=next_status.value,
                    details={"simulation_seconds": simulation_seconds},
                    occurred_at=occurred_at,
                )
                updated_count += 1
        return updated_count

    def list_technicians(self) -> tuple[Technician, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM maintenance_technicians ORDER BY name, technician_id"
            )
            return tuple(_technician(row) for row in rows)

    def create_technician(
        self, technician: Technician, *, actor_id: str
    ) -> Technician:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO maintenance_technicians
                    (technician_id, name, role, email, status, created_at, updated_at,
                     skills_json, phone, availability)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    technician.technician_id,
                    technician.name,
                    technician.role,
                    technician.email,
                    technician.status.value,
                    technician.created_at,
                    technician.updated_at,
                    json.dumps(technician.skills),
                    technician.phone,
                    technician.availability.value,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.TECHNICIAN,
                entity_id=technician.technician_id,
                action="created",
                actor_id=actor_id,
                new_status=technician.status.value,
                details={"name": technician.name},
                occurred_at=technician.created_at,
            )
        return technician

    def get_technician(self, technician_id: str) -> Technician | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_technicians WHERE technician_id = ?",
                (technician_id,),
            ).fetchone()
        return None if row is None else _technician(row)

    def update_technician(
        self, technician: Technician, *, actor_id: str
    ) -> Technician:
        with self.database.transaction() as connection:
            current = connection.execute(
                "SELECT * FROM maintenance_technicians WHERE technician_id = ?",
                (technician.technician_id,),
            ).fetchone()
            if current is None:
                raise ValueError(f"technician not found: {technician.technician_id}")
            if technician.status is TechnicianStatus.INACTIVE:
                assignment = connection.execute(
                    """
                    SELECT 1 FROM maintenance_work_order_assignments
                    WHERE technician_id = ? AND unassigned_at IS NULL LIMIT 1
                    """,
                    (technician.technician_id,),
                ).fetchone()
                if assignment is not None:
                    raise ValueError(
                        "technicians with active assignments cannot be deactivated"
                    )
            connection.execute(
                """
                UPDATE maintenance_technicians
                SET name = ?, role = ?, email = ?, status = ?, updated_at = ?,
                    skills_json = ?, phone = ?, availability = ?
                WHERE technician_id = ?
                """,
                (
                    technician.name,
                    technician.role,
                    technician.email,
                    technician.status.value,
                    technician.updated_at,
                    json.dumps(technician.skills),
                    technician.phone,
                    technician.availability.value,
                    technician.technician_id,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.TECHNICIAN,
                entity_id=technician.technician_id,
                action="updated",
                actor_id=actor_id,
                previous_status=current["status"],
                new_status=technician.status.value,
                details={
                    "name": technician.name,
                    "skills": list(technician.skills),
                    "availability": technician.availability.value,
                },
                occurred_at=technician.updated_at,
            )
        return technician

    def list_assignments(
        self, work_order_id: str | None = None
    ) -> tuple[TechnicianAssignment, ...]:
        query = """
            SELECT assignments.*, technicians.name AS technician_name
            FROM maintenance_work_order_assignments AS assignments
            JOIN maintenance_technicians AS technicians
                ON technicians.technician_id = assignments.technician_id
        """
        parameters: tuple[object, ...] = ()
        if work_order_id is not None:
            query += " WHERE assignments.work_order_id = ?"
            parameters = (work_order_id,)
        query += " ORDER BY assignments.assigned_at, assignments.assignment_id"
        with self.database.read_connection() as connection:
            rows = connection.execute(query, parameters)
            return tuple(_assignment(row) for row in rows)

    def assign_technician(
        self,
        work_order_id: str,
        technician_id: str,
        *,
        actor_id: str,
        assigned_at: str,
    ) -> TechnicianAssignment:
        with self.database.transaction() as connection:
            active_assignment = connection.execute(
                """
                SELECT assignments.*, technicians.name AS technician_name
                FROM maintenance_work_order_assignments AS assignments
                JOIN maintenance_technicians AS technicians
                    ON technicians.technician_id = assignments.technician_id
                WHERE assignments.work_order_id = ? AND assignments.technician_id = ?
                    AND assignments.unassigned_at IS NULL
                """,
                (work_order_id, technician_id),
            ).fetchone()
            if active_assignment is not None:
                return _assignment(active_assignment)
            order = connection.execute(
                "SELECT machine_id, status FROM maintenance_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            technician = connection.execute(
                "SELECT * FROM maintenance_technicians WHERE technician_id = ?",
                (technician_id,),
            ).fetchone()
            if order is None or technician is None:
                raise ValueError("work order or technician does not exist")
            if order["status"] in {
                WorkOrderStatus.COMPLETED.database_value,
                WorkOrderStatus.CANCELLED.database_value,
            }:
                raise ValueError("completed or cancelled work cannot be assigned")
            if technician["status"] != TechnicianStatus.ACTIVE.value:
                raise ValueError("inactive technicians cannot be assigned")
            if technician["availability"] == TechnicianAvailability.UNAVAILABLE.value:
                raise ValueError("unavailable technicians cannot be assigned")
            other_assignment = connection.execute(
                """
                SELECT 1 FROM maintenance_work_order_assignments
                WHERE technician_id = ? AND unassigned_at IS NULL
                    AND work_order_id != ? LIMIT 1
                """,
                (technician_id, work_order_id),
            ).fetchone()
            if (
                technician["availability"] == TechnicianAvailability.BUSY.value
                and other_assignment is not None
            ):
                raise ValueError("technician is assigned to other active work")
            assignment_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO maintenance_work_order_assignments
                    (assignment_id, work_order_id, technician_id, assigned_by,
                     assigned_at, unassigned_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (
                    assignment_id,
                    work_order_id,
                    technician_id,
                    actor_id,
                    assigned_at,
                ),
            )
            connection.execute(
                """
                UPDATE maintenance_technicians SET availability = 'BUSY', updated_at = ?
                WHERE technician_id = ?
                """,
                (assigned_at, technician_id),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=work_order_id,
                machine_id=order["machine_id"],
                work_order_id=work_order_id,
                action="technician_assigned",
                actor_id=actor_id,
                details={"technician_id": technician_id},
                occurred_at=assigned_at,
            )
            row = connection.execute(
                """
                SELECT assignments.*, technicians.name AS technician_name
                FROM maintenance_work_order_assignments AS assignments
                JOIN maintenance_technicians AS technicians
                    ON technicians.technician_id = assignments.technician_id
                WHERE assignments.assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
            assert row is not None
            return _assignment(row)

    def unassign_technician(
        self,
        work_order_id: str,
        technician_id: str,
        *,
        actor_id: str,
        unassigned_at: str,
    ) -> None:
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT assignment_id FROM maintenance_work_order_assignments
                WHERE work_order_id = ? AND technician_id = ?
                    AND unassigned_at IS NULL
                """,
                (work_order_id, technician_id),
            ).fetchone()
            if row is None:
                raise ValueError("technician is not currently assigned to this work order")
            connection.execute(
                """
                UPDATE maintenance_work_order_assignments
                SET unassigned_at = ? WHERE assignment_id = ?
                """,
                (unassigned_at, row["assignment_id"]),
            )
            still_assigned = connection.execute(
                """
                SELECT 1 FROM maintenance_work_order_assignments
                WHERE technician_id = ? AND unassigned_at IS NULL LIMIT 1
                """,
                (technician_id,),
            ).fetchone()
            if still_assigned is None:
                connection.execute(
                    """
                    UPDATE maintenance_technicians SET availability = 'AVAILABLE',
                        updated_at = ?
                    WHERE technician_id = ? AND availability = 'BUSY'
                    """,
                    (unassigned_at, technician_id),
                )
            order = connection.execute(
                "SELECT machine_id FROM maintenance_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=work_order_id,
                machine_id=None if order is None else order["machine_id"],
                work_order_id=work_order_id,
                action="technician_unassigned",
                actor_id=actor_id,
                details={"technician_id": technician_id},
                occurred_at=unassigned_at,
            )

    def reassign_technician(
        self,
        work_order_id: str,
        previous_technician_id: str,
        next_technician_id: str,
        *,
        actor_id: str,
        reassigned_at: str,
    ) -> TechnicianAssignment:
        with self.database.transaction() as connection:
            order = connection.execute(
                "SELECT machine_id, status FROM maintenance_work_orders "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            previous = connection.execute(
                """
                SELECT assignment_id FROM maintenance_work_order_assignments
                WHERE work_order_id = ? AND technician_id = ?
                    AND unassigned_at IS NULL
                """,
                (work_order_id, previous_technician_id),
            ).fetchone()
            technician = connection.execute(
                "SELECT status, availability FROM maintenance_technicians "
                "WHERE technician_id = ?",
                (next_technician_id,),
            ).fetchone()
            if order is None or previous is None or technician is None:
                raise ValueError("work order or technician assignment does not exist")
            if order["status"] in {
                WorkOrderStatus.COMPLETED.database_value,
                WorkOrderStatus.CANCELLED.database_value,
            }:
                raise ValueError("completed or cancelled work cannot be reassigned")
            if technician["status"] != TechnicianStatus.ACTIVE.value:
                raise ValueError("inactive technicians cannot be assigned")
            if technician["availability"] == TechnicianAvailability.UNAVAILABLE.value:
                raise ValueError("unavailable technicians cannot be assigned")
            other_assignment = connection.execute(
                """
                SELECT 1 FROM maintenance_work_order_assignments
                WHERE technician_id = ? AND unassigned_at IS NULL
                    AND work_order_id != ? LIMIT 1
                """,
                (next_technician_id, work_order_id),
            ).fetchone()
            if (
                technician["availability"] == TechnicianAvailability.BUSY.value
                and other_assignment is not None
            ):
                raise ValueError("technician is assigned to other active work")

            connection.execute(
                """
                UPDATE maintenance_work_order_assignments
                SET unassigned_at = ? WHERE assignment_id = ?
                """,
                (reassigned_at, previous["assignment_id"]),
            )
            previous_still_assigned = connection.execute(
                """
                SELECT 1 FROM maintenance_work_order_assignments
                WHERE technician_id = ? AND unassigned_at IS NULL LIMIT 1
                """,
                (previous_technician_id,),
            ).fetchone()
            if previous_still_assigned is None:
                connection.execute(
                    """
                    UPDATE maintenance_technicians SET availability = 'AVAILABLE',
                        updated_at = ?
                    WHERE technician_id = ? AND availability = 'BUSY'
                    """,
                    (reassigned_at, previous_technician_id),
                )
            assignment_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO maintenance_work_order_assignments
                    (assignment_id, work_order_id, technician_id, assigned_by,
                     assigned_at, unassigned_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (
                    assignment_id,
                    work_order_id,
                    next_technician_id,
                    actor_id,
                    reassigned_at,
                ),
            )
            connection.execute(
                """
                UPDATE maintenance_technicians SET availability = 'BUSY',
                    updated_at = ? WHERE technician_id = ?
                """,
                (reassigned_at, next_technician_id),
            )
            for action, technician_id in (
                ("technician_unassigned", previous_technician_id),
                ("technician_assigned", next_technician_id),
            ):
                self._insert_history(
                    connection,
                    entity_type=HistoryEntityType.WORK_ORDER,
                    entity_id=work_order_id,
                    machine_id=order["machine_id"],
                    work_order_id=work_order_id,
                    action=action,
                    actor_id=actor_id,
                    details={"technician_id": technician_id, "reassignment": True},
                    occurred_at=reassigned_at,
                )
            row = connection.execute(
                """
                SELECT assignments.*, technicians.name AS technician_name
                FROM maintenance_work_order_assignments AS assignments
                JOIN maintenance_technicians AS technicians
                    ON technicians.technician_id = assignments.technician_id
                WHERE assignments.assignment_id = ?
                """,
                (assignment_id,),
            ).fetchone()
            assert row is not None
            return _assignment(row)

    def list_checklist_templates(
        self, work_type: WorkOrderType | None = None
    ) -> tuple[ChecklistTemplate, ...]:
        query = "SELECT * FROM maintenance_checklist_templates WHERE is_active = 1"
        parameters: tuple[object, ...] = ()
        if work_type is not None:
            query += " AND work_type = ?"
            parameters = (work_type.value,)
        query += " ORDER BY name, template_id"
        with self.database.read_connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
            return tuple(_checklist_template(connection, row) for row in rows)

    def create_checklist_template(
        self,
        template: ChecklistTemplate,
        *,
        actor_id: str,
        created_at: str,
    ) -> ChecklistTemplate:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO maintenance_checklist_templates
                    (template_id, name, description, work_type, machine_id,
                     is_active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    template.template_id,
                    template.name,
                    template.description,
                    template.work_type.value,
                    template.machine_id,
                    int(template.is_active),
                    created_at,
                    created_at,
                ),
            )
            for item in template.items:
                connection.execute(
                    """
                    INSERT INTO maintenance_checklist_template_items
                        (template_item_id, template_id, item_order, description,
                         is_required)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        item.template_item_id,
                        template.template_id,
                        item.item_order,
                        item.description,
                        int(item.is_required),
                    ),
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.CONFIGURATION,
                entity_id=f"checklist-template:{template.template_id}",
                action="created",
                actor_id=actor_id,
                details={
                    "name": template.name,
                    "work_type": template.work_type.value,
                    "machine_id": template.machine_id,
                    "item_count": len(template.items),
                },
                occurred_at=created_at,
            )
        return template

    def list_work_order_checklist(
        self, work_order_id: str
    ) -> tuple[WorkOrderChecklistItem, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM maintenance_work_order_checklist_items
                WHERE work_order_id = ? ORDER BY rowid
                """,
                (work_order_id,),
            )
            return tuple(_checklist_item(row) for row in rows)

    def list_recent_checklist_items(
        self, limit: int = 300
    ) -> tuple[WorkOrderChecklistItem, ...]:
        if limit <= 0:
            raise ValueError("checklist item limit must be positive")
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM maintenance_work_order_checklist_items
                ORDER BY updated_at DESC, checklist_item_id LIMIT ?
                """,
                (limit,),
            )
            return tuple(_checklist_item(row) for row in rows)

    def update_work_order_checklist_item(
        self,
        checklist_item_id: str,
        *,
        result: ChecklistResult,
        notes: str,
        corrective_action: str,
        completed_by: str,
        updated_at: str,
    ) -> WorkOrderChecklistItem:
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT items.*, orders.machine_id, orders.status AS work_status
                FROM maintenance_work_order_checklist_items AS items
                JOIN maintenance_work_orders AS orders
                    ON orders.work_order_id = items.work_order_id
                WHERE items.checklist_item_id = ?
                """,
                (checklist_item_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"checklist item not found: {checklist_item_id}")
            if row["work_status"] in {
                WorkOrderStatus.COMPLETED.database_value,
                WorkOrderStatus.CANCELLED.database_value,
            }:
                raise ValueError("checklists cannot be changed after work is closed")
            if result is ChecklistResult.FAILED and (
                not notes.strip() or not corrective_action.strip()
            ):
                raise ValueError(
                    "failed checklist items require notes and a corrective action"
                )
            connection.execute(
                """
                UPDATE maintenance_work_order_checklist_items
                SET result = ?, notes = ?, corrective_action = ?, completed_by = ?,
                    updated_at = ? WHERE checklist_item_id = ?
                """,
                (
                    result.value,
                    notes.strip(),
                    corrective_action.strip(),
                    completed_by,
                    updated_at,
                    checklist_item_id,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=row["work_order_id"],
                machine_id=row["machine_id"],
                work_order_id=row["work_order_id"],
                action="checklist_item_recorded",
                actor_id=completed_by,
                previous_status=row["result"],
                new_status=result.value,
                details={
                    "checklist_item_id": checklist_item_id,
                    "description": row["description"],
                    "notes": notes.strip(),
                    "corrective_action": corrective_action.strip(),
                },
                occurred_at=updated_at,
            )
            updated = connection.execute(
                "SELECT * FROM maintenance_work_order_checklist_items "
                "WHERE checklist_item_id = ?",
                (checklist_item_id,),
            ).fetchone()
            assert updated is not None
            return _checklist_item(updated)

    def create_spare_part(
        self,
        *,
        part_id: str,
        name: str,
        description: str,
        on_hand: int,
        minimum_stock: int,
        compatible_machine_ids: tuple[str, ...],
        actor_id: str,
        occurred_at: str,
    ) -> SparePart:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO maintenance_spare_parts
                    (part_id, name, description, on_hand, minimum_stock,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    part_id,
                    name.strip(),
                    description.strip(),
                    on_hand,
                    minimum_stock,
                    occurred_at,
                    occurred_at,
                ),
            )
            for machine_id in compatible_machine_ids:
                connection.execute(
                    """
                    INSERT INTO maintenance_spare_part_compatibility
                        (part_id, machine_id) VALUES (?, ?)
                    """,
                    (part_id, machine_id),
                )
            if on_hand:
                self._insert_part_movement(
                    connection,
                    part_id=part_id,
                    movement_type="RECEIPT",
                    quantity_delta=on_hand,
                    actor_id=actor_id,
                    notes="Initial stock",
                    occurred_at=occurred_at,
                )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.CONFIGURATION,
                entity_id=f"spare-part:{part_id}",
                action="created",
                actor_id=actor_id,
                details={
                    "name": name.strip(),
                    "on_hand": on_hand,
                    "minimum_stock": minimum_stock,
                },
                occurred_at=occurred_at,
            )
        part = self.get_spare_part(part_id)
        if part is None:
            raise RuntimeError(f"spare part disappeared after creation: {part_id}")
        return part

    def get_spare_part(self, part_id: str) -> SparePart | None:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT parts.*,
                    COALESCE((
                        SELECT SUM(quantity) FROM maintenance_spare_part_reservations
                        WHERE part_id = parts.part_id AND status = 'RESERVED'
                    ), 0) AS reserved_quantity
                FROM maintenance_spare_parts AS parts WHERE part_id = ?
                """,
                (part_id,),
            ).fetchone()
            if row is None:
                return None
            compatible = connection.execute(
                """
                SELECT machine_id FROM maintenance_spare_part_compatibility
                WHERE part_id = ? ORDER BY machine_id
                """,
                (part_id,),
            ).fetchall()
            return _spare_part(row, tuple(item["machine_id"] for item in compatible))

    def list_spare_parts(self) -> tuple[SparePart, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT parts.*,
                    COALESCE((
                        SELECT SUM(quantity) FROM maintenance_spare_part_reservations
                        WHERE part_id = parts.part_id AND status = 'RESERVED'
                    ), 0) AS reserved_quantity
                FROM maintenance_spare_parts AS parts ORDER BY parts.name, parts.part_id
                """
            ).fetchall()
            result = []
            for row in rows:
                compatible = connection.execute(
                    """
                    SELECT machine_id FROM maintenance_spare_part_compatibility
                    WHERE part_id = ? ORDER BY machine_id
                    """,
                    (row["part_id"],),
                ).fetchall()
                result.append(
                    _spare_part(
                        row, tuple(item["machine_id"] for item in compatible)
                    )
                )
            return tuple(result)

    def adjust_spare_part_stock(
        self,
        part_id: str,
        quantity_delta: int,
        *,
        actor_id: str,
        notes: str,
        occurred_at: str,
    ) -> SparePart:
        if isinstance(quantity_delta, bool) or not isinstance(quantity_delta, int) or quantity_delta == 0:
            raise ValueError("stock adjustment must be a non-zero integer")
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT on_hand,
                    COALESCE((
                        SELECT SUM(quantity) FROM maintenance_spare_part_reservations
                        WHERE part_id = ? AND status = 'RESERVED'
                    ), 0) AS reserved_quantity
                FROM maintenance_spare_parts WHERE part_id = ?
                """,
                (part_id, part_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"spare part not found: {part_id}")
            next_quantity = int(row["on_hand"]) + quantity_delta
            if next_quantity < int(row["reserved_quantity"]):
                raise ValueError("stock cannot be reduced below reserved quantity")
            connection.execute(
                "UPDATE maintenance_spare_parts SET on_hand = ?, updated_at = ? "
                "WHERE part_id = ?",
                (next_quantity, occurred_at, part_id),
            )
            self._insert_part_movement(
                connection,
                part_id=part_id,
                movement_type="RECEIPT" if quantity_delta > 0 else "ADJUSTMENT",
                quantity_delta=quantity_delta,
                actor_id=actor_id,
                notes=notes,
                occurred_at=occurred_at,
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.CONFIGURATION,
                entity_id=f"spare-part:{part_id}",
                action="stock_adjusted",
                actor_id=actor_id,
                details={"quantity_delta": quantity_delta, "notes": notes},
                occurred_at=occurred_at,
            )
        part = self.get_spare_part(part_id)
        if part is None:
            raise RuntimeError(f"spare part disappeared after stock adjustment: {part_id}")
        return part

    def reserve_spare_part(
        self,
        work_order_id: str,
        part_id: str,
        quantity: int,
        *,
        actor_id: str,
        occurred_at: str,
    ) -> SparePartReservation:
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("reservation quantity must be a positive integer")
        with self.database.transaction() as connection:
            order = connection.execute(
                "SELECT machine_id, status FROM maintenance_work_orders "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            part = connection.execute(
                "SELECT on_hand FROM maintenance_spare_parts WHERE part_id = ?",
                (part_id,),
            ).fetchone()
            if order is None or part is None:
                raise ValueError("work order or spare part does not exist")
            if order["status"] in {
                WorkOrderStatus.COMPLETED.database_value,
                WorkOrderStatus.CANCELLED.database_value,
            }:
                raise ValueError("closed work orders cannot reserve spare parts")
            compatibility_count = connection.execute(
                "SELECT COUNT(*) FROM maintenance_spare_part_compatibility "
                "WHERE part_id = ?",
                (part_id,),
            ).fetchone()[0]
            if compatibility_count and connection.execute(
                """
                SELECT 1 FROM maintenance_spare_part_compatibility
                WHERE part_id = ? AND machine_id = ?
                """,
                (part_id, order["machine_id"]),
            ).fetchone() is None:
                raise ValueError("spare part is not compatible with this machine")
            existing = connection.execute(
                """
                SELECT * FROM maintenance_spare_part_reservations
                WHERE work_order_id = ? AND part_id = ? AND status = 'RESERVED'
                """,
                (work_order_id, part_id),
            ).fetchone()
            if existing is not None:
                if int(existing["quantity"]) != quantity:
                    raise DuplicateRecordError(
                        "an active reservation already exists with a different quantity"
                    )
                return _part_reservation(existing)
            reserved = connection.execute(
                """
                SELECT COALESCE(SUM(quantity), 0) AS quantity
                FROM maintenance_spare_part_reservations
                WHERE part_id = ? AND status = 'RESERVED'
                """,
                (part_id,),
            ).fetchone()["quantity"]
            if int(part["on_hand"]) - int(reserved) < quantity:
                raise ValueError("insufficient available spare-part stock")
            reservation_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO maintenance_spare_part_reservations
                    (reservation_id, work_order_id, part_id, quantity, status,
                     reserved_by, reserved_at, updated_at)
                VALUES (?, ?, ?, ?, 'RESERVED', ?, ?, ?)
                """,
                (
                    reservation_id,
                    work_order_id,
                    part_id,
                    quantity,
                    actor_id,
                    occurred_at,
                    occurred_at,
                ),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=work_order_id,
                work_order_id=work_order_id,
                action="spare_part_reserved",
                actor_id=actor_id,
                details={
                    "reservation_id": reservation_id,
                    "part_id": part_id,
                    "quantity": quantity,
                },
                occurred_at=occurred_at,
            )
            row = connection.execute(
                "SELECT * FROM maintenance_spare_part_reservations "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            assert row is not None
            return _part_reservation(row)

    def consume_spare_part(
        self,
        reservation_id: str,
        *,
        actor_id: str,
        notes: str,
        occurred_at: str,
    ) -> SparePartReservation:
        with self.database.transaction() as connection:
            reservation = connection.execute(
                "SELECT * FROM maintenance_spare_part_reservations "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if reservation is None:
                raise ValueError(f"spare-part reservation not found: {reservation_id}")
            if reservation["status"] != PartReservationStatus.RESERVED.value:
                raise ValueError("only an active reservation can be consumed")
            connection.execute(
                """
                UPDATE maintenance_spare_parts SET on_hand = on_hand - ?, updated_at = ?
                WHERE part_id = ? AND on_hand >= ?
                """,
                (
                    reservation["quantity"],
                    occurred_at,
                    reservation["part_id"],
                    reservation["quantity"],
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise ValueError("insufficient spare-part stock for consumption")
            connection.execute(
                """
                UPDATE maintenance_spare_part_reservations
                SET status = 'CONSUMED', updated_at = ?
                WHERE reservation_id = ? AND status = 'RESERVED'
                """,
                (occurred_at, reservation_id),
            )
            self._insert_part_movement(
                connection,
                part_id=reservation["part_id"],
                work_order_id=reservation["work_order_id"],
                reservation_id=reservation_id,
                movement_type="CONSUMPTION",
                quantity_delta=-int(reservation["quantity"]),
                actor_id=actor_id,
                notes=notes,
                occurred_at=occurred_at,
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=reservation["work_order_id"],
                work_order_id=reservation["work_order_id"],
                action="spare_part_consumed",
                actor_id=actor_id,
                details={
                    "reservation_id": reservation_id,
                    "part_id": reservation["part_id"],
                    "quantity": int(reservation["quantity"]),
                    "notes": notes,
                },
                occurred_at=occurred_at,
            )
            row = connection.execute(
                "SELECT * FROM maintenance_spare_part_reservations "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            assert row is not None
            return _part_reservation(row)

    def release_spare_part_reservation(
        self,
        reservation_id: str,
        *,
        actor_id: str,
        occurred_at: str,
    ) -> SparePartReservation:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_spare_part_reservations "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"spare-part reservation not found: {reservation_id}")
            if row["status"] != PartReservationStatus.RESERVED.value:
                return _part_reservation(row)
            connection.execute(
                """
                UPDATE maintenance_spare_part_reservations
                SET status = 'RELEASED', updated_at = ?
                WHERE reservation_id = ?
                """,
                (occurred_at, reservation_id),
            )
            self._insert_history(
                connection,
                entity_type=HistoryEntityType.WORK_ORDER,
                entity_id=row["work_order_id"],
                work_order_id=row["work_order_id"],
                action="spare_part_reservation_released",
                actor_id=actor_id,
                details={
                    "reservation_id": reservation_id,
                    "part_id": row["part_id"],
                    "quantity": int(row["quantity"]),
                },
                occurred_at=occurred_at,
            )
            updated = connection.execute(
                "SELECT * FROM maintenance_spare_part_reservations "
                "WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            assert updated is not None
            return _part_reservation(updated)

    def list_part_reservations(
        self, work_order_id: str | None = None
    ) -> tuple[SparePartReservation, ...]:
        query = "SELECT * FROM maintenance_spare_part_reservations"
        parameters: tuple[object, ...] = ()
        if work_order_id is not None:
            query += " WHERE work_order_id = ?"
            parameters = (work_order_id,)
        query += " ORDER BY reserved_at, reservation_id"
        with self.database.read_connection() as connection:
            rows = connection.execute(query, parameters)
            return tuple(_part_reservation(row) for row in rows)

    def list_part_movements(
        self, limit: int = 200
    ) -> tuple[SparePartMovement, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM maintenance_spare_part_movements
                ORDER BY occurred_at DESC, movement_id DESC LIMIT ?
                """,
                (limit,),
            )
            return tuple(_part_movement(row) for row in rows)

    @staticmethod
    def _insert_part_movement(
        connection: sqlite3.Connection,
        *,
        part_id: str,
        movement_type: str,
        quantity_delta: int,
        actor_id: str,
        notes: str,
        occurred_at: str,
        work_order_id: str | None = None,
        reservation_id: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO maintenance_spare_part_movements
                (movement_id, part_id, work_order_id, reservation_id, movement_type,
                 quantity_delta, actor_id, notes, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                part_id,
                work_order_id,
                reservation_id,
                movement_type,
                quantity_delta,
                actor_id,
                notes,
                occurred_at,
            ),
        )

    def list_history(self, limit: int = 200) -> tuple[MaintenanceHistoryRecord, ...]:
        if limit <= 0:
            raise ValueError("history limit must be positive")
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM maintenance_activity_history
                ORDER BY occurred_at DESC, history_id DESC LIMIT ?
                """,
                (limit,),
            )
            return tuple(_history(row) for row in rows)

    @staticmethod
    def _insert_history(
        connection: sqlite3.Connection,
        *,
        entity_type: HistoryEntityType,
        entity_id: str,
        action: str,
        actor_id: str,
        occurred_at: str,
        machine_id: str | None = None,
        work_order_id: str | None = None,
        previous_status: str | None = None,
        new_status: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO maintenance_activity_history
                (history_id, entity_type, entity_id, machine_id, work_order_id,
                 action, actor_id, previous_status, new_status, details_json,
                 occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid.uuid4().hex,
                entity_type.value,
                entity_id,
                machine_id,
                work_order_id,
                action,
                actor_id,
                previous_status,
                new_status,
                json.dumps(details or {}, sort_keys=True),
                occurred_at,
            ),
        )


def _assert_no_duplicate_active_schedule(
        connection: sqlite3.Connection,
        plan: PreventiveMaintenancePlan,
        *,
        excluding_plan_id: str | None = None,
) -> None:
        query = """
            SELECT plan_id
            FROM preventive_maintenance_plans
            WHERE machine_id = ? AND schedule_weekday = ?
                AND recurrence_interval_days = ? AND schedule_time_seconds = ?
                AND status = 'ACTIVE' AND enabled = 1
        """
        parameters: tuple[object, ...] = (
            plan.machine_id,
            plan.schedule_weekday,
            plan.recurrence_interval_days,
            plan.schedule_time_seconds,
        )
        if excluding_plan_id is not None:
            query += " AND plan_id != ?"
            parameters += (excluding_plan_id,)
        if connection.execute(query, parameters).fetchone() is not None:
            raise DuplicateRecordError(
                "an active schedule already exists for this machine"
            )


def _machine(row: sqlite3.Row) -> MachineMaintenanceRecord:
    return MachineMaintenanceRecord(
        machine_id=row["machine_id"],
        name=row["name"],
        description=row["description"],
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _plan(row: sqlite3.Row) -> PreventiveMaintenancePlan:
    return PreventiveMaintenancePlan(
        plan_id=row["plan_id"],
        machine_id=row["machine_id"],
        name=row["name"],
        description=row["description"],
        status=PlanStatus(row["status"]),
        estimated_duration_minutes=row["estimated_duration_minutes"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        schedule_weekday=row["schedule_weekday"],
        recurrence_interval_days=row["recurrence_interval_days"],
        enabled=bool(row["enabled"]),
        instructions=row["instructions"],
        priority=Priority(row["priority"]),
        schedule_time_seconds=row["schedule_time_seconds"],
    )


def _request(row: sqlite3.Row) -> CorrectiveMaintenanceRequest:
    return CorrectiveMaintenanceRequest(
        request_id=row["request_id"],
        machine_id=row["machine_id"],
        summary=row["summary"],
        description=row["description"],
        priority=Priority(row["priority"]),
        status=RequestStatus(row["status"]),
        source_event_id=row["source_event_id"],
        reported_by=row["reported_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        source_fault_id=row["source_fault_id"],
        source_fault_severity=row["source_fault_severity"],
        source_fault_code=row["source_fault_code"],
        source_reason=row["source_reason"],
        source_timestamp=row["source_timestamp"],
    )


def _work_order(row: sqlite3.Row) -> MaintenanceWorkOrder:
    stored_status = row["status"]
    if stored_status == WorkOrderStatus.ON_HOLD.value and row["status_detail"] == "WAITING_FOR_PARTS":
        status = WorkOrderStatus.WAITING_FOR_PARTS
    else:
        status = WorkOrderStatus(stored_status)
    return MaintenanceWorkOrder(
        work_order_id=row["work_order_id"],
        machine_id=row["machine_id"],
        work_type=WorkOrderType(row["work_type"]),
        status=status,
        plan_id=row["plan_id"],
        request_id=row["request_id"],
        scheduled_occurrence_id=row["scheduled_occurrence_id"],
        due_at=row["due_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        scheduled_simulation_seconds=row["scheduled_simulation_seconds"],
        planned_duration_minutes=row["planned_duration_minutes"],
        priority=Priority(row["priority"]),
        instructions=row["instructions"],
        schedule_status=(
            None
            if row["schedule_status"] is None
            else PreventiveScheduleStatus(row["schedule_status"])
        ),
        work_description=row["work_description"],
        repair_instructions=row["repair_instructions"],
        inspection_findings=row["inspection_findings"],
        completion_summary=row["completion_summary"],
        actual_duration_minutes=row["actual_duration_minutes"],
        signoff_technician_id=row["signoff_technician_id"],
        source_fault_id=row["source_fault_id"],
        source_event_id=row["source_event_id"],
    )


def _maintenance_engine_request(
    row: sqlite3.Row,
) -> MaintenanceExecutionRequest:
    return MaintenanceExecutionRequest(
        request_id=row["request_id"],
        work_order_id=row["work_order_id"],
        machine_id=row["machine_id"],
        status=MaintenanceExecutionStatus(row["status"]),
        requested_at=row["requested_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        released_at=row["released_at"],
        blocking_reason=row["blocking_reason"],
    )


def _ensure_schedule_progress(
    connection: sqlite3.Connection,
    plan: PreventiveMaintenancePlan,
    *,
    simulation_seconds: float,
    updated_at: str,
) -> None:
    next_day = next_scheduled_day(
        simulation_seconds=simulation_seconds,
        weekday=plan.schedule_weekday,
        recurrence_interval_days=plan.recurrence_interval_days,
    )
    connection.execute(
        """
        INSERT INTO maintenance_schedule_progress
            (plan_id, next_occurrence_day, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(plan_id) DO NOTHING
        """,
        (plan.plan_id, next_day, updated_at),
    )


def _machine_name(connection: sqlite3.Connection, machine_id: str) -> str:
    row = connection.execute(
        "SELECT name FROM maintenance_machines WHERE machine_id = ?",
        (machine_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"machine is not registered: {machine_id}")
    return str(row["name"])


def _technician(row: sqlite3.Row) -> Technician:
    return Technician(
        technician_id=row["technician_id"],
        name=row["name"],
        role=row["role"],
        email=row["email"],
        status=TechnicianStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        skills=tuple(json.loads(row["skills_json"])),
        phone=row["phone"],
        availability=TechnicianAvailability(row["availability"]),
    )


def _history(row: sqlite3.Row) -> MaintenanceHistoryRecord:
    return MaintenanceHistoryRecord(
        history_id=row["history_id"],
        entity_type=HistoryEntityType(row["entity_type"]),
        entity_id=row["entity_id"],
        machine_id=row["machine_id"],
        work_order_id=row["work_order_id"],
        action=row["action"],
        actor_id=row["actor_id"],
        previous_status=row["previous_status"],
        new_status=row["new_status"],
        details=json.loads(row["details_json"]),
        occurred_at=row["occurred_at"],
    )


def _assignment(row: sqlite3.Row) -> TechnicianAssignment:
    return TechnicianAssignment(
        assignment_id=row["assignment_id"],
        work_order_id=row["work_order_id"],
        technician_id=row["technician_id"],
        technician_name=row["technician_name"],
        assigned_by=row["assigned_by"],
        assigned_at=row["assigned_at"],
        unassigned_at=row["unassigned_at"],
    )


def _checklist_template(
    connection: sqlite3.Connection, row: sqlite3.Row
) -> ChecklistTemplate:
    items = connection.execute(
        """
        SELECT * FROM maintenance_checklist_template_items
        WHERE template_id = ? ORDER BY item_order, template_item_id
        """,
        (row["template_id"],),
    ).fetchall()
    return ChecklistTemplate(
        template_id=row["template_id"],
        name=row["name"],
        description=row["description"],
        work_type=WorkOrderType(row["work_type"]),
        machine_id=row["machine_id"],
        is_active=bool(row["is_active"]),
        items=tuple(
            ChecklistTemplateItem(
                template_item_id=item["template_item_id"],
                item_order=int(item["item_order"]),
                description=item["description"],
                is_required=bool(item["is_required"]),
            )
            for item in items
        ),
    )


def _checklist_item(row: sqlite3.Row) -> WorkOrderChecklistItem:
    return WorkOrderChecklistItem(
        checklist_item_id=row["checklist_item_id"],
        work_order_id=row["work_order_id"],
        template_item_id=row["template_item_id"],
        description=row["description"],
        is_required=bool(row["is_required"]),
        result=ChecklistResult(row["result"]),
        notes=row["notes"],
        corrective_action=row["corrective_action"],
        completed_by=row["completed_by"],
        updated_at=row["updated_at"],
    )


def _spare_part(
    row: sqlite3.Row, compatible_machine_ids: tuple[str, ...]
) -> SparePart:
    return SparePart(
        part_id=row["part_id"],
        name=row["name"],
        description=row["description"],
        on_hand=int(row["on_hand"]),
        minimum_stock=int(row["minimum_stock"]),
        reserved_quantity=int(row["reserved_quantity"]),
        compatible_machine_ids=compatible_machine_ids,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _part_reservation(row: sqlite3.Row) -> SparePartReservation:
    return SparePartReservation(
        reservation_id=row["reservation_id"],
        work_order_id=row["work_order_id"],
        part_id=row["part_id"],
        quantity=int(row["quantity"]),
        status=PartReservationStatus(row["status"]),
        reserved_by=row["reserved_by"],
        reserved_at=row["reserved_at"],
        updated_at=row["updated_at"],
    )


def _part_movement(row: sqlite3.Row) -> SparePartMovement:
    return SparePartMovement(
        movement_id=row["movement_id"],
        part_id=row["part_id"],
        work_order_id=row["work_order_id"],
        reservation_id=row["reservation_id"],
        movement_type=row["movement_type"],
        quantity_delta=int(row["quantity_delta"]),
        actor_id=row["actor_id"],
        notes=row["notes"],
        occurred_at=row["occurred_at"],
    )


def _priority_for_severity(severity: str) -> Priority:
    return {
        "Warning": Priority.MEDIUM,
        "Critical": Priority.HIGH,
        "Emergency": Priority.CRITICAL,
    }[severity]


def _advance_fault_cursor(
    connection: sqlite3.Connection,
    source_key: str,
    event_timestamp: str,
    event_id: str,
    updated_at: str,
) -> None:
    connection.execute(
        """
        INSERT INTO maintenance_fault_event_cursors
            (source_key, last_timestamp, last_event_id, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(source_key) DO UPDATE SET
            last_timestamp = excluded.last_timestamp,
            last_event_id = excluded.last_event_id,
            updated_at = excluded.updated_at
        """,
        (source_key, event_timestamp, event_id, updated_at),
    )


def _instantiate_checklists(
    connection: sqlite3.Connection,
    work_order: MaintenanceWorkOrder,
    created_at: str,
) -> None:
    templates = connection.execute(
        """
        SELECT template_id FROM maintenance_checklist_templates
        WHERE is_active = 1 AND work_type = ?
            AND (machine_id IS NULL OR machine_id = ?)
        """,
        (work_order.work_type.value, work_order.machine_id),
    ).fetchall()
    for template in templates:
        items = connection.execute(
            """
            SELECT * FROM maintenance_checklist_template_items
            WHERE template_id = ? ORDER BY item_order, template_item_id
            """,
            (template["template_id"],),
        ).fetchall()
        for item in items:
            connection.execute(
                """
                INSERT OR IGNORE INTO maintenance_work_order_checklist_items
                    (checklist_item_id, work_order_id, template_item_id,
                     description, is_required, result, notes, corrective_action,
                     completed_by, updated_at)
                VALUES (?, ?, ?, ?, ?, 'PENDING', '', '', NULL, ?)
                """,
                (
                    uuid.uuid4().hex,
                    work_order.work_order_id,
                    item["template_item_id"],
                    item["description"],
                    item["is_required"],
                    created_at,
                ),
            )
