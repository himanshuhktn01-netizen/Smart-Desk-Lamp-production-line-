"""Tests for persisted fault decisions and engine-mediated machine responses."""

from datetime import datetime, timedelta, timezone

import pytest

from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.models import (
    ComponentType,
    FaultSeverity,
    LampVariant,
    MachineState,
)
from lampline.core.machine import RuntimeJobStatus
from lampline.storage.database import Database


class DeterministicClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 11, 27, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        result = self.current
        self.current += timedelta(microseconds=1)
        return result


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "faults.db")
    yield db
    db.close()


def create_engine(database, *, authorize=None):
    return ProductionEngine(
        database,
        clock=DeterministicClock(),
        fault_authorize=authorize,
    )


def queue_one_lamp(engine):
    engine.set_simulation_speed(1)
    engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Fault test"},
    )
    engine.start()


def test_information_fault_auto_closes_without_changing_machine_state(database):
    engine = create_engine(database)
    engine.start()
    before = engine.machine_state("M01")

    fault = engine.fault_manager.report_fault(
        FaultSeverity.INFORMATION,
        "Operator notification",
        machine_id="M01",
        code="INFO-001",
    )

    assert fault.fault_id
    assert fault.timestamp.tzinfo is not None
    assert fault.notification_closed_at is not None
    assert fault.resolved_at is not None
    assert not fault.active
    assert engine.machine_state("M01") is before
    assert [item.action for item in engine.fault_manager.list_history(fault.fault_id)] == [
        "reported",
        "notification_auto_closed",
    ]


def test_warning_is_acknowledged_separately_and_machine_keeps_running(database):
    engine = create_engine(database)
    queue_one_lamp(engine)
    before_jobs = engine.machine_jobs("M01")
    warning = engine.fault_manager.report_fault(
        FaultSeverity.WARNING,
        "Operator attention needed",
        machine_id="M01",
        code="WARN-001",
    )

    acknowledged = engine.fault_manager.acknowledge_fault(
        warning.fault_id, "operator-7"
    )
    assert acknowledged.acknowledged_by == "operator-7"
    assert acknowledged.resolved_at is None
    assert acknowledged.active
    assert engine.machine_state("M01") is MachineState.RUNNING
    assert engine.machine_jobs("M01") == before_jobs
    with pytest.raises(ValueError, match="remain active"):
        engine.fault_manager.close_notification(warning.fault_id, "operator-7")

    resolved = engine.fault_manager.resolve_fault(
        warning.fault_id,
        "operator-7",
        inspection_notes="Guard repositioned and indicator checked",
    )
    assert resolved.resolved_at is not None
    assert not resolved.active
    assert engine.machine_state("M01") is MachineState.RUNNING


def test_duplicate_active_conditions_return_existing_record(database):
    engine = create_engine(database)
    first = engine.fault_manager.report_fault(
        FaultSeverity.WARNING,
        "Sensor signal intermittent",
        machine_id="M01",
        code="SENSOR-LOSS",
    )
    duplicate = engine.fault_manager.report_fault(
        FaultSeverity.WARNING,
        "Different wording for the same condition",
        machine_id="M01",
        code=" sensor-loss ",
    )
    other_machine = engine.fault_manager.report_fault(
        FaultSeverity.WARNING,
        "Sensor signal intermittent",
        machine_id="M02",
        code="SENSOR-LOSS",
    )

    assert duplicate.fault_id == first.fault_id
    assert other_machine.fault_id != first.fault_id
    assert len(engine.fault_manager.list_faults(active_only=True)) == 2


def test_repeated_condition_escalates_without_creating_duplicate_fault(database):
    engine = create_engine(database)
    queue_one_lamp(engine)
    warning = engine.fault_manager.report_fault(
        FaultSeverity.WARNING,
        "Clamp pressure fluctuating",
        machine_id="M01",
        code="CLAMP-PRESSURE",
    )
    critical = engine.fault_manager.report_fault(
        FaultSeverity.CRITICAL,
        "Clamp pressure below limit",
        machine_id="M01",
        code="CLAMP-PRESSURE",
    )

    assert critical.fault_id == warning.fault_id
    assert critical.severity is FaultSeverity.CRITICAL
    assert len(engine.fault_manager.list_faults(active_only=True)) == 1
    assert engine.machine_state("M01") is MachineState.RUNNING
    assert any(
        entry.action == "severity_escalated"
        for entry in engine.fault_manager.list_history(critical.fault_id)
    )


def test_critical_fault_finishes_operation_then_requires_admin_and_operator(database):
    def admin_authorizer(actor_id, permission):
        return actor_id == "admin-1" and permission == "fault.resolve.critical"

    engine = create_engine(database, authorize=admin_authorizer)
    queue_one_lamp(engine)
    engine.advance(1)
    fault = engine.fault_manager.report_fault(
        FaultSeverity.CRITICAL,
        "Clamp pressure below limit",
        machine_id="M01",
        code="CLAMP-PRESSURE",
    )
    assert engine.machine_state("M01") is MachineState.RUNNING
    assert engine.machine_jobs("M01")[0].operation_elapsed_seconds == 1
    with pytest.raises(PermissionError, match="administrator"):
        engine.fault_manager.resolve_fault(
            fault.fault_id,
            "operator-1",
            inspection_notes="Checked",
        )
    with pytest.raises(PermissionError, match="stay open"):
        engine.fault_manager.close_notification(fault.fault_id, "operator-1")

    engine.advance(3)
    assert engine.machine_state("M01") is MachineState.PAUSED
    assert engine.machine_jobs("M01")[0].status is RuntimeJobStatus.PAUSED
    assert engine.machine_state("M02") is MachineState.RUNNING

    resolved = engine.fault_manager.resolve_fault(
        fault.fault_id,
        "admin-1",
        inspection_notes="Pressure sensor inspected and reset",
    )
    assert resolved.resolved_at is not None
    assert resolved.requires_operator_recovery
    assert engine.machine_state("M01") is MachineState.PAUSED
    recovered = engine.fault_manager.resume_after_resolution(
        fault.fault_id, "operator-1"
    )
    assert recovered.recovery_completed_at is not None
    assert engine.machine_state("M01") is MachineState.RUNNING
    assert engine.machine_state("M02") is MachineState.RUNNING
    assert engine.status is EngineStatus.RUNNING


