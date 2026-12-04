"""Safe production-engine and CMMS maintenance interlock regressions."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from CMMS.database import MaintenanceDatabase
from CMMS.database.schema import MIGRATION_2, MIGRATION_3, SCHEMA_STATEMENTS
from CMMS.errors import DuplicateRecordError
from CMMS.models import (
    ChecklistResult,
    MaintenanceExecutionStatus,
    WorkOrderStatus,
)
from CMMS.services.maintenance_service import MaintenanceService
from HMI.workers import HMIWorker, create_runtime_services
from lampline.core.engine import (
    EngineStatus,
    MaintenanceInterlockStatus,
    ProductionEngine,
)
from lampline.core.models import FaultSeverity, LampVariant, MachineState
from lampline.storage.database import Database


FIXED_TIME = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def _service(tmp_path) -> MaintenanceService:
    return MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
        clock=lambda: FIXED_TIME,
    )


def test_v3_maintenance_database_migrates_to_v4_without_losing_machine_data(
    tmp_path,
) -> None:
    path = tmp_path / "cmms-v3.db"
    connection = sqlite3.connect(path)
    for statement in SCHEMA_STATEMENTS:
        connection.execute(statement)
    connection.execute(
        """
        INSERT INTO maintenance_machines
            (machine_id, name, created_at, updated_at)
        VALUES ('M01', 'Original press name', 'created', 'updated')
        """
    )
    connection.execute("PRAGMA user_version = 1")
    for statement in MIGRATION_2:
        connection.execute(statement)
    connection.execute("PRAGMA user_version = 2")
    for statement in MIGRATION_3:
        connection.execute(statement)
    connection.execute("PRAGMA user_version = 3")
    connection.commit()
    connection.close()

    database = MaintenanceDatabase(
        path,
        production_database_path=tmp_path / "production.db",
    )
    with database.read_connection() as upgraded:
        assert upgraded.execute("PRAGMA user_version").fetchone()[0] == 4
        assert upgraded.execute(
            """
            SELECT name FROM maintenance_machines WHERE machine_id = 'M01'
            """
        ).fetchone()["name"] == "Original press name"
        assert upgraded.execute(
            """
            SELECT COUNT(*) FROM sqlite_master
            WHERE type = 'table' AND name = 'maintenance_engine_requests'
            """
        ).fetchone()[0] == 1


@pytest.mark.parametrize("machine_id", [f"M{index:02d}" for index in range(1, 8)])
def test_engine_maintenance_interlock_supports_all_machines(
    tmp_path, machine_id: str
) -> None:
    with Database(tmp_path / f"{machine_id}.db") as database:
        engine = ProductionEngine(database)
        status = engine.request_maintenance(machine_id, f"request-{machine_id}")

        assert status is MaintenanceInterlockStatus.READY_FOR_MAINTENANCE
        assert engine.machine_state(machine_id) is MachineState.MAINTENANCE
        engine.start()
        assert engine.machine_state(machine_id) is MachineState.MAINTENANCE

        released_state = engine.release_maintenance(
            machine_id, f"request-{machine_id}"
        )
        assert released_state is MachineState.IDLE
        assert engine.maintenance_request_id(machine_id) is None


def test_running_operation_finishes_before_machine_interlock_and_other_machines_run(
    tmp_path,
) -> None:
    with Database(tmp_path / "production.db") as database:
        engine = ProductionEngine(database)
        engine.set_simulation_speed(1)
        (order_id,) = engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Test"},
        )
        engine.start()
        active = next(
            job
            for job in engine.machine_jobs("M01")
            if job.status.value == "RUNNING"
        )
        operation = engine.configuration.station("M01").operations[
            active.current_operation_index
        ]
        assert engine.request_maintenance("M01", "pm-safe-boundary") is (
            MaintenanceInterlockStatus.WAITING_FOR_OPERATION
        )
        assert engine.machine_state("M01") is MachineState.RUNNING
        engine.advance(0.1)
        assert engine.machine_state("M01") is MachineState.RUNNING
        in_progress = next(
            job for job in engine.machine_jobs("M01") if job.order_id == order_id
        )
        assert in_progress.operation_elapsed_seconds > 0
        engine.hold()
        assert engine.machine_state("M01") is MachineState.PAUSED
        assert engine.request_maintenance("M01", "pm-safe-boundary") is (
            MaintenanceInterlockStatus.WAITING_FOR_OPERATION
        )
        engine.resume()

        engine.advance(operation.duration_seconds - in_progress.operation_elapsed_seconds)

        paused_for_maintenance = next(
            job for job in engine.machine_jobs("M01") if job.order_id == order_id
        )
        assert paused_for_maintenance.status.value == "QUEUED"
        assert paused_for_maintenance.current_operation_index == 1
        assert engine.machine_state("M01") is MachineState.MAINTENANCE
        assert all(
            job.status.value != "RUNNING" for job in engine.machine_jobs("M01")
        )
        assert any(
            job.status.value == "RUNNING" for job in engine.machine_jobs("M02")
        )
        assert any(
            event.event_type == "machine.operation_completed"
            and event.details.get("machine_id") == "M01"
            for event in database.list_events()
        )
        assert engine.get_order(order_id) is not None


def test_work_order_execution_lifecycle_validates_checklists_parts_and_signoff(
    tmp_path,
) -> None:
    service = _service(tmp_path)
    service.run_preventive_scheduler(0)
    work_order = next(
        order for order in service.list_work_orders() if order.machine_id == "M01"
    )
    request = service.request_engine_maintenance(
        work_order.work_order_id,
        simulation_seconds=0,
        actor_id="operator",
    )
    assert service.request_engine_maintenance(
        work_order.work_order_id,
        simulation_seconds=0,
        actor_id="operator",
    ) == request
    service.run_preventive_scheduler(7 * 24 * 60 * 60)
    next_occurrence = next(
        order
        for order in service.list_work_orders()
        if order.machine_id == "M01" and order.work_order_id != work_order.work_order_id
    )
    with pytest.raises(DuplicateRecordError, match="active maintenance request"):
        service.request_engine_maintenance(
            next_occurrence.work_order_id,
            simulation_seconds=7 * 24 * 60 * 60,
            actor_id="operator",
        )

    with Database(tmp_path / "production.db") as production:
        engine = ProductionEngine(production)
        disposition = engine.request_maintenance("M01", request.request_id)
        service.update_engine_maintenance_status(
            request.request_id, disposition.value
        )
        technician = service.list_technicians()[0]
        with pytest.raises(ValueError, match="assign an active"):
            service.start_engine_maintenance(
                work_order.work_order_id, actor_id="operator"
            )
        service.assign_technician(
            work_order.work_order_id,
            technician.technician_id,
            actor_id="operator",
        )
        service.start_engine_maintenance(
            work_order.work_order_id, actor_id="operator"
        )
        with pytest.raises(ValueError, match="checklist"):
            service.complete_engine_maintenance(
                work_order.work_order_id,
                completion_summary="Finished",
                inspection_findings="No defects",
                signoff_technician_id=technician.technician_id,
                actor_id=technician.technician_id,
            )

        for item in service.list_work_order_checklist(work_order.work_order_id):
            service.record_checklist_result(
                item.checklist_item_id,
                ChecklistResult.COMPLETED,
                completed_by=technician.technician_id,
            )
        part = service.create_spare_part(
            part_id="PHASE4-PART",
            name="Phase 4 test part",
            on_hand=1,
            compatible_machine_ids=("M01",),
            actor_id="operator",
        )
        reservation = service.reserve_spare_part(
            work_order.work_order_id,
            part.part_id,
            1,
            actor_id="operator",
        )
        with pytest.raises(ValueError, match="reserved"):
            service.complete_engine_maintenance(
                work_order.work_order_id,
                completion_summary="Finished",
                inspection_findings="No defects",
                signoff_technician_id=technician.technician_id,
                actor_id=technician.technician_id,
            )
        service.consume_spare_part(
            reservation.reservation_id,
            actor_id=technician.technician_id,
        )
        completed = service.complete_engine_maintenance(
            work_order.work_order_id,
            completion_summary="Finished",
            inspection_findings="No defects",
            signoff_technician_id=technician.technician_id,
            actor_id=technician.technician_id,
        )
        assert completed.status is WorkOrderStatus.COMPLETED
        pending_release = service.repository.get_engine_request(request.request_id)
        assert pending_release is not None
        assert pending_release.status is (
            MaintenanceExecutionStatus.COMPLETED_AWAITING_RELEASE
        )
        assert engine.machine_state("M01") is MachineState.MAINTENANCE
        assert engine.release_maintenance("M01", request.request_id) is (
            MachineState.STOPPED
        )
        released = service.mark_engine_maintenance_released(
            request.request_id, actor_id="operator"
        )
        assert released.status is MaintenanceExecutionStatus.RELEASED


@pytest.mark.parametrize(
    ("severity", "expected_state"),
    (
        (FaultSeverity.CRITICAL, MachineState.PAUSED),
        (FaultSeverity.EMERGENCY, MachineState.FAULT),
    ),
)
def test_fault_holds_are_not_bypassed_by_maintenance_release(
    tmp_path, severity: FaultSeverity, expected_state: MachineState
) -> None:
    with Database(tmp_path / f"{severity.value}.db") as database:
        engine = ProductionEngine(database)
        engine.fault_manager.report_fault(
            severity,
            f"{severity.value} safety fault",
            machine_id="M01",
            code=f"PHASE4-{severity.value}",
        )
        assert engine.request_maintenance("M01", f"fault-{severity.value}") is (
            MaintenanceInterlockStatus.BLOCKED_BY_FAULT
        )
        assert engine.machine_state("M01") is expected_state
        with pytest.raises(RuntimeError, match="fault"):
            engine.release_maintenance("M01", f"fault-{severity.value}")


def test_pending_interlock_is_replayed_after_runtime_restart(tmp_path) -> None:
    production_path = tmp_path / "production.db"
    maintenance_path = tmp_path / "cmms.db"
    service = MaintenanceService(
        maintenance_path,
        production_database_path=production_path,
        clock=lambda: FIXED_TIME,
    )
    service.run_preventive_scheduler(0)
    work_order = next(
        order for order in service.list_work_orders() if order.machine_id == "M01"
    )
    request = service.request_engine_maintenance(
        work_order.work_order_id,
        simulation_seconds=0,
        actor_id="operator",
    )
    with Database(production_path) as production:
        first_engine = ProductionEngine(production)
        (order_id,) = first_engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "restart-test"},
        )
        first_engine.start()
        assert first_engine.request_maintenance("M01", request.request_id) is (
            MaintenanceInterlockStatus.WAITING_FOR_OPERATION
        )

    runtime = create_runtime_services(
        production_path,
        maintenance_database_path=maintenance_path,
    )
    worker = HMIWorker(lambda: runtime)
    worker._services = runtime
    worker._reconcile_maintenance_interlocks(runtime)
    assert isinstance(runtime.engine, ProductionEngine)
    assert runtime.engine.status is EngineStatus.STOPPED
    assert runtime.engine.machine_state("M01") is MachineState.MAINTENANCE
    assert runtime.engine.maintenance_request_id("M01") == request.request_id
    assert runtime.engine.get_order(order_id) is not None
    with runtime.database.read_connection() as connection:
        assert connection.execute(
            """
            SELECT COUNT(*) FROM machine_runtime_jobs
            WHERE machine_id = 'M01' AND status = 'INTERRUPTED'
            """
        ).fetchone()[0] > 0
    assert any(
        interruption.machine_id == "M01" and interruption.order_id == order_id
        for interruption in runtime.engine.interruptions(unresolved_only=True)
    )
    assert runtime.maintenance_service is not None
    restored_requests = runtime.maintenance_service.list_engine_maintenance_requests(
        active_only=True
    )
    assert [item.request_id for item in restored_requests] == [request.request_id]
    assert runtime.engine.machine_available_capacity("M01") > 0
    runtime.engine.start()
    assert runtime.engine.machine_state("M01") is MachineState.MAINTENANCE
    assert all(
        job.status.value != "RUNNING"
        for job in runtime.engine.machine_jobs("M01")
    )
    with runtime.database.read_connection() as connection:
        table_names = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert "maintenance_engine_requests" not in table_names
    runtime.database.close()


def test_hmi_runtime_constructs_one_engine_shared_with_maintenance(
    monkeypatch, tmp_path
) -> None:
    instances: list[ProductionEngine] = []

    class CountingEngine(ProductionEngine):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            instances.append(self)

    monkeypatch.setattr("HMI.workers.ProductionEngine", CountingEngine)
    runtime = create_runtime_services(
        tmp_path / "production.db",
        maintenance_database_path=tmp_path / "cmms.db",
    )

    assert len(instances) == 1
    assert runtime.engine is instances[0]
    assert runtime.maintenance_controller is not None
    assert runtime.maintenance_controller.service is runtime.maintenance_service
    runtime.database.close()
