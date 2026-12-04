"""Validated maintenance operations independent of production state mutation."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from CMMS.analytics import build_machine_history, build_maintenance_analytics
from CMMS.config import DEFAULT_MAINTENANCE_DATABASE_PATH
from CMMS.database import MaintenanceDatabase
from CMMS.errors import DuplicateRecordError, RecordNotFoundError
from CMMS.models import (
    ChecklistResult,
    ChecklistTemplate,
    ChecklistTemplateItem,
    CorrectiveMaintenanceRequest,
    MachineMaintenanceRecord,
    MaintenanceHistoryRecord,
    MaintenanceExecutionRequest,
    MaintenanceExecutionStatus,
    MaintenanceWorkOrder,
    PlanStatus,
    PreventiveScheduleStatus,
    PreventiveMaintenancePlan,
    Priority,
    PartReservationStatus,
    RequestStatus,
    Technician,
    TechnicianAvailability,
    TechnicianAssignment,
    TechnicianStatus,
    SparePart,
    SparePartMovement,
    SparePartReservation,
    WorkOrderChecklistItem,
    WorkOrderStatus,
    WorkOrderType,
)
from CMMS.repositories.maintenance_repository import MaintenanceRepository
from CMMS.scheduling import (
    DEFAULT_RECURRENCE_INTERVAL_DAYS,
    DEFAULT_WEEKLY_PLANS,
    SECONDS_PER_FACTORY_DAY,
    factory_datetime,
    next_scheduled_day,
    validate_schedule,
)
from CMMS.services.preventive_scheduler import PreventiveScheduler
from lampline.production.fault_manager import FaultManager, FaultRecord
from lampline.storage.database import Database, DEFAULT_DATABASE_PATH


Clock = Callable[[], datetime]


class MaintenanceService:
    """Business rules and read models for maintenance foundation workflows."""

    def __init__(
        self,
        database_path: str | Path = DEFAULT_MAINTENANCE_DATABASE_PATH,
        *,
        production_database_path: str | Path = DEFAULT_DATABASE_PATH,
        simulation_seconds: float = 0.0,
        clock: Clock | None = None,
    ) -> None:
        self.database = MaintenanceDatabase(
            database_path,
            production_database_path=production_database_path,
        )
        self.repository = MaintenanceRepository(self.database)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._ensure_default_weekly_plans(simulation_seconds)
        self._ensure_default_technicians()
        self._ensure_default_checklist_templates()
        self.repository.ensure_schedule_progress(simulation_seconds, updated_at=self._now())
        self.scheduler = PreventiveScheduler(
            self.repository,
            created_at=self._now,
        )

    def list_machines(self) -> tuple[MachineMaintenanceRecord, ...]:
        return self.repository.list_machines()

    def create_preventive_plan(
        self,
        *,
        machine_id: str,
        name: str,
        description: str = "",
        estimated_duration_minutes: int | None = None,
        schedule_weekday: int = 0,
        recurrence_interval_days: int = DEFAULT_RECURRENCE_INTERVAL_DAYS,
        simulation_seconds: float = 0.0,
        instructions: str = "",
        priority: Priority | str = Priority.NORMAL,
        enabled: bool = False,
        actor_id: str = "operator",
    ) -> PreventiveMaintenancePlan:
        self._require_machine(machine_id)
        validate_schedule(
            schedule_weekday,
            recurrence_interval_days,
            estimated_duration_minutes or 1,
        )
        now = self._now()
        plan = PreventiveMaintenancePlan(
            plan_id=_new_id("plan"),
            machine_id=machine_id,
            name=name.strip(),
            description=description.strip(),
            status=PlanStatus.DRAFT,
            estimated_duration_minutes=estimated_duration_minutes,
            created_at=now,
            updated_at=now,
            schedule_weekday=schedule_weekday,
            recurrence_interval_days=recurrence_interval_days,
            enabled=enabled,
            instructions=instructions.strip(),
            priority=Priority(priority),
        )
        return self.repository.create_plan(
            plan,
            actor_id=_actor(actor_id),
            next_occurrence_day=next_scheduled_day(
                simulation_seconds=simulation_seconds,
                weekday=schedule_weekday,
                recurrence_interval_days=recurrence_interval_days,
            ),
        )

    def list_preventive_plans(self) -> tuple[PreventiveMaintenancePlan, ...]:
        return self.repository.list_plans()

    def transition_preventive_plan(
        self,
        plan_id: str,
        status: PlanStatus | str,
        *,
        actor_id: str,
        simulation_seconds: float = 0.0,
    ) -> PreventiveMaintenancePlan:
        current = self.repository.get_plan(plan_id)
        if current is None:
            raise RecordNotFoundError(f"preventive plan not found: {plan_id}")
        updated = current.transition_to(PlanStatus(status), self._now())
        return self.repository.transition_plan(
            updated,
            expected_status=current.status,
            actor_id=_actor(actor_id),
            simulation_seconds=simulation_seconds,
        )

    def update_preventive_plan(
        self,
        plan_id: str,
        *,
        simulation_seconds: float,
        actor_id: str,
        enabled: bool | None = None,
        schedule_weekday: int | None = None,
        recurrence_interval_days: int | None = None,
        estimated_duration_minutes: int | None = None,
        instructions: str | None = None,
        priority: Priority | str | None = None,
    ) -> PreventiveMaintenancePlan:
        current = self.repository.get_plan(plan_id)
        if current is None:
            raise RecordNotFoundError(f"preventive plan not found: {plan_id}")
        next_plan = PreventiveMaintenancePlan(
            plan_id=current.plan_id,
            machine_id=current.machine_id,
            name=current.name,
            description=current.description,
            status=current.status,
            estimated_duration_minutes=(
                current.estimated_duration_minutes
                if estimated_duration_minutes is None
                else estimated_duration_minutes
            ),
            created_at=current.created_at,
            updated_at=self._now(),
            schedule_weekday=(
                current.schedule_weekday
                if schedule_weekday is None
                else schedule_weekday
            ),
            recurrence_interval_days=(
                current.recurrence_interval_days
                if recurrence_interval_days is None
                else recurrence_interval_days
            ),
            enabled=current.enabled if enabled is None else enabled,
            instructions=current.instructions if instructions is None else instructions.strip(),
            priority=current.priority if priority is None else Priority(priority),
            schedule_time_seconds=current.schedule_time_seconds,
        )
        if next_plan.enabled and next_plan.status is PlanStatus.ACTIVE:
            if next_plan.estimated_duration_minutes is None:
                raise ValueError("active preventive plans require a planned duration")
        schedule_changed = (
            next_plan.enabled != current.enabled
            or next_plan.schedule_weekday != current.schedule_weekday
            or next_plan.recurrence_interval_days
            != current.recurrence_interval_days
        )
        next_occurrence_day = (
            next_scheduled_day(
                simulation_seconds=simulation_seconds,
                weekday=next_plan.schedule_weekday,
                recurrence_interval_days=next_plan.recurrence_interval_days,
            )
            if schedule_changed or not current.enabled
            else self.repository.get_next_occurrence_day(plan_id)
        )
        if next_occurrence_day is None:
            next_occurrence_day = next_scheduled_day(
                simulation_seconds=simulation_seconds,
                weekday=next_plan.schedule_weekday,
                recurrence_interval_days=next_plan.recurrence_interval_days,
            )
        return self.repository.update_plan(
            next_plan,
            expected_updated_at=current.updated_at,
            next_occurrence_day=next_occurrence_day,
            actor_id=_actor(actor_id),
        )

    def run_preventive_scheduler(self, simulation_seconds: float) -> int:
        """Generate due PM orders using the production engine's persisted clock."""

        return self.scheduler.run(simulation_seconds)

    def ingest_production_fault_events(
        self,
        production_database: Database,
        fault_manager: FaultManager,
        *,
        batch_limit: int = 100,
    ) -> int:
        """Consume durable production fault events with a CMMS-owned cursor."""

        if isinstance(batch_limit, bool) or not isinstance(batch_limit, int) or batch_limit <= 0:
            raise ValueError("fault event batch limit must be a positive integer")
        source_key = str(production_database.path.resolve())
        cursor = self.repository.get_fault_event_cursor(source_key)
        cursor_time = None if cursor is None else datetime.fromisoformat(cursor[0])
        cursor_id = None if cursor is None else cursor[1]
        events = production_database.list_events_after(
            cursor_time,
            cursor_id,
            limit=batch_limit,
        )
        eligible_event_types = {
            "fault.reported",
            "fault.severity_escalated",
            "fault.maintenance_classified",
        }
        created = 0
        for event in events:
            fault_id_value = event.details.get("fault_id")
            fault_id = (
                fault_id_value
                if isinstance(fault_id_value, str) and fault_id_value.strip()
                else None
            )
            fault = (
                fault_manager.get_fault(fault_id)
                if fault_id is not None and event.event_type in eligible_event_types
                else None
            )
            if fault_id is not None and event.event_type in eligible_event_types:
                if fault is None:
                    raise RuntimeError(
                        f"production fault event {event.event_id} references "
                        f"missing fault {fault_id}"
                    )
            created += int(
                self.repository.process_fault_event(
                    source_key=source_key,
                    event_id=event.event_id,
                    event_timestamp=event.timestamp.isoformat(),
                    event_type=event.event_type,
                    fault_id=None if fault is None else fault.fault_id,
                    machine_id=None if fault is None else fault.machine_id,
                    severity=(
                        None if fault is None else fault.severity.value
                    ),
                    description="" if fault is None else fault.description,
                    fault_code="" if fault is None else fault.code,
                    reason="" if fault is None else fault.condition_key,
                    fault_timestamp=(
                        None if fault is None else fault.timestamp.isoformat()
                    ),
                    requires_maintenance=(
                        False if fault is None else fault.requires_maintenance
                    ),
                    priority=(
                        None
                        if fault is None
                        else _priority_for_fault_severity(fault.severity.value)
                    ),
                    processed_at=self._now(),
                )
            )
        return created

    def create_corrective_request(
        self,
        *,
        machine_id: str,
        summary: str,
        description: str = "",
        priority: Priority | str = Priority.NORMAL,
        source_event_id: str | None = None,
        source_fault_id: str | None = None,
        source_fault_severity: str | None = None,
        source_fault_code: str = "",
        source_reason: str = "",
        source_timestamp: str | None = None,
        reported_by: str = "operator",
        actor_id: str = "operator",
    ) -> CorrectiveMaintenanceRequest:
        self._require_machine(machine_id)
        now = self._now()
        request = CorrectiveMaintenanceRequest(
            request_id=_new_id("request"),
            machine_id=machine_id,
            summary=summary.strip(),
            description=description.strip(),
            priority=Priority(priority),
            status=RequestStatus.OPEN,
            source_event_id=_optional_text(source_event_id),
            reported_by=reported_by.strip(),
            created_at=now,
            updated_at=now,
            source_fault_id=_optional_text(source_fault_id),
            source_fault_severity=_optional_text(source_fault_severity),
            source_fault_code=source_fault_code.strip(),
            source_reason=source_reason.strip(),
            source_timestamp=source_timestamp,
        )
        return self.repository.create_request(request, actor_id=_actor(actor_id))

    def create_corrective_work_order(
        self,
        *,
        machine_id: str,
        summary: str,
        description: str = "",
        priority: Priority | str = Priority.MEDIUM,
        due_at: datetime | str | None = None,
        planned_duration_minutes: int | None = None,
        repair_instructions: str = "",
        actor_id: str,
    ) -> MaintenanceWorkOrder:
        request = self.create_corrective_request(
            machine_id=machine_id,
            summary=summary,
            description=description,
            priority=priority,
            reported_by=actor_id,
            actor_id=actor_id,
        )
        return self.create_work_order(
            machine_id=machine_id,
            work_type=WorkOrderType.CORRECTIVE,
            request_id=request.request_id,
            due_at=due_at,
            planned_duration_minutes=planned_duration_minutes,
            priority=priority,
            work_description=description,
            repair_instructions=repair_instructions,
            actor_id=actor_id,
        )

    def list_corrective_requests(self) -> tuple[CorrectiveMaintenanceRequest, ...]:
        return self.repository.list_requests()

    def transition_corrective_request(
        self,
        request_id: str,
        status: RequestStatus | str,
        *,
        actor_id: str,
    ) -> CorrectiveMaintenanceRequest:
        current = self.repository.get_request(request_id)
        if current is None:
            raise RecordNotFoundError(f"corrective request not found: {request_id}")
        updated = current.transition_to(RequestStatus(status), self._now())
        return self.repository.transition_request(
            updated,
            expected_status=current.status,
            actor_id=_actor(actor_id),
        )

    def create_work_order(
        self,
        *,
        machine_id: str,
        work_type: WorkOrderType | str,
        actor_id: str,
        plan_id: str | None = None,
        request_id: str | None = None,
        scheduled_occurrence_id: str | None = None,
        due_at: datetime | str | None = None,
        scheduled_simulation_seconds: float | None = None,
        planned_duration_minutes: int | None = None,
        priority: Priority | str = Priority.NORMAL,
        instructions: str = "",
        work_description: str = "",
        repair_instructions: str = "",
    ) -> MaintenanceWorkOrder:
        work_type = WorkOrderType(work_type)
        scheduled_occurrence_id = _optional_text(scheduled_occurrence_id)
        existing = (
            self.repository.get_work_order_by_occurrence(scheduled_occurrence_id)
            if scheduled_occurrence_id is not None
            else None
        )
        if existing is None and request_id is not None:
            existing = self.repository.get_work_order_by_request(request_id)
        if existing is not None:
            if (
                existing.machine_id != machine_id
                or existing.work_type is not work_type
                or existing.plan_id != plan_id
                or existing.request_id != request_id
            ):
                raise DuplicateRecordError(
                    "idempotency key is already linked to a different work order"
                )
            return existing
        self._require_machine(machine_id)
        if work_type is WorkOrderType.PREVENTIVE:
            if plan_id is None or request_id is not None:
                raise ValueError("preventive work orders require a plan only")
            plan = self.repository.get_plan(plan_id)
            if plan is None:
                raise RecordNotFoundError(f"preventive plan not found: {plan_id}")
            if plan.machine_id != machine_id:
                raise ValueError("work order machine must match its plan")
            if plan.status is not PlanStatus.ACTIVE:
                raise ValueError("only active preventive plans can create work orders")
        else:
            if request_id is None or plan_id is not None:
                raise ValueError("corrective work orders require a request only")
            request = self.repository.get_request(request_id)
            if request is None:
                raise RecordNotFoundError(f"corrective request not found: {request_id}")
            if request.machine_id != machine_id:
                raise ValueError("work order machine must match its request")
            if request.status in {RequestStatus.CONVERTED, RequestStatus.CANCELLED}:
                raise ValueError(
                    f"cannot create work order from a {request.status.value.lower()} request"
                )
        now = self._now()
        linked_request = (
            self.repository.get_request(request_id)
            if request_id is not None
            else None
        )
        work_order = MaintenanceWorkOrder(
            work_order_id=_new_id("work-order"),
            machine_id=machine_id,
            work_type=work_type,
            status=WorkOrderStatus.OPEN,
            plan_id=plan_id,
            request_id=request_id,
            scheduled_occurrence_id=scheduled_occurrence_id,
            due_at=_timestamp_input(due_at),
            created_at=now,
            updated_at=now,
            scheduled_simulation_seconds=scheduled_simulation_seconds,
            planned_duration_minutes=planned_duration_minutes,
            priority=Priority(priority),
            instructions=instructions.strip(),
            work_description=(
                work_description.strip()
                or ("" if linked_request is None else linked_request.description)
            ),
            repair_instructions=repair_instructions.strip() or instructions.strip(),
            source_fault_id=(
                None if linked_request is None else linked_request.source_fault_id
            ),
            source_event_id=(
                None if linked_request is None else linked_request.source_event_id
            ),
        )
        return self.repository.create_work_order(
            work_order, actor_id=_actor(actor_id)
        )

    def transition_work_order(
        self,
        work_order_id: str,
        status: WorkOrderStatus | str,
        *,
        actor_id: str,
        simulation_seconds: float = 0.0,
        completion_summary: str = "",
        inspection_findings: str = "",
        signoff_technician_id: str | None = None,
    ) -> MaintenanceWorkOrder:
        current = self.repository.get_work_order(work_order_id)
        if current is None:
            raise RecordNotFoundError(f"work order not found: {work_order_id}")
        updated = current.transition_to(WorkOrderStatus(status), self._now())
        updated = replace(
            updated,
            completion_summary=(
                completion_summary.strip()
                if completion_summary
                else current.completion_summary
            ),
            inspection_findings=(
                inspection_findings.strip()
                if inspection_findings
                else current.inspection_findings
            ),
            signoff_technician_id=(
                signoff_technician_id or current.signoff_technician_id
            ),
            actual_duration_minutes=(
                _elapsed_minutes(updated.started_at, updated.completed_at)
                if updated.status is WorkOrderStatus.COMPLETED
                else current.actual_duration_minutes
            ),
        )
        if (
            current.work_type is WorkOrderType.PREVENTIVE
            and updated.status in {WorkOrderStatus.OPEN, WorkOrderStatus.ON_HOLD}
        ):
            updated = replace(
                updated,
                schedule_status=updated.preventive_status(simulation_seconds),
            )
        return self.repository.transition_work_order(
            updated,
            expected_status=current.status,
            actor_id=_actor(actor_id),
        )

    def request_engine_maintenance(
        self,
        work_order_id: str,
        *,
        simulation_seconds: float,
        actor_id: str,
    ) -> MaintenanceExecutionRequest:
        work_order = self.repository.get_work_order(work_order_id)
        if work_order is None:
            raise RecordNotFoundError(f"work order not found: {work_order_id}")
        existing = self.repository.get_engine_request_for_work_order(work_order_id)
        if existing is not None:
            if existing.status in {
                MaintenanceExecutionStatus.RELEASED,
                MaintenanceExecutionStatus.CANCELLED,
            }:
                raise ValueError("maintenance request is already closed")
            return existing
        if work_order.status not in {WorkOrderStatus.OPEN, WorkOrderStatus.ON_HOLD}:
            raise ValueError("only an open work order can request machine maintenance")
        if work_order.work_type is WorkOrderType.PREVENTIVE:
            schedule_status = work_order.preventive_status(simulation_seconds)
            if schedule_status not in {
                PreventiveScheduleStatus.DUE,
                PreventiveScheduleStatus.OVERDUE,
            }:
                raise ValueError("preventive maintenance is not due yet")
        return self.repository.create_engine_request(
            request_id=_new_id("maintenance-execution"),
            work_order_id=work_order_id,
            machine_id=work_order.machine_id,
            requested_at=self._now(),
            actor_id=_actor(actor_id),
        )

    def update_engine_maintenance_status(
        self,
        request_id: str,
        status: MaintenanceExecutionStatus | str,
        *,
        blocking_reason: str = "",
        actor_id: str = "production-engine",
    ) -> MaintenanceExecutionRequest:
        current = self.repository.get_engine_request(request_id)
        if current is None:
            raise RecordNotFoundError(f"maintenance request not found: {request_id}")
        next_status = MaintenanceExecutionStatus(status)
        if current.status in {
            MaintenanceExecutionStatus.IN_MAINTENANCE,
            MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE,
        }:
            next_status = current.status
        updated = current.transition_to(
            next_status,
            self._now(),
            blocking_reason=blocking_reason.strip(),
        )
        return self.repository.update_engine_request(
            updated,
            expected_updated_at=current.updated_at,
            actor_id=_actor(actor_id),
        )

    def start_engine_maintenance(
        self,
        work_order_id: str,
        *,
        actor_id: str,
    ) -> MaintenanceWorkOrder:
        work_order = self.repository.get_work_order(work_order_id)
        if work_order is None:
            raise RecordNotFoundError(f"work order not found: {work_order_id}")
        request = self.repository.get_engine_request_for_work_order(work_order_id)
        if request is None:
            raise ValueError("request machine maintenance before starting work")
        if work_order.status is WorkOrderStatus.IN_PROGRESS and (
            request.status is MaintenanceExecutionStatus.IN_MAINTENANCE
        ):
            return work_order
        if request.status not in {
            MaintenanceExecutionStatus.READY_FOR_MAINTENANCE,
            MaintenanceExecutionStatus.BLOCKED_BY_FAULT,
            MaintenanceExecutionStatus.IN_MAINTENANCE,
        }:
            raise ValueError("machine is not ready for maintenance work")
        active_assignments = {
            assignment.technician_id
            for assignment in self.repository.list_assignments(work_order_id)
            if assignment.unassigned_at is None
        }
        if not active_assignments.intersection(
            technician.technician_id
            for technician in self.repository.list_technicians()
            if technician.status is TechnicianStatus.ACTIVE
        ):
            raise ValueError("assign an active maintenance technician before starting")
        return self.transition_work_order(
            work_order_id,
            WorkOrderStatus.IN_PROGRESS,
            actor_id=actor_id,
        )

    def complete_engine_maintenance(
        self,
        work_order_id: str,
        *,
        completion_summary: str,
        inspection_findings: str,
        signoff_technician_id: str,
        actor_id: str,
        simulation_seconds: float = 0.0,
    ) -> MaintenanceWorkOrder:
        work_order = self.repository.get_work_order(work_order_id)
        if work_order is None:
            raise RecordNotFoundError(f"work order not found: {work_order_id}")
        request = self.repository.get_engine_request_for_work_order(work_order_id)
        if (
            request is None
            or request.status is not MaintenanceExecutionStatus.IN_MAINTENANCE
            or work_order.status is not WorkOrderStatus.IN_PROGRESS
        ):
            raise ValueError("maintenance work must be in progress before completion")
        if not completion_summary.strip():
            raise ValueError("maintenance completion summary is required")
        if not signoff_technician_id.strip():
            raise ValueError("technician sign-off is required")
        if any(
            reservation.status is PartReservationStatus.RESERVED
            for reservation in self.repository.list_part_reservations(work_order_id)
        ):
            raise ValueError("reserved spare parts must be consumed or released first")
        return self.transition_work_order(
            work_order_id,
            WorkOrderStatus.COMPLETED,
            actor_id=actor_id,
            simulation_seconds=simulation_seconds,
            completion_summary=completion_summary,
            inspection_findings=inspection_findings,
            signoff_technician_id=signoff_technician_id,
        )

    def mark_engine_maintenance_released(
        self, request_id: str, *, actor_id: str
    ) -> MaintenanceExecutionRequest:
        current = self.repository.get_engine_request(request_id)
        if current is None:
            raise RecordNotFoundError(f"maintenance request not found: {request_id}")
        if current.status is not MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE:
            raise ValueError("work-order completion must be recorded before release")
        updated = current.transition_to(
            MaintenanceExecutionStatus.RELEASED,
            self._now(),
        )
        return self.repository.update_engine_request(
            updated,
            expected_updated_at=current.updated_at,
            actor_id=_actor(actor_id),
        )

    def list_work_orders(self) -> tuple[MaintenanceWorkOrder, ...]:
        return self.repository.list_work_orders()

    def list_engine_maintenance_requests(
        self, *, active_only: bool = False
    ) -> tuple[MaintenanceExecutionRequest, ...]:
        return self.repository.list_engine_requests(active_only=active_only)

    def create_technician(
        self,
        *,
        technician_id: str | None = None,
        name: str,
        role: str = "",
        email: str | None = None,
        phone: str | None = None,
        skills: tuple[str, ...] = (),
        availability: TechnicianAvailability | str = TechnicianAvailability.AVAILABLE,
        actor_id: str,
    ) -> Technician:
        now = self._now()
        technician = Technician(
            technician_id=_optional_text(technician_id) or _new_id("technician"),
            name=name.strip(),
            role=role.strip(),
            email=_optional_text(email),
            status=TechnicianStatus.ACTIVE,
            created_at=now,
            updated_at=now,
            skills=skills,
            phone=_optional_text(phone),
            availability=TechnicianAvailability(availability),
        )
        return self.repository.create_technician(
            technician, actor_id=_actor(actor_id)
        )

    def list_technicians(self) -> tuple[Technician, ...]:
        return self.repository.list_technicians()

    def update_technician(
        self,
        technician_id: str,
        *,
        name: str,
        role: str = "",
        email: str | None = None,
        phone: str | None = None,
        skills: tuple[str, ...] = (),
        status: TechnicianStatus | str = TechnicianStatus.ACTIVE,
        availability: TechnicianAvailability | str = TechnicianAvailability.AVAILABLE,
        actor_id: str,
    ) -> Technician:
        current = self.repository.get_technician(technician_id)
        if current is None:
            raise RecordNotFoundError(f"technician not found: {technician_id}")
        technician = Technician(
            technician_id=technician_id,
            name=name.strip(),
            role=role.strip(),
            email=_optional_text(email),
            status=TechnicianStatus(status),
            created_at=current.created_at,
            updated_at=self._now(),
            skills=skills,
            phone=_optional_text(phone),
            availability=TechnicianAvailability(availability),
        )
        return self.repository.update_technician(technician, actor_id=_actor(actor_id))

    def list_assignments(
        self, work_order_id: str | None = None
    ) -> tuple[TechnicianAssignment, ...]:
        return self.repository.list_assignments(work_order_id)

    def assign_technician(
        self, work_order_id: str, technician_id: str, *, actor_id: str
    ) -> TechnicianAssignment:
        self._require_work_order(work_order_id)
        if self.repository.get_technician(technician_id) is None:
            raise RecordNotFoundError(f"technician not found: {technician_id}")
        return self.repository.assign_technician(
            work_order_id,
            technician_id,
            actor_id=_actor(actor_id),
            assigned_at=self._now(),
        )

    def unassign_technician(
        self, work_order_id: str, technician_id: str, *, actor_id: str
    ) -> None:
        self.repository.unassign_technician(
            work_order_id,
            technician_id,
            actor_id=_actor(actor_id),
            unassigned_at=self._now(),
        )

    def reassign_technician(
        self,
        work_order_id: str,
        previous_technician_id: str,
        next_technician_id: str,
        *,
        actor_id: str,
    ) -> TechnicianAssignment:
        if previous_technician_id == next_technician_id:
            return next(
                assignment
                for assignment in self.repository.list_assignments(work_order_id)
                if assignment.technician_id == previous_technician_id
                and assignment.unassigned_at is None
            )
        self._require_work_order(work_order_id)
        return self.repository.reassign_technician(
            work_order_id,
            previous_technician_id,
            next_technician_id,
            actor_id=_actor(actor_id),
            reassigned_at=self._now(),
        )

    def list_checklist_templates(
        self, work_type: WorkOrderType | str | None = None
    ) -> tuple[ChecklistTemplate, ...]:
        kind = None if work_type is None else WorkOrderType(work_type)
        return self.repository.list_checklist_templates(kind)

    def list_work_order_checklist(
        self, work_order_id: str
    ) -> tuple[WorkOrderChecklistItem, ...]:
        self._require_work_order(work_order_id)
        return self.repository.list_work_order_checklist(work_order_id)

    def record_checklist_result(
        self,
        checklist_item_id: str,
        result: ChecklistResult | str,
        *,
        notes: str = "",
        corrective_action: str = "",
        completed_by: str,
    ) -> WorkOrderChecklistItem:
        actor = _actor(completed_by)
        return self.repository.update_work_order_checklist_item(
            checklist_item_id,
            result=ChecklistResult(result),
            notes=notes,
            corrective_action=corrective_action,
            completed_by=actor,
            updated_at=self._now(),
        )

    def create_spare_part(
        self,
        *,
        part_id: str,
        name: str,
        description: str = "",
        on_hand: int = 0,
        minimum_stock: int = 0,
        compatible_machine_ids: tuple[str, ...] = (),
        actor_id: str,
    ) -> SparePart:
        normalized_id = part_id.strip()
        normalized_name = name.strip()
        if not normalized_id or not normalized_name:
            raise ValueError("part ID and name must not be empty")
        for machine_id in compatible_machine_ids:
            self._require_machine(machine_id)
        if (
            isinstance(on_hand, bool)
            or not isinstance(on_hand, int)
            or on_hand < 0
        ):
            raise ValueError("on-hand stock must be a non-negative integer")
        if (
            isinstance(minimum_stock, bool)
            or not isinstance(minimum_stock, int)
            or minimum_stock < 0
        ):
            raise ValueError("minimum stock must be a non-negative integer")
        return self.repository.create_spare_part(
            part_id=normalized_id,
            name=normalized_name,
            description=description.strip(),
            on_hand=on_hand,
            minimum_stock=minimum_stock,
            compatible_machine_ids=tuple(sorted(set(compatible_machine_ids))),
            actor_id=_actor(actor_id),
            occurred_at=self._now(),
        )

    def list_spare_parts(self) -> tuple[SparePart, ...]:
        return self.repository.list_spare_parts()

    def low_stock_parts(self) -> tuple[SparePart, ...]:
        return tuple(part for part in self.list_spare_parts() if part.is_low_stock)

    def adjust_spare_part_stock(
        self,
        part_id: str,
        quantity_delta: int,
        *,
        actor_id: str,
        notes: str = "",
    ) -> SparePart:
        return self.repository.adjust_spare_part_stock(
            part_id,
            quantity_delta,
            actor_id=_actor(actor_id),
            notes=notes.strip(),
            occurred_at=self._now(),
        )

    def reserve_spare_part(
        self,
        work_order_id: str,
        part_id: str,
        quantity: int,
        *,
        actor_id: str,
    ) -> SparePartReservation:
        self._require_work_order(work_order_id)
        return self.repository.reserve_spare_part(
            work_order_id,
            part_id,
            quantity,
            actor_id=_actor(actor_id),
            occurred_at=self._now(),
        )

    def consume_spare_part(
        self,
        reservation_id: str,
        *,
        actor_id: str,
        notes: str = "",
    ) -> SparePartReservation:
        return self.repository.consume_spare_part(
            reservation_id,
            actor_id=_actor(actor_id),
            notes=notes.strip(),
            occurred_at=self._now(),
        )

    def release_spare_part_reservation(
        self, reservation_id: str, *, actor_id: str
    ) -> SparePartReservation:
        return self.repository.release_spare_part_reservation(
            reservation_id,
            actor_id=_actor(actor_id),
            occurred_at=self._now(),
        )

    def list_part_reservations(
        self, work_order_id: str | None = None
    ) -> tuple[SparePartReservation, ...]:
        return self.repository.list_part_reservations(work_order_id)

    def list_part_movements(self, limit: int = 200) -> tuple[SparePartMovement, ...]:
        return self.repository.list_part_movements(limit)

    def list_history(self, limit: int = 200) -> tuple[MaintenanceHistoryRecord, ...]:
        return self.repository.list_history(limit)

    def get_configuration(self, key: str) -> str | None:
        normalized = key.strip()
        if not normalized:
            raise ValueError("configuration key must not be empty")
        return self.repository.get_configuration(normalized)

    def set_configuration(
        self, key: str, value: str, *, actor_id: str
    ) -> None:
        normalized_key = key.strip()
        if not normalized_key:
            raise ValueError("configuration key must not be empty")
        self.repository.set_configuration(
            normalized_key,
            value,
            actor_id=_actor(actor_id),
            updated_at=self._now(),
        )

    def dashboard_snapshot(self, simulation_seconds: float = 0.0) -> dict[str, object]:
        real_now = self._clock()
        if real_now.tzinfo is None or real_now.utcoffset() is None:
            raise ValueError("maintenance clock must return a timezone-aware timestamp")
        real_now_utc = real_now.astimezone(timezone.utc)
        upcoming_limit = real_now_utc + timedelta(days=30)
        simulated_now = factory_datetime(simulation_seconds)
        (
            machines,
            plans,
            requests,
            work_orders,
            technicians,
            history,
            summary,
            plan_counts,
            active_work_order_counts,
        ) = self.repository.dashboard_records(
            now=real_now_utc.isoformat(),
            upcoming_limit=upcoming_limit.isoformat(),
            simulation_seconds=simulation_seconds,
        )
        preventive_summary = summary.pop("preventive")
        machine_names = {machine.machine_id: machine.name for machine in machines}
        request_by_id = {request.request_id: request for request in requests}
        work_order_dicts = [
            _work_order_dict(order, machine_names, simulation_seconds)
            for order in work_orders[:100]
        ]
        execution_requests = self.repository.list_engine_requests()
        execution_by_work_order = {
            request.work_order_id: request for request in execution_requests
        }
        for work_order in work_order_dicts:
            execution = execution_by_work_order.get(
                str(work_order["work_order_id"])
            )
            work_order["maintenance_execution"] = (
                None if execution is None else _execution_request_dict(execution)
            )
        assignments = self.repository.list_assignments()
        checklist_items = self.repository.list_recent_checklist_items()
        spare_parts = self.repository.list_spare_parts()
        part_reservations = self.repository.list_part_reservations()
        part_movements = self.repository.list_part_movements()
        upcoming_schedules: list[dict[str, object]] = []
        for plan in plans:
            if plan.status is not PlanStatus.ACTIVE or not plan.enabled:
                continue
            occurrence_day = self.repository.get_next_occurrence_day(plan.plan_id)
            if occurrence_day is None:
                occurrence_day = next_scheduled_day(
                    simulation_seconds=simulation_seconds,
                    weekday=plan.schedule_weekday,
                    recurrence_interval_days=plan.recurrence_interval_days,
                )
            scheduled_seconds = (
                occurrence_day * SECONDS_PER_FACTORY_DAY
                + plan.schedule_time_seconds
            )
            if scheduled_seconds <= simulation_seconds:
                continue
            upcoming_schedules.append(
                {
                    "plan_id": plan.plan_id,
                    "machine_id": plan.machine_id,
                    "machine_name": machine_names.get(plan.machine_id, ""),
                    "scheduled_simulation_seconds": scheduled_seconds,
                    "due_at": factory_datetime(scheduled_seconds).isoformat(),
                    "planned_duration_minutes": plan.estimated_duration_minutes,
                    "priority": plan.priority.value,
                }
            )
        preventive_summary["upcoming"] = len(upcoming_schedules)
        analytics_records = self.repository.analytics_records()
        analytics = build_maintenance_analytics(
            analytics_records,
            simulation_seconds=simulation_seconds,
            upcoming_schedules=upcoming_schedules,
        )
        dashboard_kpis = {
            "registered_machines": len(machines),
            "upcoming_preventive": preventive_summary["upcoming"],
            "due_maintenance": preventive_summary["due"],
            "overdue_maintenance": (
                preventive_summary["overdue"] + summary["overdue"]
            ),
            "active_corrective_maintenance": summary["corrective_active"],
            "active_breakdowns": summary["active_breakdowns"],
            "machines_under_maintenance": 0,
            "work_orders_awaiting_machine_release": sum(
                request.status
                is MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE
                for request in execution_requests
            ),
            "completed_maintenance_work_orders": summary["completed"],
            "open_maintenance_work_orders": summary["active"],
            "low_stock_spare_parts": sum(part.is_low_stock for part in spare_parts),
        }
        notifications = self._maintenance_notifications(
            upcoming_schedules=upcoming_schedules,
            work_orders=analytics_records["work_orders"],
            corrective_requests=analytics_records["corrective_requests"],
            execution_requests=execution_requests,
            low_stock_parts=spare_parts,
            machine_names=machine_names,
            now_utc=real_now_utc.isoformat(),
            simulation_seconds=simulation_seconds,
        )
        return {
            "summary": {
                key: summary[key]
                for key in ("upcoming", "overdue", "completed", "active")
            },
            "preventive_summary": preventive_summary,
            "dashboard_kpis": dashboard_kpis,
            "analytics": analytics,
            "notifications": notifications,
            "upcoming_schedules": upcoming_schedules,
            "machines": [
                {
                    "machine_id": machine.machine_id,
                    "name": machine.name,
                    "is_active": machine.is_active,
                    "plan_count": plan_counts.get(machine.machine_id, 0),
                    "active_work_order_count": active_work_order_counts.get(
                        machine.machine_id, 0
                    ),
                }
                for machine in machines
            ],
            "work_orders": work_order_dicts,
            "maintenance_execution_requests": [
                _execution_request_dict(request) for request in execution_requests
            ],
            "corrective_work_orders": [
                order
                for order in work_order_dicts
                if order["work_type"] == WorkOrderType.CORRECTIVE.value
            ],
            "active_breakdowns": [
                {
                    "work_order": order,
                    "request": _request_dict(request_by_id[order["request_id"]]),
                }
                for order in work_order_dicts
                if order["work_type"] == WorkOrderType.CORRECTIVE.value
                and order["lifecycle_status"]
                not in {WorkOrderStatus.COMPLETED.value, WorkOrderStatus.CANCELLED.value}
                and order["request_id"] in request_by_id
            ],
            "plans": [_plan_dict(plan) for plan in plans[:100]],
            "requests": [_request_dict(request) for request in requests[:100]],
            "technicians": [_technician_dict(technician) for technician in technicians],
            "assignments": [_assignment_dict(item) for item in assignments],
            "checklist_templates": [
                _checklist_template_dict(item)
                for item in self.repository.list_checklist_templates()
            ],
            "checklist_items": [_checklist_item_dict(item) for item in checklist_items],
            "spare_parts": [_spare_part_dict(item) for item in spare_parts],
            "low_stock_parts": [
                _spare_part_dict(item) for item in spare_parts if item.is_low_stock
            ],
            "part_reservations": [
                _part_reservation_dict(item) for item in part_reservations
            ],
            "part_movements": [_part_movement_dict(item) for item in part_movements],
            "history": [_history_dict(record) for record in history],
            "factory_time": simulated_now.isoformat(),
            "simulation_seconds": simulation_seconds,
        }

    def reporting_records(self) -> dict[str, tuple[dict[str, object], ...]]:
        """Return persisted CMMS records for on-demand reports and history."""

        return self.repository.reporting_records()

    def machine_maintenance_history(
        self,
        *,
        machine_id: str | None = None,
        work_type: str | None = None,
        status: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> tuple[dict[str, object], ...]:
        if machine_id:
            self._require_machine(machine_id)
        normalized_type = None if not work_type else work_type.strip().upper()
        normalized_status = None if not status else status.strip().upper()
        if normalized_type not in {None, "PREVENTIVE", "CORRECTIVE"}:
            raise ValueError("maintenance history type must be preventive or corrective")
        if normalized_status and normalized_status not in {
            item.value for item in WorkOrderStatus
        } | {
            item.value for item in RequestStatus
        } | {
            item.value for item in MaintenanceExecutionStatus
        }:
            raise ValueError("unsupported maintenance history status")
        _validate_date_range(start_date, end_date)
        return build_machine_history(
            self.reporting_records(),
            machine_id=machine_id,
            work_type=normalized_type,
            status=normalized_status,
            start_date=start_date,
            end_date=end_date,
        )

    @staticmethod
    def _maintenance_notifications(
        *,
        upcoming_schedules: list[dict[str, object]],
        work_orders: tuple[dict[str, object], ...],
        corrective_requests: tuple[dict[str, object], ...],
        execution_requests: tuple[MaintenanceExecutionRequest, ...],
        low_stock_parts: tuple[SparePart, ...],
        machine_names: dict[str, str],
        now_utc: str,
        simulation_seconds: float,
    ) -> list[dict[str, object]]:
        """Derive stable notification IDs from persisted maintenance state."""

        notices: list[dict[str, object]] = []
        for schedule in upcoming_schedules:
            machine_id = str(schedule["machine_id"])
            notices.append(
                {
                    "notification_id": f"upcoming-plan:{schedule['plan_id']}",
                    "status": "UPCOMING",
                    "message": (
                        f"Preventive maintenance upcoming for {machine_id} "
                        f"({machine_names.get(machine_id, '')})."
                    ),
                    "machine_id": machine_id,
                    "work_order_id": None,
                }
            )
        for order in work_orders:
            is_pm_overdue = (
                order.get("work_type") == WorkOrderType.PREVENTIVE.value
                and order.get("status") in {
                    WorkOrderStatus.OPEN.value,
                    WorkOrderStatus.IN_PROGRESS.value,
                    WorkOrderStatus.ON_HOLD.value,
                }
                and _preventive_overdue(order, simulation_seconds)
            )
            is_corrective_overdue = (
                order.get("work_type") == WorkOrderType.CORRECTIVE.value
                and order.get("status") in {
                    WorkOrderStatus.OPEN.value,
                    WorkOrderStatus.IN_PROGRESS.value,
                    WorkOrderStatus.ON_HOLD.value,
                }
                and _timestamp_is_before(order.get("due_at"), now_utc)
            )
            if is_pm_overdue or is_corrective_overdue:
                notices.append(
                    {
                        "notification_id": f"overdue-order:{order['work_order_id']}",
                        "status": "OVERDUE",
                        "message": (
                            f"Work order {order['work_order_id']} for "
                            f"{order['machine_id']} is overdue."
                        ),
                        "machine_id": order["machine_id"],
                        "work_order_id": order["work_order_id"],
                    }
                )
        for request in corrective_requests:
            if request.get("status") not in {
                RequestStatus.OPEN.value,
                RequestStatus.UNDER_REVIEW.value,
            }:
                continue
            request_id = str(request["request_id"])
            request_machine_id = str(request["machine_id"])
            notices.append(
                {
                    "notification_id": f"corrective-request:{request_id}",
                    "status": "CORRECTIVE_REQUEST",
                    "message": (
                        f"Corrective request {request_id} for "
                        f"{request_machine_id} is {str(request['status']).lower()}."
                    ),
                    "machine_id": request_machine_id,
                    "work_order_id": None,
                }
            )
        for request in execution_requests:
            if request.status is MaintenanceExecutionStatus.WAITING_FOR_OPERATION:
                status = "WAITING_FOR_OPERATION"
                message = (
                    f"{request.machine_id} is finishing its current operation "
                    "before maintenance."
                )
            elif request.status is MaintenanceExecutionStatus.IN_MAINTENANCE:
                status = "IN_MAINTENANCE"
                message = f"{request.machine_id} is currently under maintenance."
            elif (
                request.status
                is MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE
            ):
                status = "AWAITING_RELEASE"
                message = (
                    f"Work order {request.work_order_id} is complete and "
                    f"{request.machine_id} awaits explicit release."
                )
            elif request.status is MaintenanceExecutionStatus.BLOCKED_BY_FAULT:
                status = "BLOCKED_BY_FAULT"
                message = (
                    f"{request.machine_id} cannot be released: "
                    f"{request.blocking_reason or 'an unresolved fault remains'}"
                )
            else:
                continue
            notices.append(
                {
                    "notification_id": f"execution:{request.request_id}:{status}",
                    "status": status,
                    "message": message,
                    "machine_id": request.machine_id,
                    "work_order_id": request.work_order_id,
                }
            )
        for part in low_stock_parts:
            notices.append(
                {
                    "notification_id": f"low-stock:{part.part_id}",
                    "status": "LOW_STOCK",
                    "message": f"Spare part {part.part_id} is at or below minimum stock.",
                    "machine_id": None,
                    "work_order_id": None,
                }
            )
        return notices

    def _ensure_default_weekly_plans(self, simulation_seconds: float) -> None:
        for definition in DEFAULT_WEEKLY_PLANS:
            plan_id = f"weekly-{definition.machine_id}"
            if self.repository.get_plan(plan_id) is not None:
                continue
            now = self._now()
            plan = PreventiveMaintenancePlan(
                plan_id=plan_id,
                machine_id=definition.machine_id,
                name=definition.name,
                description=f"Recurring weekly maintenance for {definition.machine_id}.",
                status=PlanStatus.ACTIVE,
                estimated_duration_minutes=definition.duration_minutes,
                created_at=now,
                updated_at=now,
                schedule_weekday=int(definition.weekday),
                recurrence_interval_days=DEFAULT_RECURRENCE_INTERVAL_DAYS,
                enabled=True,
                instructions=definition.instructions,
                priority=Priority.NORMAL,
            )
            self.repository.create_plan(
                plan,
                actor_id="cmms-system",
                next_occurrence_day=next_scheduled_day(
                    simulation_seconds=simulation_seconds,
                    weekday=plan.schedule_weekday,
                    recurrence_interval_days=plan.recurrence_interval_days,
                ),
            )

    def _ensure_default_technicians(self) -> None:
        samples = (
            (
                "TECH-001",
                "Avery Morgan",
                "Electrical Technician",
                "avery.morgan@example.invalid",
                ("electrical", "sensors", "safety"),
                "+1-555-0101",
            ),
            (
                "TECH-002",
                "Riley Chen",
                "Mechanical Technician",
                "riley.chen@example.invalid",
                ("mechanical", "lubrication", "assembly"),
                "+1-555-0102",
            ),
            (
                "TECH-003",
                "Sam Patel",
                "Maintenance Technician",
                "sam.patel@example.invalid",
                ("inspection", "packaging", "troubleshooting"),
                "+1-555-0103",
            ),
        )
        for technician_id, name, role, email, skills, phone in samples:
            if self.repository.get_technician(technician_id) is not None:
                continue
            now = self._now()
            self.repository.create_technician(
                Technician(
                    technician_id=technician_id,
                    name=name,
                    role=role,
                    email=email,
                    status=TechnicianStatus.ACTIVE,
                    created_at=now,
                    updated_at=now,
                    skills=skills,
                    phone=phone,
                    availability=TechnicianAvailability.AVAILABLE,
                ),
                actor_id="cmms-system",
            )

    def _ensure_default_checklist_templates(self) -> None:
        existing_ids = {
            template.template_id
            for template in self.repository.list_checklist_templates()
        }
        definitions = (
            (
                "machine-inspection",
                "Machine inspection",
                "Check machine condition and mounting.",
                ("Inspect external condition and guarding", "Check mounting points and fasteners"),
            ),
            (
                "electrical-inspection",
                "Electrical inspection",
                "Check electrical isolation and connections.",
                ("Inspect cable and insulation condition", "Verify grounding and connectors"),
            ),
            (
                "mechanical-inspection",
                "Mechanical inspection",
                "Check moving parts and mechanical integrity.",
                ("Inspect moving parts for wear or damage", "Verify alignment and fasteners"),
            ),
            (
                "safety-inspection",
                "Safety inspection",
                "Verify safeguards and emergency controls.",
                ("Verify guards and interlocks", "Confirm emergency stop accessibility"),
            ),
            (
                "lubrication-cleaning",
                "Lubrication and cleaning",
                "Clean the station and check lubrication.",
                ("Remove dust and production debris", "Apply approved lubrication where specified"),
            ),
            (
                "sensor-connections",
                "Sensor and connection checks",
                "Check sensor alignment and signal connections.",
                ("Inspect sensor alignment and condition", "Verify signal and connector seating"),
            ),
        )
        for work_type in WorkOrderType:
            for key, name, description, item_descriptions in definitions:
                template_id = f"{key}-{work_type.value.lower()}"
                if template_id in existing_ids:
                    continue
                now = self._now()
                template = ChecklistTemplate(
                    template_id=template_id,
                    name=name,
                    description=description,
                    work_type=work_type,
                    machine_id=None,
                    is_active=True,
                    items=tuple(
                        ChecklistTemplateItem(
                            template_item_id=f"{template_id}-{index:02d}",
                            item_order=index,
                            description=item_description,
                            is_required=True,
                        )
                        for index, item_description in enumerate(item_descriptions)
                    ),
                )
                self.repository.create_checklist_template(
                    template,
                    actor_id="cmms-system",
                    created_at=now,
                )

    def _require_machine(self, machine_id: str) -> MachineMaintenanceRecord:
        machine = self.repository.get_machine(machine_id)
        if machine is None:
            raise RecordNotFoundError(f"maintenance machine not found: {machine_id}")
        return machine

    def _require_work_order(self, work_order_id: str) -> MaintenanceWorkOrder:
        work_order = self.repository.get_work_order(work_order_id)
        if work_order is None:
            raise RecordNotFoundError(f"work order not found: {work_order_id}")
        return work_order

    def _now(self) -> str:
        current = self._clock()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("maintenance clock must return a timezone-aware timestamp")
        return current.astimezone(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def _actor(actor_id: str) -> str:
    normalized = actor_id.strip()
    if not normalized:
        raise ValueError("actor ID must not be empty")
    return normalized


def _optional_text(value: str | None) -> str | None:
    normalized = None if value is None else value.strip()
    return normalized or None


def _timestamp_input(value: datetime | str | None) -> str | None:
    if value is None:
        return None
    timestamp = _parse_timestamp(value) if isinstance(value, str) else value
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("maintenance timestamps must be timezone-aware")
    return timestamp.astimezone(timezone.utc).isoformat()


def _parse_timestamp(value: datetime | str) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("maintenance timestamps must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _timestamp_is_before(value: object, reference: str) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return _parse_timestamp(value) < _parse_timestamp(reference)


def _preventive_overdue(
    work_order: dict[str, object],
    simulation_seconds: float,
) -> bool:
    scheduled = work_order.get("scheduled_simulation_seconds")
    duration = work_order.get("planned_duration_minutes")
    if scheduled is None or duration is None:
        return False
    return simulation_seconds > float(scheduled) + int(duration) * 60


def _validate_date_range(
    start_date: str | None,
    end_date: str | None,
) -> None:
    if start_date:
        datetime.strptime(start_date, "%Y-%m-%d")
    if end_date:
        datetime.strptime(end_date, "%Y-%m-%d")
    if start_date and end_date and start_date > end_date:
        raise ValueError("date range start must not be after its end")


def _elapsed_minutes(started_at: str | None, completed_at: str | None) -> int | None:
    if started_at is None or completed_at is None:
        return None
    elapsed = _parse_timestamp(completed_at) - _parse_timestamp(started_at)
    return max(0, int(elapsed.total_seconds() // 60))


def _priority_for_fault_severity(severity: str) -> Priority:
    return {
        "Warning": Priority.MEDIUM,
        "Critical": Priority.HIGH,
        "Emergency": Priority.CRITICAL,
    }.get(severity, Priority.MEDIUM)


def _work_order_dict(
    order: MaintenanceWorkOrder,
    machine_names: dict[str, str],
    simulation_seconds: float,
) -> dict[str, object]:
    schedule_status = (
        order.preventive_status(simulation_seconds).value
        if order.work_type is WorkOrderType.PREVENTIVE
        else order.status.value
    )
    return {
        "work_order_id": order.work_order_id,
        "machine_id": order.machine_id,
        "machine_name": machine_names.get(order.machine_id, ""),
        "work_type": order.work_type.value,
        "status": schedule_status,
        "lifecycle_status": order.status.value,
        "scheduled_occurrence_id": order.scheduled_occurrence_id,
        "scheduled_simulation_seconds": order.scheduled_simulation_seconds,
        "planned_duration_minutes": order.planned_duration_minutes,
        "priority": order.priority.value,
        "priority_label": order.priority.display_name,
        "instructions": order.instructions,
        "work_description": order.work_description,
        "repair_instructions": order.repair_instructions,
        "inspection_findings": order.inspection_findings,
        "completion_summary": order.completion_summary,
        "actual_duration_minutes": order.actual_duration_minutes,
        "signoff_technician_id": order.signoff_technician_id,
        "source_fault_id": order.source_fault_id,
        "source_event_id": order.source_event_id,
        "request_id": order.request_id,
        "due_at": order.due_at,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


def _execution_request_dict(
    request: MaintenanceExecutionRequest,
) -> dict[str, object]:
    return {
        "request_id": request.request_id,
        "work_order_id": request.work_order_id,
        "machine_id": request.machine_id,
        "status": request.status.value,
        "requested_at": request.requested_at,
        "updated_at": request.updated_at,
        "started_at": request.started_at,
        "completed_at": request.completed_at,
        "released_at": request.released_at,
        "blocking_reason": request.blocking_reason,
    }


def _plan_dict(plan: PreventiveMaintenancePlan) -> dict[str, object]:
    return {
        "plan_id": plan.plan_id,
        "machine_id": plan.machine_id,
        "name": plan.name,
        "description": plan.description,
        "status": plan.status.value,
        "estimated_duration_minutes": plan.estimated_duration_minutes,
        "schedule_weekday": plan.schedule_weekday,
        "recurrence_interval_days": plan.recurrence_interval_days,
        "enabled": plan.enabled,
        "instructions": plan.instructions,
        "priority": plan.priority.value,
        "schedule_time_seconds": plan.schedule_time_seconds,
        "updated_at": plan.updated_at,
    }


def _request_dict(request: CorrectiveMaintenanceRequest) -> dict[str, object]:
    return {
        "request_id": request.request_id,
        "machine_id": request.machine_id,
        "summary": request.summary,
        "priority": request.priority.value,
        "status": request.status.value,
        "source_event_id": request.source_event_id,
        "source_fault_id": request.source_fault_id,
        "source_fault_severity": request.source_fault_severity,
        "source_fault_code": request.source_fault_code,
        "source_reason": request.source_reason,
        "source_timestamp": request.source_timestamp,
        "created_at": request.created_at,
    }


def _technician_dict(technician: Technician) -> dict[str, object]:
    return {
        "technician_id": technician.technician_id,
        "name": technician.name,
        "role": technician.role,
        "email": technician.email,
        "phone": technician.phone,
        "skills": list(technician.skills),
        "status": technician.status.value,
        "availability": technician.availability.value,
    }


def _assignment_dict(assignment: TechnicianAssignment) -> dict[str, object]:
    return {
        "assignment_id": assignment.assignment_id,
        "work_order_id": assignment.work_order_id,
        "technician_id": assignment.technician_id,
        "technician_name": assignment.technician_name,
        "assigned_by": assignment.assigned_by,
        "assigned_at": assignment.assigned_at,
        "unassigned_at": assignment.unassigned_at,
    }


def _checklist_template_dict(template: ChecklistTemplate) -> dict[str, object]:
    return {
        "template_id": template.template_id,
        "name": template.name,
        "description": template.description,
        "work_type": template.work_type.value,
        "machine_id": template.machine_id,
        "is_active": template.is_active,
        "items": [
            {
                "template_item_id": item.template_item_id,
                "description": item.description,
                "is_required": item.is_required,
                "item_order": item.item_order,
            }
            for item in template.items
        ],
    }


def _checklist_item_dict(item: WorkOrderChecklistItem) -> dict[str, object]:
    return {
        "checklist_item_id": item.checklist_item_id,
        "work_order_id": item.work_order_id,
        "template_item_id": item.template_item_id,
        "description": item.description,
        "is_required": item.is_required,
        "result": item.result.value,
        "notes": item.notes,
        "corrective_action": item.corrective_action,
        "completed_by": item.completed_by,
        "updated_at": item.updated_at,
    }


def _spare_part_dict(part: SparePart) -> dict[str, object]:
    return {
        "part_id": part.part_id,
        "name": part.name,
        "description": part.description,
        "on_hand": part.on_hand,
        "reserved_quantity": part.reserved_quantity,
        "available_quantity": part.available_quantity,
        "minimum_stock": part.minimum_stock,
        "compatible_machine_ids": list(part.compatible_machine_ids),
        "low_stock": part.is_low_stock,
    }


def _part_reservation_dict(
    reservation: SparePartReservation,
) -> dict[str, object]:
    return {
        "reservation_id": reservation.reservation_id,
        "work_order_id": reservation.work_order_id,
        "part_id": reservation.part_id,
        "quantity": reservation.quantity,
        "status": reservation.status.value,
        "reserved_by": reservation.reserved_by,
        "reserved_at": reservation.reserved_at,
    }


def _part_movement_dict(movement: SparePartMovement) -> dict[str, object]:
    return {
        "movement_id": movement.movement_id,
        "part_id": movement.part_id,
        "work_order_id": movement.work_order_id,
        "reservation_id": movement.reservation_id,
        "movement_type": movement.movement_type,
        "quantity_delta": movement.quantity_delta,
        "actor_id": movement.actor_id,
        "notes": movement.notes,
        "occurred_at": movement.occurred_at,
    }


def _history_dict(record: MaintenanceHistoryRecord) -> dict[str, object]:
    return {
        "history_id": record.history_id,
        "entity_type": record.entity_type.value,
        "entity_id": record.entity_id,
        "machine_id": record.machine_id,
        "work_order_id": record.work_order_id,
        "action": record.action,
        "actor_id": record.actor_id,
        "previous_status": record.previous_status,
        "new_status": record.new_status,
        "occurred_at": record.occurred_at,
    }