def test_critical_resolution_and_machine_hold_survive_database_reopen(tmp_path):
    path = tmp_path / "fault-recovery.db"

    def admin_authorizer(actor_id, permission):
        return actor_id == "admin-1" and permission == "fault.resolve.critical"

    with Database(path) as database:
        engine = create_engine(database, authorize=admin_authorizer)
        engine.start()
        fault = engine.fault_manager.report_fault(
            FaultSeverity.CRITICAL,
            "Spindle vibration",
            machine_id="M01",
            code="SPINDLE-VIBRATION",
        )
        engine.fault_manager.resolve_fault(
            fault.fault_id,
            "admin-1",
            inspection_notes="Bearing inspected",
        )
        duplicate = engine.fault_manager.report_fault(
            FaultSeverity.CRITICAL,
            "Repeated spindle vibration",
            machine_id="M01",
            code="SPINDLE-VIBRATION",
        )
        assert duplicate.fault_id == fault.fault_id

    with Database(path) as reopened:
        restored = create_engine(reopened, authorize=admin_authorizer)
        record = restored.fault_manager.get_fault(fault.fault_id)
        assert record is not None
        assert record.requires_operator_recovery
        assert restored.machine_state("M01") is MachineState.PAUSED
        restored.start()
        assert restored.machine_state("M01") is MachineState.PAUSED
        resumed = restored.fault_manager.resume_after_resolution(
            fault.fault_id, "operator-1"
        )
        assert resumed.recovery_completed_at is not None
        assert restored.machine_state("M01") is MachineState.IDLE


def test_reset_does_not_clear_unresolved_fault_or_machine_hold(database):
    engine = create_engine(database)
    engine.start()
    fault = engine.fault_manager.report_fault(
        FaultSeverity.CRITICAL,
        "Safety relay opened",
        machine_id="M01",
        code="SAFETY-RELAY",
    )
    engine.stop()
    engine.reset()

    persisted = engine.fault_manager.get_fault(fault.fault_id)
    assert persisted is not None
    assert persisted.active
    assert persisted.resolved_at is None
    assert engine.machine_state("M01") is MachineState.PAUSED


def test_emergency_interrupts_only_affected_machine_and_inspection_controls_restart(
    database,
):
    def admin_authorizer(actor_id, permission):
        return actor_id == "admin-1" and permission == "fault.resolve.emergency"

    engine = create_engine(database, authorize=admin_authorizer)
    queue_one_lamp(engine)
    engine.advance(1)
    fault = engine.fault_manager.report_fault(
        FaultSeverity.EMERGENCY,
        "Guard interlock opened",
        machine_id="M01",
        code="GUARD-OPEN",
        affected_components=(ComponentType.ALUMINIUM_BASE,),
    )

    assert engine.status is EngineStatus.RUNNING
    assert engine.machine_state("M01") is MachineState.FAULT
    assert engine.machine_state("M02") is MachineState.RUNNING
    assert engine.machine_jobs("M01")[0].status is RuntimeJobStatus.INTERRUPTED
    assert fault.notification_closed_at is None
    with pytest.raises(PermissionError, match="stay open"):
        engine.fault_manager.close_notification(fault.fault_id, "operator-1")
    assert any(
        item["component_type"] == ComponentType.ALUMINIUM_BASE.value
        for item in fault.affected_work
    )
    interruptions = engine.interruptions(unresolved_only=True)
    assert len(interruptions) == 1
    assert interruptions[0].fault_id == fault.fault_id
    assert interruptions[0].operation_name == "Loading"

    with pytest.raises(PermissionError, match="administrator"):
        engine.fault_manager.resolve_fault(
            fault.fault_id,
            "operator-1",
            inspection_notes="Guard checked",
            disposition="resume",
        )
    with pytest.raises(ValueError, match="disposition"):
        engine.fault_manager.resolve_fault(
            fault.fault_id,
            "admin-1",
            inspection_notes="Guard checked",
        )
    resolved = engine.fault_manager.resolve_fault(
        fault.fault_id,
        "admin-1",
        inspection_notes="Guard circuit inspected and safe to continue",
        disposition="resume",
    )
    assert resolved.requires_operator_recovery
    assert engine.interruptions(unresolved_only=True) == ()
    assert engine.machine_state("M01") is MachineState.FAULT

    recovered = engine.fault_manager.resume_after_resolution(
        fault.fault_id, "operator-1"
    )
    assert recovered.recovery_completed_at is not None
    assert engine.machine_state("M01") is MachineState.RUNNING
    assert engine.machine_jobs("M01")[0].status is RuntimeJobStatus.RUNNING
    assert engine.machine_jobs("M01")[0].total_elapsed_seconds == 1
    assert engine.machine_state("M02") is MachineState.RUNNING

