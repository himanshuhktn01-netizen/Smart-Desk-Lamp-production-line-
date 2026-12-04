"""Regression coverage for corrective CMMS workflows."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from CMMS.models import ChecklistResult, WorkOrderStatus
from CMMS.services.maintenance_service import MaintenanceService
from lampline.core.models import FaultSeverity, Machine
from lampline.production.fault_manager import FaultManager
from lampline.storage.database import Database


FIXED_TIME = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def _service(tmp_path) -> MaintenanceService:
    return MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
        clock=lambda: FIXED_TIME,
    )


def test_fault_intake_is_classified_idempotent_and_restart_safe(tmp_path) -> None:
    production_path = tmp_path / "production.db"
    maintenance_path = tmp_path / "cmms.db"
    production = Database(production_path)
    production.insert_machine(Machine(machine_id="M01", name="Base Press"))
    faults = FaultManager(production, clock=lambda: FIXED_TIME)
    service = MaintenanceService(
        maintenance_path,
        production_database_path=production_path,
        clock=lambda: FIXED_TIME,
    )

    faults.report_fault(
        FaultSeverity.INFORMATION,
        "Routine operator notification",
        machine_id="M01",
        code="INFO-01",
    )
    faults.report_fault(
        FaultSeverity.WARNING,
        "Non-maintenance production warning",
        machine_id="M01",
        code="WARN-01",
    )
    assert service.ingest_production_fault_events(production, faults) == 0
    assert service.list_corrective_requests() == ()

    eligible = faults.report_fault(
        FaultSeverity.WARNING,
        "Hydraulic pressure below service threshold",
        machine_id="M01",
        code="HYD-LOW",
        requires_maintenance=True,
    )
    assert service.ingest_production_fault_events(production, faults) == 1
    assert service.ingest_production_fault_events(production, faults) == 0

    requests = service.list_corrective_requests()
    orders = [
        order for order in service.list_work_orders()
        if order.work_type.value == "CORRECTIVE"
    ]
    assert len(requests) == len(orders) == 1
    assert requests[0].source_fault_id == eligible.fault_id
    assert orders[0].source_fault_id == eligible.fault_id
    assert orders[0].source_event_id == requests[0].source_event_id

    restarted = MaintenanceService(
        maintenance_path,
        production_database_path=production_path,
        clock=lambda: FIXED_TIME,
    )
    assert restarted.ingest_production_fault_events(production, faults) == 0
    assert len(restarted.list_corrective_requests()) == 1
    assert len([
        order for order in restarted.list_work_orders()
        if order.work_type.value == "CORRECTIVE"
    ]) == 1
    production.close()


def test_technician_assignment_checklist_signoff_and_parts_are_audited(tmp_path) -> None:
    service = _service(tmp_path)
    assert len(service.list_technicians()) >= 2
    assert len(service.list_checklist_templates()) >= 10
    service.run_preventive_scheduler(0)
    order = next(
        order for order in service.list_work_orders()
        if order.machine_id == "M01"
    )
    technician = service.create_technician(
        technician_id="TECH-TEST",
        name="Test Technician",
        role="Electrical",
        skills=("electrical", "sensor diagnostics"),
        actor_id="supervisor",
    )
    service.assign_technician(
        order.work_order_id, technician.technician_id, actor_id="supervisor"
    )
    service.transition_work_order(
        order.work_order_id,
        WorkOrderStatus.IN_PROGRESS,
        actor_id=technician.technician_id,
    )
    checklist = service.list_work_order_checklist(order.work_order_id)
    assert checklist
    with pytest.raises(ValueError, match="checklist"):
        service.transition_work_order(
            order.work_order_id,
            WorkOrderStatus.COMPLETED,
            actor_id=technician.technician_id,
            completion_summary="Inspection complete",
            signoff_technician_id=technician.technician_id,
        )

    for item in checklist:
        service.record_checklist_result(
            item.checklist_item_id,
            ChecklistResult.COMPLETED,
            completed_by=technician.technician_id,
        )
    part = service.create_spare_part(
        part_id="PART-TEST",
        name="Test drive belt",
        on_hand=2,
        minimum_stock=1,
        compatible_machine_ids=("M01",),
        actor_id="supervisor",
    )
    assert part.available_quantity == 2
    assert not part.is_low_stock
    with pytest.raises(ValueError, match="available"):
        service.reserve_spare_part(
            order.work_order_id,
            part.part_id,
            3,
            actor_id="supervisor",
        )
    reservation = service.reserve_spare_part(
        order.work_order_id,
        part.part_id,
        2,
        actor_id="supervisor",
    )
    assert service.list_spare_parts()[0].available_quantity == 0
    assert service.low_stock_parts()[0].part_id == part.part_id
    service.consume_spare_part(
        reservation.reservation_id,
        actor_id=technician.technician_id,
        notes="Installed during maintenance",
    )
    assert service.list_spare_parts()[0].on_hand == 0
    assert service.list_part_movements()
    replacement = service.create_technician(
        technician_id="TECH-REPLACEMENT",
        name="Replacement Technician",
        actor_id="supervisor",
    )
    service.reassign_technician(
        order.work_order_id,
        technician.technician_id,
        replacement.technician_id,
        actor_id="supervisor",
    )
    completed = service.transition_work_order(
        order.work_order_id,
        WorkOrderStatus.COMPLETED,
        actor_id=replacement.technician_id,
        completion_summary="All checks passed",
        signoff_technician_id=replacement.technician_id,
    )
    assert completed.status is WorkOrderStatus.COMPLETED
    assignments = service.list_assignments(order.work_order_id)
    assert any(
        assignment.technician_id == technician.technician_id
        and assignment.unassigned_at is not None
        for assignment in assignments
    )
    assert any(
        assignment.technician_id == replacement.technician_id
        and assignment.unassigned_at is None
        for assignment in assignments
    )
    actions = [entry.action for entry in service.list_history()]
    assert "technician_assigned" in actions
    assert "checklist_item_recorded" in actions
    assert "spare_part_consumed" in actions
    assert "technician_unassigned" in actions
