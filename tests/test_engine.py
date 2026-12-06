"""Deterministic machine, pacing, controls, and production-flow tests."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from lampline.core.engine import (
    EngineStatus,
    ProductionEngine,
    ProductionOrderStatus,
)
from lampline.core.machine import (
    JobKind,
    MachineRuntime,
    RuntimeJob,
    RuntimeJobStatus,
)
from lampline.core.models import (
    ComponentType,
    Fault,
    FaultSeverity,
    LampVariant,
    MachineState,
)
from lampline.production.components import ComponentManufacturer
from lampline.production.final_testing import (
    FinalTestOutcome,
    OperationTestResult,
)
from lampline.production.inventory import InventoryManager
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.pacing import (
    M05_RELEASE_INTERVAL_SECONDS,
    ProductionPacing,
)
from lampline.production.stations import (
    COMPONENT_ROUTES,
    PRODUCTION_CONFIGURATION,
)
from lampline.storage.database import Database


class DeterministicClock:
    def __init__(self):
        self.current = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        value = self.current
        self.current += timedelta(microseconds=1)
        return value


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "engine.db")
    yield db
    db.close()


def engine_for(database, **kwargs):
    return ProductionEngine(database, clock=DeterministicClock(), **kwargs)


def configure_materials(engine, variant=LampVariant.BASIC):
    engine.inventory.receive_material("Assembly fastener", 1, unit="piece")
    engine.inventory.set_bom_requirements(
        f"assembly:{variant.value}", {"Assembly fastener": 1}
    )
    engine.inventory.receive_material("Carton", 1, unit="piece")
    engine.inventory.set_bom_requirements(
        f"packaging:{variant.value}", {"Carton": 1}
    )


def passing_final_results():
    return {
        operation.name: OperationTestResult(
            measured_values={"observation": f"recorded {operation.name}"},
            passed=True,
        )
        for operation in PRODUCTION_CONFIGURATION.station("M06").operations
    }


def complete_component_qc(engine):
    pending = engine.pending_component_inspections()
    assert len(pending) == len(ComponentType)
    for inspection in pending:
        engine.submit_component_inspection(inspection.batch_id, InspectionOutcome.PASS)


@pytest.mark.parametrize("station", PRODUCTION_CONFIGURATION.stations)
def test_all_seven_machine_runtimes_execute_configured_operation_sequences(station):
    runtime = MachineRuntime(station)
    manufacturer = ComponentManufacturer()
    route = next(
        (route for route in COMPONENT_ROUTES if route.machine_id == station.machine_id),
        None,
    )
    if route is None:
        kind = {
            "M05": JobKind.ASSEMBLY,
            "M06": JobKind.FINAL_TEST,
            "M07": JobKind.PACKAGING,
        }[station.machine_id]
        batch = None
    else:
        kind = JobKind.COMPONENT
        batch = manufacturer.create_batch(route.component)
    job = RuntimeJob(
        job_id=f"job-{station.machine_id}",
        order_id="order-1",
        machine_id=station.machine_id,
        kind=kind,
        operations=station.operations,
        component_type=None if route is None else route.component,
        status=RuntimeJobStatus.RUNNING,
    )
    if batch is not None:
        job.bind_component_batch(batch)
    runtime.enqueue(job)

    completed = runtime.advance_running(
        station.cycle_time_seconds,
        component_manufacturer=manufacturer,
    )

    assert completed == (job,)
    assert job.is_complete
    assert job.total_elapsed_seconds == station.cycle_time_seconds
    assert job.completed_operations == station.operations


def test_component_routes_run_in_parallel_and_wait_for_explicit_qc(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()

    active_component_jobs = [
        job
        for machine_id in ("M01", "M02", "M03", "M04")
        for job in engine.machine_jobs(machine_id)
        if job.status is RuntimeJobStatus.RUNNING
    ]
    assert len(active_component_jobs) == 4
    assert {job.machine_id for job in active_component_jobs} == {
        "M01", "M02", "M03", "M04"
    }

    engine.advance(10)

    assert all(
        engine.machine_jobs(machine_id)[0].total_elapsed_seconds == 10
        for machine_id in ("M01", "M02", "M03", "M04")
    )
    assert all(
        engine.machine_state(machine_id) is MachineState.RUNNING
        for machine_id in ("M01", "M02", "M03", "M04")
    )
    assert engine.pending_component_inspections() == ()
    assert all(engine.inventory.get_bin(component).quantity == 0 for component in ComponentType)
    assert engine.actual_output_count() == 0
    assert engine.get_order(order_id).status is ProductionOrderStatus.COMPONENTS_IN_PROGRESS


def test_machine_capacity_is_configurable_and_limited_to_one_through_four(database):
    engine = engine_for(database, machine_capacities={"M01": 2})
    engine.set_simulation_speed(1)
    engine.request_production(
        LampVariant.BASIC,
        quantity=2,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()

    running = [
        job
        for job in engine.machine_jobs("M01")
        if job.status is RuntimeJobStatus.RUNNING
    ]
    assert len(running) == 2
    with pytest.raises(ValueError, match="capacity"):
        engine_for(database, machine_capacities={"M01": 5})


def test_complete_flow_requires_explicit_quality_and_final_test_decisions(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    configure_materials(engine)
    engine.final_testing.configure_criteria(
        LampVariant.BASIC,
        {
            operation.name: {"profile": f"explicit {operation.name}"}
            for operation in PRODUCTION_CONFIGURATION.station("M06").operations
        },
    )
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Test carrier", "tracking": "TEST-1"},
    )
    engine.start()
    engine.advance(40)

    assert len(engine.pending_component_inspections()) == 4
    assert all(engine.inventory.get_bin(component).quantity == 0 for component in ComponentType)
    complete_component_qc(engine)
    assert engine.machine_jobs("M05")[-1].status is RuntimeJobStatus.RUNNING

    engine.advance(69)
    assert engine.machine_jobs("M06")[-1].status is RuntimeJobStatus.RUNNING
    engine.advance(45)
    assert len(engine.pending_final_tests()) == 1
    assert engine.actual_output_count() == 0
    assert engine.get_order(order_id).status is ProductionOrderStatus.WAITING_FINAL_TEST

    record = engine.submit_final_test_results(
        order_id, passing_final_results(), FinalTestOutcome.PASS
    )
    assert record.outcome is FinalTestOutcome.PASS
    assert engine.machine_jobs("M07")[-1].status is RuntimeJobStatus.RUNNING
    engine.advance(35)

    assert engine.actual_output_count() == 1
    assert engine.get_order(order_id).status is ProductionOrderStatus.PACKAGED
    assert len(engine.state_transitions("M05")) > 0
    assert any(event.event_type == "production.packaging_completed" for event in database.list_events())


def test_repairable_component_rework_returns_only_after_explicit_reinspection(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    configure_materials(engine)
    engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()
    engine.advance(40)

    pending = engine.pending_component_inspections()
    repaired_batch_id = pending[0].batch_id
    engine.submit_component_inspection(
        repaired_batch_id,
        InspectionOutcome.REWORK_REQUIRED,
        defect_description="Misaligned mounting hole",
        defect_reason="Hole alignment out of configured tolerance",
        repairable=True,
    )
    assert all(
        engine.inventory.get_bin(component).quantity == 0
        for component in ComponentType
    )
    engine.complete_component_rework(
        repaired_batch_id, "Re-drilled and deburred the mounting hole"
    )
    for inspection in engine.pending_component_inspections():
        engine.submit_component_inspection(
            inspection.batch_id, InspectionOutcome.PASS
        )

    assert len(engine.quality.inspection_history(repaired_batch_id)) == 2
    rework = engine.rework.rework_history(repaired_batch_id)
    assert len(rework) == 1
    assert rework[0].status.value == "COMPLETED"
    assert engine.inventory.get_bin(ComponentType.ALUMINIUM_BASE).quantity == 0
    assembly_job = engine.machine_jobs("M05")[-1]
    assert assembly_job.status is RuntimeJobStatus.RUNNING
    record = engine.assembly.get_assembly(assembly_job.subject_id)
    assert record.component_batch_ids[ComponentType.ALUMINIUM_BASE] == repaired_batch_id


@pytest.mark.parametrize(
    "outcome",
    [FinalTestOutcome.REWORK_REQUIRED, FinalTestOutcome.SCRAP_REQUIRED],
)
def test_failed_final_test_never_queues_packaging(database, outcome):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    configure_materials(engine)
    engine.final_testing.configure_criteria(
        LampVariant.BASIC,
        {
            operation.name: {"profile": f"explicit {operation.name}"}
            for operation in PRODUCTION_CONFIGURATION.station("M06").operations
        },
    )
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()
    engine.advance(40)
    complete_component_qc(engine)
    engine.advance(69)
    engine.advance(45)

    results = passing_final_results()
    failed_operation = PRODUCTION_CONFIGURATION.station("M06").operations[0].name
    results[failed_operation] = OperationTestResult(
        measured_values={"observation": "failed explicit check"},
        passed=False,
        defect_reason="Observed failure",
    )
    engine.submit_final_test_results(
        order_id, results, outcome, defect_reason="Observed failure"
    )

    assert engine.machine_jobs("M07") == ()
    assert engine.actual_output_count() == 0
    expected_status = (
        ProductionOrderStatus.WAITING_FINAL_REWORK
        if outcome is FinalTestOutcome.REWORK_REQUIRED
        else ProductionOrderStatus.SCRAPPED
    )
    assert engine.get_order(order_id).status is expected_status


def test_missing_material_and_full_bin_block_only_the_affected_route(database):
    inventory = InventoryManager(database, bin_capacity=1)
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)
    station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
    manufacturer.advance(batch, station.cycle_time_seconds)
    QualityControl(database).inspect(batch, InspectionOutcome.PASS)
    inventory.deposit(batch.batch_id, batch.component)

    engine = engine_for(database, inventory=inventory)
    engine.set_simulation_speed(1)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()
    assert engine.machine_state("M01") is MachineState.BLOCKED_WAITING
    assert engine.machine_state("M02") is MachineState.RUNNING

    inventory.consume_component(ComponentType.ALUMINIUM_BASE)
    engine.advance(0)
    engine.advance(40)
    complete_component_qc(engine)
    assert engine.get_order(order_id).status is ProductionOrderStatus.WAITING_ASSEMBLY_MATERIAL
    assert engine.machine_state("M05") is MachineState.BLOCKED_WAITING
    assert all(engine.inventory.get_bin(component).quantity == 1 for component in ComponentType)

    engine.inventory.receive_material("Assembly fastener", 1, unit="piece")
    engine.inventory.set_bom_requirements(
        "assembly:Basic", {"Assembly fastener": 1}
    )
    engine.advance(0)
    assert engine.machine_jobs("M05")[-1].status is RuntimeJobStatus.RUNNING


def test_pacing_hold_and_speed_adjustment_are_deterministic(database):
    engine = engine_for(database)
    assert engine.pacing.simulation_speed == 12
    assert engine.set_simulation_speed(2) == 2
    engine.start()
    assert engine.advance(3) == 6
    with pytest.raises(RuntimeError, match="only change while production is stopped"):
        engine.set_simulation_speed(3)

    before_hold = engine.simulation_time_seconds
    engine.hold()
    assert engine.status is EngineStatus.HELD
    assert engine.advance(100) == 0
    assert engine.simulation_time_seconds == before_hold
    assert all(
        engine.machine_state(machine_id) is MachineState.PAUSED
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )
    engine.resume()
    assert engine.status is EngineStatus.RUNNING
    engine.stop()
    assert engine.status is EngineStatus.STOPPED
    assert engine.set_simulation_speed(1) == 1


def test_pacing_release_interval_matches_target_and_speed_range():
    pacing = ProductionPacing()
    assert pacing.snapshot().target_lamps_per_hour == 10
    assert pacing.snapshot().release_interval_seconds == M05_RELEASE_INTERVAL_SECONDS
    assert pacing.may_release_m05()
    pacing.record_m05_release()
    assert not pacing.may_release_m05()
    assert pacing.advance(30, production_running=True) == 360
    assert pacing.may_release_m05()
    pacing.record_m05_release()
    with pytest.raises(ValueError, match="between"):
        pacing.set_speed(21, production_stopped=True)


def test_graceful_stop_finishes_current_operation_and_force_stop_records_work(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    (order_id,) = engine.request_production(
        LampVariant.SMART,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()
    engine.advance(1)
    engine.stop()
    assert engine.status is EngineStatus.STOPPING
    assert engine.advance(2) == 2
    assert engine.status is EngineStatus.STOPPING
    assert engine.advance(5) == 5
    assert engine.status is EngineStatus.STOPPED
    assert engine.machine_jobs("M01")[0].current_operation_index == 1
    assert engine.machine_jobs("M01")[0].status is RuntimeJobStatus.QUEUED

    engine.start()
    engine.advance(1)
    interruptions = engine.force_stop("safety interlock")
    assert len(interruptions) == 4
    assert all(item.reason == "safety interlock" for item in interruptions)
    assert engine.status is EngineStatus.RECOVERY_REQUIRED
    assert len(engine.interruptions(unresolved_only=True)) == 4
    with pytest.raises(RuntimeError, match="recovery"):
        engine.start()
    with pytest.raises(RuntimeError, match="recovery"):
        engine.reset()
    database.insert_fault(
        Fault(
            severity=FaultSeverity.WARNING,
            description="Unresolved test fault",
            code="TEST-FAULT",
            machine_id="M01",
        )
    )
    assert all(
        engine.machine_state(machine_id) is MachineState.BLOCKED_WAITING
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )

    for interruption in engine.interruptions(unresolved_only=True):
        assert engine.resolve_interruption(
            interruption.interruption_id,
            approved=True,
            operator_id="test-operator",
            inspection_notes="Inspected the interrupted operation; safe to resume.",
        )
    assert engine.status is EngineStatus.RUNNING
    engine.stop()
    engine.advance(20)
    assert engine.status is EngineStatus.STOPPED
    engine.reset()
    assert all(
        engine.machine_state(machine_id) is MachineState.IDLE
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )
    assert len(engine.interruptions(unresolved_only=True)) == 0
    assert len(engine.interruptions()) == 4
    assert [fault.code for fault in database.list_faults()] == ["TEST-FAULT"]
    assert engine.get_order(order_id) is not None


def test_unexpected_restart_requires_approval_before_resuming_multiple_jobs(tmp_path):
    path = tmp_path / "operator-recovery.db"
    database = Database(path)
    engine = engine_for(database)
    configure_materials(engine)
    engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Recovery test"},
    )
    engine.start()
    engine.advance(0.1)
    with database.read_connection() as connection:
        before = connection.execute(
            """
            SELECT job_id, operation_index, operation_elapsed_seconds,
                   total_elapsed_seconds
            FROM machine_runtime_jobs
            WHERE status = 'RUNNING'
            ORDER BY job_id
            """
        ).fetchall()
    assert len(before) == 4
    expected_progress = {
        row["job_id"]: (
            row["operation_index"],
            row["operation_elapsed_seconds"],
            row["total_elapsed_seconds"],
        )
        for row in before
    }
    database.close()

    for restart_number in range(2):
        database = Database(path)
        restored = engine_for(database)
        assert restored.status is EngineStatus.RECOVERY_REQUIRED
        pending = restored.interruption_recovery_items()
        assert len(pending) == 4
        with database.read_connection() as connection:
            jobs = connection.execute(
                "SELECT job_id, status FROM machine_runtime_jobs ORDER BY job_id"
            ).fetchall()
            events = connection.execute(
                """
                SELECT details_json FROM factory_events
                WHERE event_type = 'machine.interruption_startup_review'
                ORDER BY timestamp, event_id
                """
            ).fetchall()
            automatic_resumes = connection.execute(
                """
                SELECT COUNT(*) FROM factory_events
                WHERE event_type = 'machine.interruption_auto_recovery'
                    AND json_extract(details_json, '$.recovery_result') = 'RESUMED'
                """
            ).fetchone()[0]
            order_count = connection.execute(
                "SELECT COUNT(*) FROM production_orders"
            ).fetchone()[0]
        assert len(jobs) == 4
        assert {row["job_id"] for row in jobs} == set(expected_progress)
        assert all(
            row["status"] == RuntimeJobStatus.INTERRUPTED.value for row in jobs
        )
        assert order_count == 1
        assert automatic_resumes == 0
        recovery_events = [json.loads(row["details_json"]) for row in events]
        assert len(recovery_events) == len(expected_progress) * (restart_number + 1)
        latest = {
            event["job_id"]: event
            for event in recovery_events[-len(expected_progress) :]
        }
        for job_id, previous_progress in expected_progress.items():
            event = latest[job_id]
            assert event["machine_id"] in {"M01", "M02", "M03", "M04"}
            assert event["previous_progress"] == {
                "operation_index": previous_progress[0],
                "operation_elapsed_seconds": previous_progress[1],
                "total_elapsed_seconds": previous_progress[2],
            }
            assert event["recovery_result"] == "REQUIRES_OPERATOR"
        if restart_number == 0:
            database.close()
            database = Database(path)
            restored = engine_for(database)
            assert restored.status is EngineStatus.RECOVERY_REQUIRED
            assert len(restored.interruption_recovery_items()) == 4
            with database.read_connection() as connection:
                assert connection.execute(
                    "SELECT COUNT(*) FROM factory_events "
                    "WHERE event_type = 'machine.interruption_startup_review'"
                ).fetchone()[0] == 4
                assert connection.execute(
                    "SELECT COUNT(*) FROM machine_runtime_jobs "
                    "WHERE status = 'RUNNING'"
                ).fetchone()[0] == 0
            pending = restored.interruption_recovery_items()
        assert restored.status is EngineStatus.RECOVERY_REQUIRED
        for item in pending:
            restored.resolve_interruption(
                item.interruption_id,
                approved=True,
                operator_id="test-operator",
                inspection_notes="Inspected the persisted checkpoint before resuming.",
            )
        assert restored.status is EngineStatus.RUNNING
        database.close()


def test_unexpected_restart_with_conflicting_checkpoint_stays_blocked(database):
    engine = engine_for(database)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Recovery test"},
    )
    station = PRODUCTION_CONFIGURATION.station("M06")
    assert station is not None
    job = RuntimeJob(
        job_id="recovery-checkpoint-conflict",
        order_id=order_id,
        machine_id="M06",
        kind=JobKind.FINAL_TEST,
        operations=station.operations,
        subject_id="recovery-lamp",
        status=RuntimeJobStatus.RUNNING,
        operation_elapsed_seconds=1.0,
        total_elapsed_seconds=1.0,
        created_at=engine._now(),
    )
    interrupted_at = engine._now()
    with database.transaction() as connection:
        engine._insert_job(connection, job, interrupted_at)
        connection.execute(
            """
            UPDATE machine_runtime_jobs SET status = 'INTERRUPTED'
            WHERE job_id = ?
            """,
            (job.job_id,),
        )
        connection.execute(
            """
            UPDATE engine_runtime_state SET status = 'RUNNING'
            WHERE singleton_id = 1
            """
        )
        connection.execute(
            """
            INSERT INTO machine_interruption_records
                (interruption_id, job_id, order_id, machine_id, subject_id,
                 operation_index, operation_name, operation_elapsed_seconds,
                 total_elapsed_seconds, interrupted_at, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "recovery-checkpoint-conflict-interruption",
                job.job_id,
                order_id,
                "M06",
                "recovery-lamp",
                0,
                station.operations[0].name,
                1.0,
                2.0,
                interrupted_at.isoformat(),
                "engine restarted while work was active; inspection required",
            ),
        )
        connection.execute(
            """
            INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                "recovery-checkpoint-conflict-event",
                interrupted_at.isoformat(),
                "machine.process_restart_interrupted",
                json.dumps(
                    {
                        "interruption_id":
                            "recovery-checkpoint-conflict-interruption",
                        "job_id": job.job_id,
                    }
                ),
            ),
        )

    restored = engine_for(database)
    assert restored.status is EngineStatus.RECOVERY_REQUIRED
    assert restored.machine_jobs("M06") == ()
    interruption = restored.interruptions(unresolved_only=True)
    assert len(interruption) == 1
    with database.read_connection() as connection:
        job_status = connection.execute(
            "SELECT status FROM machine_runtime_jobs WHERE job_id = ?",
            (job.job_id,),
        ).fetchone()["status"]
        event = connection.execute(
            """
            SELECT details_json FROM factory_events
            WHERE event_type = 'machine.interruption_startup_review'
            """
        ).fetchone()
    assert job_status == RuntimeJobStatus.INTERRUPTED.value
    details = json.loads(event["details_json"])
    assert details["job_id"] == job.job_id
    assert details["machine_id"] == "M06"
    assert details["recovery_result"] == "BLOCKED"
    assert "conflicts with interruption snapshot" in details["reason"]


def test_force_stop_interruptions_are_not_automatically_resumed(tmp_path):
    path = tmp_path / "force-stop-recovery.db"
    database = Database(path)
    engine = engine_for(database)
    engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Recovery test"},
    )
    engine.start()
    engine.advance(0.1)
    interrupted = engine.force_stop("operator requested force stop")
    assert interrupted
    job_ids = {item.job_id for item in interrupted}
    database.close()

    database = Database(path)
    restored = engine_for(database)
    assert restored.status is EngineStatus.RECOVERY_REQUIRED
    assert {item.job_id for item in restored.interruptions(unresolved_only=True)} == job_ids
    with database.read_connection() as connection:
        assert connection.execute(
            """
            SELECT COUNT(*) FROM factory_events
            WHERE event_type = 'machine.interruption_auto_recovery'
            """
        ).fetchone()[0] == 0
        assert connection.execute(
            """
            SELECT COUNT(*) FROM machine_runtime_jobs
            WHERE status = 'RUNNING' OR status = 'QUEUED'
            """
        ).fetchone()[0] == 0
    database.close()


def test_individual_pause_finishes_operation_and_runtime_persists_on_reopen(tmp_path):
    path = tmp_path / "machine-persistence.db"
    with Database(path) as database:
        engine = engine_for(database)
        engine.set_simulation_speed(1)
        (order_id,) = engine.request_production(
            LampVariant.SMART,
            shipping_information={"carrier": "Test carrier"},
        )
        engine.start()
        engine.advance(1)
        engine.pause_machine("M01")
        engine.advance(3)
        paused = engine.machine_jobs("M01")[0]
        assert paused.status is RuntimeJobStatus.PAUSED
        assert paused.current_operation_index == 1
        assert paused.operation_elapsed_seconds == 0
        engine.resume("M01")
        assert engine.machine_state("M01") is MachineState.RUNNING
        engine.hold()

    with Database(path) as reopened:
        restored = engine_for(reopened)
        assert restored.status is EngineStatus.HELD
        assert restored.simulation_time_seconds == 4
        assert restored.get_order(order_id) is not None
        assert restored.machine_jobs("M01")[0].status is RuntimeJobStatus.PAUSED