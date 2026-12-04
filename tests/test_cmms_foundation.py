"""CMMS persistence and domain foundation regression tests."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from CMMS.database import MaintenanceDatabase
from CMMS.errors import DuplicateRecordError, InvalidTransitionError
from CMMS.models import (
    MaintenanceWorkOrder,
    PlanStatus,
    RequestStatus,
    WorkOrderStatus,
    WorkOrderType,
)
from CMMS.services.maintenance_service import MaintenanceService
from HMI.workers import create_runtime_services
from lampline.core.engine import ProductionEngine
from lampline.storage.database import Database


def test_maintenance_database_registers_each_production_machine_once(
    tmp_path,
) -> None:
    database_path = tmp_path / "cmms.db"
    production_path = tmp_path / "production.db"
    service = MaintenanceService(
        database_path,
        production_database_path=production_path,
    )
    reopened = MaintenanceService(
        database_path,
        production_database_path=production_path,
    )

    machines = reopened.list_machines()
    assert len(machines) == 7
    assert [machine.machine_id for machine in machines] == [
        f"M{index:02d}" for index in range(1, 8)
    ]
    assert len({machine.machine_id for machine in machines}) == 7
    assert service.database.path == reopened.database.path


def test_maintenance_database_is_separate_and_enforces_transactional_foreign_keys(
    tmp_path,
) -> None:
    production_path = tmp_path / "production.db"
    with Database(production_path) as production:
        cmms = MaintenanceDatabase(
            tmp_path / "maintenance.db",
            production_database_path=production.path,
        )
        assert cmms.path != production.path.resolve()
        with production.read_connection() as connection:
            production_tables = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        assert "maintenance_machines" not in production_tables

        with pytest.raises(sqlite3.IntegrityError):
            with cmms.transaction() as connection:
                assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                connection.execute(
                    """
                    INSERT INTO maintenance_configuration
                        (config_key, config_value, updated_by, updated_at)
                    VALUES ('transaction-check', 'must roll back', 'test', 'now')
                    """
                )
                connection.execute(
                    """
                    INSERT INTO corrective_maintenance_requests
                        (request_id, machine_id, summary, description, priority,
                         status, reported_by, created_at, updated_at)
                    VALUES ('bad-request', 'M99', 'Invalid machine', '', 'NORMAL',
                            'OPEN', 'test', 'now', 'now')
                    """
                )

        with cmms.read_connection() as connection:
            assert connection.execute(
                """
                SELECT COUNT(*) FROM maintenance_configuration
                WHERE config_key = 'transaction-check'
                """
            ).fetchone()[0] == 0


def test_database_rejects_reuse_of_production_database_path(tmp_path) -> None:
    production_path = tmp_path / "line.db"
    with Database(production_path):
        with pytest.raises(ValueError, match="separate"):
            MaintenanceDatabase(
                production_path,
                production_database_path=production_path,
            )


def test_maintenance_models_validate_status_and_work_order_kind() -> None:
    order = MaintenanceWorkOrder(
        work_order_id="wo-1",
        machine_id="M01",
        work_type=WorkOrderType.PREVENTIVE,
        status=WorkOrderStatus.OPEN,
        plan_id="plan-1",
        scheduled_simulation_seconds=0,
        planned_duration_minutes=20,
    )
    started = order.transition_to(
        WorkOrderStatus.IN_PROGRESS,
        "2026-12-03T20:00:00+00:00",
    )
    completed = started.transition_to(
        WorkOrderStatus.COMPLETED,
        "2026-12-03T21:00:00+00:00",
    )

    assert completed.status is WorkOrderStatus.COMPLETED
    assert completed.started_at is not None
    assert completed.completed_at is not None
    with pytest.raises(InvalidTransitionError):
        completed.transition_to(WorkOrderStatus.OPEN, "2026-12-03T22:00:00+00:00")
    with pytest.raises(ValueError):
        WorkOrderStatus("WAITING")
    with pytest.raises(ValueError, match="preventive work orders"):
        MaintenanceWorkOrder(
            work_order_id="wo-invalid",
            machine_id="M01",
            work_type=WorkOrderType.PREVENTIVE,
            status=WorkOrderStatus.OPEN,
        )
    with pytest.raises(ValueError):
        PlanStatus("SCHEDULED")
    with pytest.raises(ValueError):
        RequestStatus("CLOSED")


def test_source_events_and_scheduled_occurrences_are_idempotent(tmp_path) -> None:
    service = MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
    )
    initial_history_count = len(service.list_history())
    first_request = service.create_corrective_request(
        machine_id="M01",
        summary="Unexpected vibration",
        source_event_id="fault-event-5",
        reported_by="operator-1",
    )
    replayed_request = service.create_corrective_request(
        machine_id="M01",
        summary="Replay of the same event",
        source_event_id="fault-event-5",
        reported_by="operator-1",
    )
    assert replayed_request.request_id == first_request.request_id
    assert len(service.list_corrective_requests()) == 1

    first_order = service.create_work_order(
        machine_id="M01",
        work_type=WorkOrderType.CORRECTIVE,
        request_id=first_request.request_id,
        actor_id="operator-1",
    )
    replayed_order = service.create_work_order(
        machine_id="M01",
        work_type=WorkOrderType.CORRECTIVE,
        request_id=first_request.request_id,
        actor_id="operator-1",
    )
    assert replayed_order.work_order_id == first_order.work_order_id
    assert len(service.list_work_orders()) == 1

    plan = service.create_preventive_plan(
        machine_id="M02",
        name="Visual inspection",
        estimated_duration_minutes=20,
    )
    active_plan = service.transition_preventive_plan(
        plan.plan_id,
        PlanStatus.ACTIVE,
        actor_id="maintenance-manager",
        simulation_seconds=0,
    )
    assert active_plan.status is PlanStatus.ACTIVE
    scheduled_order = service.create_work_order(
        machine_id="M02",
        work_type=WorkOrderType.PREVENTIVE,
        plan_id=plan.plan_id,
        scheduled_occurrence_id="M02:visual-inspection:2026-12-03",
        scheduled_simulation_seconds=0,
        planned_duration_minutes=20,
        actor_id="scheduler",
    )
    repeated_scheduled_order = service.create_work_order(
        machine_id="M02",
        work_type=WorkOrderType.PREVENTIVE,
        plan_id=plan.plan_id,
        scheduled_occurrence_id="M02:visual-inspection:2026-12-03",
        scheduled_simulation_seconds=0,
        planned_duration_minutes=20,
        actor_id="scheduler",
    )
    assert repeated_scheduled_order.work_order_id == scheduled_order.work_order_id
    assert len(service.list_work_orders()) == 2
    assert len(service.list_history()) - initial_history_count == 6

    with pytest.raises(DuplicateRecordError):
        service.create_corrective_request(
            machine_id="M02",
            summary="Conflicting event reuse",
            source_event_id="fault-event-5",
        )


def test_service_lifecycle_audits_transitions_and_computes_summary(tmp_path) -> None:
    service = MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
        clock=lambda: datetime(2026, 12, 3, 12, tzinfo=timezone.utc),
    )
    request = service.create_corrective_request(
        machine_id="M07",
        summary="Packaging sealer inspection",
        priority="HIGH",
        actor_id="operator-2",
    )
    order = service.create_work_order(
        machine_id="M07",
        work_type="CORRECTIVE",
        request_id=request.request_id,
        due_at=datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
        actor_id="operator-2",
    )
    technician = service.create_technician(
        technician_id="technician-completion-test",
        name="Completion Test Technician",
        actor_id="operator-2",
    )
    service.assign_technician(
        order.work_order_id,
        technician.technician_id,
        actor_id="operator-2",
    )
    started = service.transition_work_order(
        order.work_order_id,
        WorkOrderStatus.IN_PROGRESS,
        actor_id=technician.technician_id,
    )
    for item in service.list_work_order_checklist(order.work_order_id):
        service.record_checklist_result(
            item.checklist_item_id,
            "COMPLETED",
            completed_by=technician.technician_id,
        )
    completed = service.transition_work_order(
        order.work_order_id,
        WorkOrderStatus.COMPLETED,
        actor_id=technician.technician_id,
        completion_summary="Inspection complete",
        signoff_technician_id=technician.technician_id,
    )
    snapshot = service.dashboard_snapshot()

    assert started.started_at is not None
    assert completed.completed_at is not None
    assert snapshot["summary"] == {
        "upcoming": 0,
        "overdue": 0,
        "completed": 1,
        "active": 0,
    }
    history = service.list_history()
    transitions = [entry for entry in history if entry.action == "status_changed"]
    assert len(transitions) == 2
    assert all(
        entry.actor_id == technician.technician_id for entry in transitions
    )
    assert snapshot["machines"][6]["machine_id"] == "M07"


def test_maintenance_configuration_is_persisted_and_audited(tmp_path) -> None:
    service = MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
    )
    assert service.get_configuration("notification_window") is None

    service.set_configuration(
        "notification_window",
        "30",
        actor_id="maintenance-manager",
    )

    assert service.get_configuration("notification_window") == "30"
    history_id = service.list_history()[0].history_id
    assert service.list_history()[0].entity_type.value == "CONFIGURATION"
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with service.database.transaction() as connection:
            connection.execute(
                """
                UPDATE maintenance_activity_history
                SET action = 'rewritten' WHERE history_id = ?
                """,
                (history_id,),
            )
    with pytest.raises(ValueError, match="configuration key"):
        service.set_configuration(" ", "invalid", actor_id="maintenance-manager")


def test_dashboard_counts_all_due_and_active_work_orders(tmp_path) -> None:
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    service = MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
        clock=lambda: now,
    )
    for machine_id, due_at in (
        ("M01", datetime(2026, 12, 8, 12, tzinfo=timezone.utc)),
        ("M02", datetime(2026, 12, 2, 12, tzinfo=timezone.utc)),
    ):
        request = service.create_corrective_request(
            machine_id=machine_id,
            summary=f"Inspection for {machine_id}",
        )
        service.create_work_order(
            machine_id=machine_id,
            work_type=WorkOrderType.CORRECTIVE,
            request_id=request.request_id,
            due_at=due_at,
            actor_id="scheduler",
        )

    assert service.dashboard_snapshot()["summary"] == {
        "upcoming": 1,
        "overdue": 1,
        "completed": 0,
        "active": 2,
    }


def test_runtime_initializes_cmms_without_constructing_a_second_engine(
    tmp_path, monkeypatch
) -> None:
    constructed: list[ProductionEngine] = []

    class CountingEngine(ProductionEngine):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            constructed.append(self)

    monkeypatch.setattr("HMI.workers.ProductionEngine", CountingEngine)
    services = create_runtime_services(
        tmp_path / "production.db",
        maintenance_database_path=tmp_path / "cmms.db",
    )
    try:
        assert len(constructed) == 1
        assert services.engine is constructed[0]
        assert services.maintenance_service is not None
        assert services.maintenance_controller is not None
        assert services.maintenance_service.database.path != services.database.path.resolve()
        assert len(services.maintenance_service.list_machines()) == 7
    finally:
        services.database.close()


def test_cmms_database_failure_does_not_prevent_production_runtime(
    tmp_path,
) -> None:
    production_path = tmp_path / "production.db"
    services = create_runtime_services(
        production_path,
        maintenance_database_path=production_path,
    )
    try:
        assert isinstance(services.engine, ProductionEngine)
        assert services.maintenance_service is None
        assert "separate" in (services.maintenance_error or "")
        assert services.engine.status.value == "STOPPED"
    finally:
        services.database.close()
