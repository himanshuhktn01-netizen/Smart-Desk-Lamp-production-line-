"""Validated maintenance records and lifecycle states."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum

from CMMS.errors import InvalidTransitionError


class WorkOrderType(str, Enum):
    PREVENTIVE = "PREVENTIVE"
    CORRECTIVE = "CORRECTIVE"


class WorkOrderStatus(str, Enum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    ON_HOLD = "ON_HOLD"
    WAITING_FOR_PARTS = "WAITING_FOR_PARTS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"

    @property
    def database_value(self) -> str:
        return "ON_HOLD" if self is WorkOrderStatus.WAITING_FOR_PARTS else self.value


class PreventiveScheduleStatus(str, Enum):
    UPCOMING = "UPCOMING"
    DUE = "DUE"
    OVERDUE = "OVERDUE"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class PlanStatus(str, Enum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    RETIRED = "RETIRED"


class RequestStatus(str, Enum):
    OPEN = "OPEN"
    UNDER_REVIEW = "UNDER_REVIEW"
    CONVERTED = "CONVERTED"
    CANCELLED = "CANCELLED"


class MaintenanceExecutionStatus(str, Enum):
    REQUESTED = "REQUESTED"
    WAITING_FOR_OPERATION = "WAITING_FOR_OPERATION"
    READY_FOR_MAINTENANCE = "READY_FOR_MAINTENANCE"
    BLOCKED_BY_FAULT = "BLOCKED_BY_FAULT"
    IN_MAINTENANCE = "IN_MAINTENANCE"
    COMPLETED_AWAITING_RELEASE = "COMPLETED_AWAITING_RELEASE"
    RELEASED = "RELEASED"
    CANCELLED = "CANCELLED"


class Priority(str, Enum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    MEDIUM = "NORMAL"
    HIGH = "HIGH"
    URGENT = "URGENT"
    CRITICAL = "URGENT"

    @classmethod
    def _missing_(cls, value: object) -> "Priority | None":
        if value == "MEDIUM":
            return cls.NORMAL
        if value == "CRITICAL":
            return cls.URGENT
        return None

    @property
    def display_name(self) -> str:
        return {
            Priority.LOW: "Low",
            Priority.NORMAL: "Medium",
            Priority.HIGH: "High",
            Priority.URGENT: "Critical",
        }[self]


class TechnicianStatus(str, Enum):
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"


class TechnicianAvailability(str, Enum):
    AVAILABLE = "AVAILABLE"
    BUSY = "BUSY"
    UNAVAILABLE = "UNAVAILABLE"


class ChecklistResult(str, Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class PartReservationStatus(str, Enum):
    RESERVED = "RESERVED"
    CONSUMED = "CONSUMED"
    RELEASED = "RELEASED"


class HistoryEntityType(str, Enum):
    MACHINE = "MACHINE"
    PREVENTIVE_PLAN = "PREVENTIVE_PLAN"
    CORRECTIVE_REQUEST = "CORRECTIVE_REQUEST"
    WORK_ORDER = "WORK_ORDER"
    TECHNICIAN = "TECHNICIAN"
    CONFIGURATION = "CONFIGURATION"


@dataclass(frozen=True)
class MachineMaintenanceRecord:
    machine_id: str
    name: str
    description: str
    is_active: bool
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class PreventiveMaintenancePlan:
    plan_id: str
    machine_id: str
    name: str
    description: str
    status: PlanStatus
    estimated_duration_minutes: int | None
    created_at: str
    updated_at: str
    schedule_weekday: int = 0
    recurrence_interval_days: int = 7
    enabled: bool = True
    instructions: str = ""
    priority: Priority = Priority.NORMAL
    schedule_time_seconds: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", PlanStatus(self.status))
        object.__setattr__(self, "priority", Priority(self.priority))
        if not self.plan_id.strip() or not self.machine_id.strip():
            raise ValueError("plan and machine IDs must not be empty")
        if not self.name.strip():
            raise ValueError("plan name must not be empty")
        if (
            self.estimated_duration_minutes is not None
            and (
                isinstance(self.estimated_duration_minutes, bool)
                or not isinstance(self.estimated_duration_minutes, int)
                or self.estimated_duration_minutes <= 0
            )
        ):
            raise ValueError("estimated duration must be positive")
        from CMMS.scheduling import validate_schedule

        validate_schedule(
            self.schedule_weekday,
            self.recurrence_interval_days,
            self.estimated_duration_minutes or 1,
        )
        if (
            isinstance(self.schedule_time_seconds, bool)
            or not isinstance(self.schedule_time_seconds, int)
            or not 0 <= self.schedule_time_seconds < 24 * 60 * 60
        ):
            raise ValueError("scheduled time must be within one factory day")
        if not isinstance(self.enabled, bool):
            raise ValueError("plan enabled flag must be boolean")

    def transition_to(self, status: PlanStatus | str, updated_at: str) -> "PreventiveMaintenancePlan":
        next_status = PlanStatus(status)
        allowed = {
            PlanStatus.DRAFT: {PlanStatus.ACTIVE, PlanStatus.RETIRED},
            PlanStatus.ACTIVE: {PlanStatus.RETIRED},
            PlanStatus.RETIRED: set(),
        }
        if next_status not in allowed[self.status]:
            raise InvalidTransitionError(
                f"cannot transition preventive plan from {self.status.value} "
                f"to {next_status.value}"
            )
        return replace(self, status=next_status, updated_at=updated_at)


@dataclass(frozen=True)
class CorrectiveMaintenanceRequest:
    request_id: str
    machine_id: str
    summary: str
    description: str
    priority: Priority
    status: RequestStatus
    source_event_id: str | None
    reported_by: str
    created_at: str
    updated_at: str
    source_fault_id: str | None = None
    source_fault_severity: str | None = None
    source_fault_code: str = ""
    source_reason: str = ""
    source_timestamp: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "priority", Priority(self.priority))
        object.__setattr__(self, "status", RequestStatus(self.status))
        if not self.request_id.strip() or not self.machine_id.strip():
            raise ValueError("request and machine IDs must not be empty")
        if not self.summary.strip() or not self.reported_by.strip():
            raise ValueError("request summary and reporter must not be empty")
        if self.source_event_id is not None and not self.source_event_id.strip():
            raise ValueError("source event ID must be non-empty when supplied")
        if self.source_fault_id is not None and not self.source_fault_id.strip():
            raise ValueError("source fault ID must be non-empty when supplied")

    def transition_to(self, status: RequestStatus | str, updated_at: str) -> "CorrectiveMaintenanceRequest":
        next_status = RequestStatus(status)
        allowed = {
            RequestStatus.OPEN: {RequestStatus.UNDER_REVIEW, RequestStatus.CANCELLED},
            RequestStatus.UNDER_REVIEW: {
                RequestStatus.CONVERTED,
                RequestStatus.CANCELLED,
            },
            RequestStatus.CONVERTED: set(),
            RequestStatus.CANCELLED: set(),
        }
        if next_status not in allowed[self.status]:
            raise InvalidTransitionError(
                f"cannot transition corrective request from {self.status.value} "
                f"to {next_status.value}"
            )
        return replace(self, status=next_status, updated_at=updated_at)


@dataclass(frozen=True)
class MaintenanceWorkOrder:
    work_order_id: str
    machine_id: str
    work_type: WorkOrderType
    status: WorkOrderStatus
    plan_id: str | None = None
    request_id: str | None = None
    scheduled_occurrence_id: str | None = None
    due_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    created_at: str = ""
    updated_at: str = ""
    scheduled_simulation_seconds: float | None = None
    planned_duration_minutes: int | None = None
    priority: Priority = Priority.NORMAL
    instructions: str = ""
    schedule_status: PreventiveScheduleStatus | None = None
    work_description: str = ""
    repair_instructions: str = ""
    inspection_findings: str = ""
    completion_summary: str = ""
    actual_duration_minutes: int | None = None
    signoff_technician_id: str | None = None
    source_fault_id: str | None = None
    source_event_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "work_type", WorkOrderType(self.work_type))
        object.__setattr__(self, "status", WorkOrderStatus(self.status))
        object.__setattr__(self, "priority", Priority(self.priority))
        if self.schedule_status is not None:
            object.__setattr__(
                self, "schedule_status", PreventiveScheduleStatus(self.schedule_status)
            )
        if not self.work_order_id.strip() or not self.machine_id.strip():
            raise ValueError("work-order and machine IDs must not be empty")
        if self.work_type is WorkOrderType.PREVENTIVE:
            if self.plan_id is None or self.request_id is not None:
                raise ValueError("preventive work orders require only a plan ID")
        elif self.request_id is None or self.plan_id is not None:
            raise ValueError("corrective work orders require only a request ID")
        if self.status is WorkOrderStatus.COMPLETED and self.completed_at is None:
            raise ValueError("completed work orders require a completion timestamp")
        if self.status is not WorkOrderStatus.COMPLETED and self.completed_at is not None:
            raise ValueError("only completed work orders may have a completion timestamp")
        if self.scheduled_simulation_seconds is not None and (
            self.scheduled_simulation_seconds < 0
        ):
            raise ValueError("scheduled simulation time must be non-negative")
        if self.planned_duration_minutes is not None and (
            isinstance(self.planned_duration_minutes, bool)
            or not isinstance(self.planned_duration_minutes, int)
            or self.planned_duration_minutes <= 0
        ):
            raise ValueError("planned maintenance duration must be positive")
        if self.actual_duration_minutes is not None and (
            isinstance(self.actual_duration_minutes, bool)
            or not isinstance(self.actual_duration_minutes, int)
            or self.actual_duration_minutes < 0
        ):
            raise ValueError("actual maintenance duration cannot be negative")
        if (
            self.work_type is WorkOrderType.PREVENTIVE
            and self.schedule_status is not None
            and self.status is WorkOrderStatus.COMPLETED
            and self.schedule_status is not PreventiveScheduleStatus.COMPLETED
        ):
            raise ValueError("completed work orders require COMPLETED schedule status")

    def preventive_status(
        self, simulation_seconds: float
    ) -> PreventiveScheduleStatus:
        """Calculate preventive status from persisted lifecycle and simulated time."""

        if self.work_type is not WorkOrderType.PREVENTIVE:
            raise ValueError("schedule status is only defined for preventive work orders")
        if self.status is WorkOrderStatus.COMPLETED:
            return PreventiveScheduleStatus.COMPLETED
        if self.status is WorkOrderStatus.CANCELLED:
            return PreventiveScheduleStatus.CANCELLED
        if self.status is WorkOrderStatus.IN_PROGRESS:
            return PreventiveScheduleStatus.IN_PROGRESS
        if self.status is WorkOrderStatus.ON_HOLD:
            return self.schedule_status or PreventiveScheduleStatus.IN_PROGRESS
        if (
            self.scheduled_simulation_seconds is None
            or self.planned_duration_minutes is None
        ):
            return self.schedule_status or PreventiveScheduleStatus.DUE
        assert self.scheduled_simulation_seconds is not None
        assert self.planned_duration_minutes is not None
        if simulation_seconds < self.scheduled_simulation_seconds:
            return PreventiveScheduleStatus.UPCOMING
        overdue_at = (
            self.scheduled_simulation_seconds
            + self.planned_duration_minutes * 60
        )
        if simulation_seconds <= overdue_at:
            return PreventiveScheduleStatus.DUE
        return PreventiveScheduleStatus.OVERDUE

    def transition_to(
        self, status: WorkOrderStatus | str, updated_at: str
    ) -> "MaintenanceWorkOrder":
        next_status = WorkOrderStatus(status)
        allowed = {
            WorkOrderStatus.OPEN: {
                WorkOrderStatus.IN_PROGRESS,
                WorkOrderStatus.CANCELLED,
            },
            WorkOrderStatus.IN_PROGRESS: {
                WorkOrderStatus.ON_HOLD,
                WorkOrderStatus.WAITING_FOR_PARTS,
                WorkOrderStatus.COMPLETED,
                WorkOrderStatus.CANCELLED,
            },
            WorkOrderStatus.ON_HOLD: {
                WorkOrderStatus.IN_PROGRESS,
                WorkOrderStatus.WAITING_FOR_PARTS,
                WorkOrderStatus.CANCELLED,
            },
            WorkOrderStatus.WAITING_FOR_PARTS: {
                WorkOrderStatus.IN_PROGRESS,
                WorkOrderStatus.ON_HOLD,
                WorkOrderStatus.CANCELLED,
            },
            WorkOrderStatus.COMPLETED: set(),
            WorkOrderStatus.CANCELLED: set(),
        }
        if next_status not in allowed[self.status]:
            raise InvalidTransitionError(
                f"cannot transition work order from {self.status.value} "
                f"to {next_status.value}"
            )
        started_at = self.started_at
        completed_at = self.completed_at
        if next_status is WorkOrderStatus.IN_PROGRESS and started_at is None:
            started_at = updated_at
        if next_status is WorkOrderStatus.COMPLETED:
            completed_at = updated_at
        schedule_status = self.schedule_status
        if self.work_type is WorkOrderType.PREVENTIVE:
            if next_status is WorkOrderStatus.IN_PROGRESS:
                schedule_status = PreventiveScheduleStatus.IN_PROGRESS
            elif next_status is WorkOrderStatus.COMPLETED:
                schedule_status = PreventiveScheduleStatus.COMPLETED
            elif next_status is WorkOrderStatus.CANCELLED:
                schedule_status = PreventiveScheduleStatus.CANCELLED
        return replace(
            self,
            status=next_status,
            started_at=started_at,
            completed_at=completed_at,
            updated_at=updated_at,
            schedule_status=schedule_status,
        )


@dataclass(frozen=True)
class MaintenanceExecutionRequest:
    request_id: str
    work_order_id: str
    machine_id: str
    status: MaintenanceExecutionStatus
    requested_at: str
    updated_at: str
    started_at: str | None = None
    completed_at: str | None = None
    released_at: str | None = None
    blocking_reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "status", MaintenanceExecutionStatus(self.status)
        )
        if not self.request_id.strip() or not self.work_order_id.strip():
            raise ValueError("maintenance request and work-order IDs must not be empty")
        if not self.machine_id.strip():
            raise ValueError("maintenance request machine ID must not be empty")
        if not self.requested_at.strip() or not self.updated_at.strip():
            raise ValueError("maintenance request timestamps must not be empty")
        if (
            self.status is MaintenanceExecutionStatus.RELEASED
        ) != (self.released_at is not None):
            raise ValueError("released maintenance requests require a release timestamp")

    def transition_to(
        self,
        status: MaintenanceExecutionStatus | str,
        updated_at: str,
        *,
        blocking_reason: str = "",
    ) -> "MaintenanceExecutionRequest":
        next_status = MaintenanceExecutionStatus(status)
        allowed = {
            MaintenanceExecutionStatus.REQUESTED: {
                MaintenanceExecutionStatus.WAITING_FOR_OPERATION,
                MaintenanceExecutionStatus.READY_FOR_MAINTENANCE,
                MaintenanceExecutionStatus.BLOCKED_BY_FAULT,
                MaintenanceExecutionStatus.CANCELLED,
            },
            MaintenanceExecutionStatus.WAITING_FOR_OPERATION: {
                MaintenanceExecutionStatus.READY_FOR_MAINTENANCE,
                MaintenanceExecutionStatus.BLOCKED_BY_FAULT,
                MaintenanceExecutionStatus.CANCELLED,
            },
            MaintenanceExecutionStatus.READY_FOR_MAINTENANCE: {
                MaintenanceExecutionStatus.WAITING_FOR_OPERATION,
                MaintenanceExecutionStatus.BLOCKED_BY_FAULT,
                MaintenanceExecutionStatus.IN_MAINTENANCE,
                MaintenanceExecutionStatus.CANCELLED,
            },
            MaintenanceExecutionStatus.BLOCKED_BY_FAULT: {
                MaintenanceExecutionStatus.WAITING_FOR_OPERATION,
                MaintenanceExecutionStatus.READY_FOR_MAINTENANCE,
                MaintenanceExecutionStatus.IN_MAINTENANCE,
                MaintenanceExecutionStatus.CANCELLED,
            },
            MaintenanceExecutionStatus.IN_MAINTENANCE: {
                MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE,
            },
            MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE: {
                MaintenanceExecutionStatus.RELEASED,
            },
            MaintenanceExecutionStatus.RELEASED: set(),
            MaintenanceExecutionStatus.CANCELLED: set(),
        }
        if next_status is not self.status and next_status not in allowed[self.status]:
            raise InvalidTransitionError(
                f"cannot transition maintenance request from {self.status.value} "
                f"to {next_status.value}"
            )
        return replace(
            self,
            status=next_status,
            updated_at=updated_at,
            started_at=(
                updated_at
                if next_status is MaintenanceExecutionStatus.IN_MAINTENANCE
                and self.started_at is None
                else self.started_at
            ),
            completed_at=(
                updated_at
                if next_status
                is MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE
                else self.completed_at
            ),
            released_at=(
                updated_at
                if next_status is MaintenanceExecutionStatus.RELEASED
                else self.released_at
            ),
            blocking_reason=blocking_reason,
        )


@dataclass(frozen=True)
class Technician:
    technician_id: str
    name: str
    role: str
    email: str | None
    status: TechnicianStatus
    created_at: str
    updated_at: str
    skills: tuple[str, ...] = ()
    phone: str | None = None
    availability: TechnicianAvailability = TechnicianAvailability.AVAILABLE

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", TechnicianStatus(self.status))
        object.__setattr__(
            self, "availability", TechnicianAvailability(self.availability)
        )
        if not self.technician_id.strip() or not self.name.strip():
            raise ValueError("technician ID and name must not be empty")
        normalized_skills = tuple(
            sorted({skill.strip() for skill in self.skills if skill.strip()})
        )
        object.__setattr__(self, "skills", normalized_skills)


@dataclass(frozen=True)
class MaintenanceHistoryRecord:
    history_id: str
    entity_type: HistoryEntityType
    entity_id: str
    machine_id: str | None
    work_order_id: str | None
    action: str
    actor_id: str
    previous_status: str | None
    new_status: str | None
    details: dict[str, object]
    occurred_at: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "entity_type", HistoryEntityType(self.entity_type))
        if not self.history_id.strip() or not self.entity_id.strip():
            raise ValueError("history and entity IDs must not be empty")
        if not self.action.strip() or not self.actor_id.strip():
            raise ValueError("history action and actor must not be empty")


@dataclass(frozen=True)
class TechnicianAssignment:
    assignment_id: str
    work_order_id: str
    technician_id: str
    technician_name: str
    assigned_by: str
    assigned_at: str
    unassigned_at: str | None


@dataclass(frozen=True)
class ChecklistTemplateItem:
    template_item_id: str
    item_order: int
    description: str
    is_required: bool = True


@dataclass(frozen=True)
class ChecklistTemplate:
    template_id: str
    name: str
    description: str
    work_type: WorkOrderType
    machine_id: str | None
    is_active: bool
    items: tuple[ChecklistTemplateItem, ...]


@dataclass(frozen=True)
class WorkOrderChecklistItem:
    checklist_item_id: str
    work_order_id: str
    template_item_id: str | None
    description: str
    is_required: bool
    result: ChecklistResult
    notes: str
    corrective_action: str
    completed_by: str | None
    updated_at: str


@dataclass(frozen=True)
class SparePart:
    part_id: str
    name: str
    description: str
    on_hand: int
    minimum_stock: int
    reserved_quantity: int
    compatible_machine_ids: tuple[str, ...]
    created_at: str
    updated_at: str

    @property
    def available_quantity(self) -> int:
        return self.on_hand - self.reserved_quantity

    @property
    def is_low_stock(self) -> bool:
        return self.available_quantity <= self.minimum_stock


@dataclass(frozen=True)
class SparePartReservation:
    reservation_id: str
    work_order_id: str
    part_id: str
    quantity: int
    status: PartReservationStatus
    reserved_by: str
    reserved_at: str
    updated_at: str


@dataclass(frozen=True)
class SparePartMovement:
    movement_id: str
    part_id: str
    work_order_id: str | None
    reservation_id: str | None
    movement_type: str
    quantity_delta: int
    actor_id: str
    notes: str
    occurred_at: str
