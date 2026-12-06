"""Deterministic machine, pacing, controls, and production-flow tests."""

from datetime import datetime, timedelta, timezone
import json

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
from lampline.mes import MESService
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


def create_released_mes_order(database, engine):
    mes = MESService(database, engine)
    configure_materials(engine, LampVariant.BASIC)
    created_at = datetime.now(timezone.utc)
    customer = mes.create_customer(
        "Force Stop Customer",
        {"email": "force-stop@example.test"},
        created_at=created_at,
    )
    customer_order = mes.create_customer_order(
        customer.customer_id,
        created_at + timedelta(days=7),
        [{"variant": LampVariant.BASIC, "quantity": 1}],
        created_at=created_at,
    )
    mes.confirm_customer_order(customer_order.customer_order_id)
    (work_order,) = mes.generate_work_orders(customer_order.customer_order_id)
    mes.work_orders.set_planned_quantity(work_order.work_order_id, 1)
    mes.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )
    (engine_order_id,) = mes.release_work_order(
        work_order.work_order_id, authorized=True
    )
    return mes, customer_order, work_order, engine_order_id


ORPHAN_FINAL_TEST_ORDER_ID = "495d39b1-a75f-434c-bf54-96218981c2cc"
ORPHAN_FINAL_TEST_JOB_ID = "de37a12e-4999-4595-9260-b15164c8d8ff"
UNRELATED_INTERRUPTION_JOB_ID = "d057f2fb-534d-450f-a1d3-9560ee9edd91"


def seed_interrupted_m06_job(database, *, with_interruption_record):
    engine = engine_for(database)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    station = PRODUCTION_CONFIGURATION.station("M06")
    assert station is not None
    elapsed_before_operation = sum(
        operation.duration_seconds for operation in station.operations[:4]
    )
    with database.transaction() as connection:
        connection.execute(
            """
            INSERT INTO production_orders
                (order_id, variant, status, requested_at, updated_at,
                 shipping_information_json)
            VALUES (?, 'Smart', 'TESTING', ?, ?, '{}')
            """,
            (ORPHAN_FINAL_TEST_ORDER_ID, now, now),
        )
        connection.execute(
            """
            INSERT INTO machine_runtime_jobs
                (job_id, order_id, machine_id, job_type, component_type,
                 subject_id, status, operation_index, operation_elapsed_seconds,
                 total_elapsed_seconds, created_at, updated_at)
            VALUES (?, ?, 'M06', 'FINAL_TEST', NULL, ?, 'INTERRUPTED', 4, 0,
                    ?, ?, ?)
            """,
            (
                ORPHAN_FINAL_TEST_JOB_ID,
                ORPHAN_FINAL_TEST_ORDER_ID,
                ORPHAN_FINAL_TEST_JOB_ID,
                elapsed_before_operation,
                now,
                now,
            ),
        )
        connection.execute(
            "UPDATE machines SET state = ? WHERE machine_id = 'M06'",
            (MachineState.BLOCKED_WAITING.value,),
        )
        connection.execute(
            """
            INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
            VALUES (?, ?, 'machine.work_interrupted', ?)
            """,
            (
                "unrelated-interruption-event",
                now,
                json.dumps(
                    {
                        "job_id": UNRELATED_INTERRUPTION_JOB_ID,
                        "order_id": ORPHAN_FINAL_TEST_ORDER_ID,
                        "machine_id": "M06",
                    },
                    separators=(",", ":"),
                ),
            ),
        )
        if with_interruption_record:
            connection.execute(
                """
                INSERT INTO machine_interruption_records
                    (interruption_id, job_id, order_id, machine_id, subject_id,
                     operation_index, operation_name, operation_elapsed_seconds,
                     total_elapsed_seconds, interrupted_at, reason, resolved_at,
                     disposition, inspection_notes, fault_id)
                VALUES ('matching-interruption', ?, ?, 'M06', ?, 4, ?, 0, ?, ?,
                        'operator force stop', NULL, NULL, '', NULL)
                """,
                (
                    ORPHAN_FINAL_TEST_JOB_ID,
                    ORPHAN_FINAL_TEST_ORDER_ID,
                    ORPHAN_FINAL_TEST_JOB_ID,
                    station.operations[4].name,
                    elapsed_before_operation,
                    now,
                ),
            )
    return engine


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
    engine.advance(114)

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
    assert all(item.disposition == "ABORTED" for item in interruptions)
    assert engine.status is EngineStatus.STOPPED
    assert engine.machine_jobs("M01") == ()
    assert all(
        engine.machine_jobs(machine_id) == ()
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )
    assert engine.get_order(order_id).status is ProductionOrderStatus.ABORTED
    assert len(engine.interruptions(unresolved_only=True)) == 0
    database.insert_fault(
        Fault(
            severity=FaultSeverity.WARNING,
            description="Unresolved test fault",
            code="TEST-FAULT",
            machine_id="M01",
        )
    )
    assert all(
        engine.machine_state(machine_id) is MachineState.STOPPED
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )

    engine.reset()
    assert all(
        engine.machine_state(machine_id) is MachineState.IDLE
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )
    assert len(engine.interruptions(unresolved_only=True)) == 0
    assert [fault.code for fault in database.list_faults()] == ["TEST-FAULT"]
    assert engine.get_order(order_id) is not None


def test_force_stop_aborts_linked_jobs_without_deleting_mes_orders(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    mes, customer_order, work_order, engine_order_id = create_released_mes_order(
        database, engine
    )
    engine.start()
    engine.advance(1)

    engine.force_stop("linked force-stop regression")

    assert engine.get_order(engine_order_id).status is ProductionOrderStatus.ABORTED
    assert mes.get_customer_order(customer_order.customer_order_id) is not None
    assert mes.work_orders.get_work_order(work_order.work_order_id).status.value == "On Hold"
    tracking = mes.tracking.get_tracking(work_order.work_order_id)
    assert tracking.current_stage == "Aborted / unfinished"
    assert engine.machine_jobs("M01") == ()
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM mes_customer_orders WHERE customer_order_id = ?",
            (customer_order.customer_order_id,),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM mes_work_orders WHERE work_order_id = ?",
            (work_order.work_order_id,),
        ).fetchone()[0] == 1


def test_unexpected_database_close_recovers_running_jobs_as_interrupted(tmp_path):
    path = tmp_path / "unclean-shutdown.db"
    database = Database(path)
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"source": "unclean-shutdown-test"},
    )
    engine.start()
    assert engine.status is EngineStatus.RUNNING
    assert sum(
        job.status is RuntimeJobStatus.RUNNING
        for machine_id in ("M01", "M02", "M03", "M04")
        for job in engine.machine_jobs(machine_id)
    ) == 4
    engine.advance(5)

    database.close()

    with Database(path) as reopened:
        recovered = engine_for(reopened)
        assert recovered.status is EngineStatus.STOPPED
        assert recovered.get_order(order_id) is not None
        interruptions = recovered.interruptions()
        assert len(interruptions) == 4
        assert all(
            len(recovered.machine_jobs(machine_id)) == 1
            and recovered.machine_jobs(machine_id)[0].status
            is RuntimeJobStatus.QUEUED
            and recovered.machine_jobs(machine_id)[0].total_elapsed_seconds == 5
            for machine_id in ("M01", "M02", "M03", "M04")
        )
        assert recovered.get_order(order_id).status is ProductionOrderStatus.COMPONENTS_IN_PROGRESS
        assert all(
            item.disposition == "RESUMED" and item.resolved_at is not None
            for item in interruptions
        )
        recovered.start()
        recovered.advance(1)
        assert all(
            recovered.machine_jobs(machine_id)[0].total_elapsed_seconds == 6
            for machine_id in ("M01", "M02", "M03", "M04")
        )


@pytest.mark.parametrize("active_machine", ("M05", "M06"))
def test_force_stop_aborts_downstream_jobs_without_packaging(
    database, active_machine
):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    configure_materials(engine)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"source": f"force-stop-{active_machine}"},
    )
    engine.start()
    engine.advance(40)
    complete_component_qc(engine)
    if active_machine == "M06":
        engine.advance(69)
    assert any(
        item.status is RuntimeJobStatus.RUNNING
        for item in engine.machine_jobs(active_machine)
    )

    interruptions = engine.force_stop(f"force stop during {active_machine}")

    assert any(item.machine_id == active_machine for item in interruptions)
    assert engine.machine_jobs(active_machine) == ()
    assert engine.get_order(order_id).status is ProductionOrderStatus.ABORTED
    assert engine.actual_output_count() == 0
    engine.start()
    assert engine.status is EngineStatus.RUNNING
    assert engine.machine_jobs(active_machine) == ()
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM packaging_records"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM factory_events "
            "WHERE event_type = 'production.order_aborted'"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM machine_runtime_jobs "
            "WHERE order_id = ? AND status IN ('QUEUED', 'RUNNING', 'PAUSED')",
            (order_id,),
        ).fetchone()[0] == 0


def test_startup_reconciles_legacy_force_stop_without_resuming_order(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"source": "legacy-force-stop-recovery"},
    )
    engine.start()
    engine.advance(1)
    engine.force_stop("legacy operator force stop")

    with database.transaction() as connection:
        connection.execute(
            """
            UPDATE machine_interruption_records
            SET disposition = NULL, resolved_at = NULL
            WHERE order_id = ?
            """,
            (order_id,),
        )
        connection.execute(
            """
            UPDATE production_orders SET status = ?
            WHERE order_id = ?
            """,
            (ProductionOrderStatus.COMPONENTS_IN_PROGRESS.value, order_id),
        )

    recovered = engine_for(database)

    assert recovered.status is EngineStatus.STOPPED
    assert recovered.get_order(order_id).status is ProductionOrderStatus.ABORTED
    assert all(
        recovered.machine_jobs(machine_id) == ()
        for machine_id in ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
    )
    assert recovered.interruptions(unresolved_only=True) == ()
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM machine_interruption_records "
            "WHERE order_id = ? AND disposition = 'ABORTED' "
            "AND resolved_at IS NOT NULL",
            (order_id,),
        ).fetchone()[0] == 4
        assert connection.execute(
            "SELECT COUNT(*) FROM production_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM packaging_records"
        ).fetchone()[0] == 0


@pytest.mark.parametrize("with_interruption_record", [True, False])
def test_stale_interrupted_m06_final_test_is_aborted_before_scheduler_load(
    database, with_interruption_record
):
    seed_interrupted_m06_job(
        database, with_interruption_record=with_interruption_record
    )

    recovered = engine_for(database)

    assert recovered.status is EngineStatus.STOPPED
    assert recovered.get_order(ORPHAN_FINAL_TEST_ORDER_ID).status is ProductionOrderStatus.ABORTED
    assert recovered.machine_jobs("M06") == ()
    assert recovered.machine_state("M06") is MachineState.STOPPED
    interruptions = [
        item
        for item in recovered.interruptions()
        if item.job_id == ORPHAN_FINAL_TEST_JOB_ID
    ]
    assert len(interruptions) == 1
    assert interruptions[0].disposition == "ABORTED"
    assert interruptions[0].resolved_at is not None
    assert interruptions[0].operation_index == 4
    assert interruptions[0].operation_name == (
        PRODUCTION_CONFIGURATION.station("M06").operations[4].name
    )
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT status FROM machine_runtime_jobs WHERE job_id = ?",
            (ORPHAN_FINAL_TEST_JOB_ID,),
        ).fetchone()["status"] == RuntimeJobStatus.INTERRUPTED.value
        assert connection.execute(
            "SELECT COUNT(*) FROM packaging_records"
        ).fetchone()[0] == 0

    counts_before = (
        len(recovered.interruptions()),
        len(database.list_events()),
    )
    recovered._reconcile_stale_force_stops()
    assert (
        len(recovered.interruptions()),
        len(database.list_events()),
    ) == counts_before


def test_orphan_m06_recovery_holds_linked_mes_order_and_cannot_package(database):
    engine = engine_for(database)
    mes, customer_order, work_order, engine_order_id = create_released_mes_order(
        database, engine
    )
    now = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    station = PRODUCTION_CONFIGURATION.station("M06")
    assert station is not None
    elapsed_before_operation = sum(
        operation.duration_seconds for operation in station.operations[:4]
    )
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM machine_runtime_jobs WHERE order_id = ?",
            (engine_order_id,),
        )
        connection.execute(
            "UPDATE production_orders SET status = 'TESTING' WHERE order_id = ?",
            (engine_order_id,),
        )
        connection.execute(
            """
            INSERT INTO machine_runtime_jobs
                (job_id, order_id, machine_id, job_type, component_type,
                 subject_id, status, operation_index, operation_elapsed_seconds,
                 total_elapsed_seconds, created_at, updated_at)
            VALUES (?, ?, 'M06', 'FINAL_TEST', NULL, ?, 'INTERRUPTED', 4, 0,
                    ?, ?, ?)
            """,
            (
                ORPHAN_FINAL_TEST_JOB_ID,
                engine_order_id,
                ORPHAN_FINAL_TEST_JOB_ID,
                elapsed_before_operation,
                now,
                now,
            ),
        )
        connection.execute(
            "UPDATE machines SET state = ? WHERE machine_id = 'M06'",
            (MachineState.BLOCKED_WAITING.value,),
        )

    recovered = engine_for(database)
    assert recovered.get_order(engine_order_id).status is ProductionOrderStatus.ABORTED
    assert recovered.machine_state("M06") is MachineState.STOPPED
    assert mes.get_customer_order(customer_order.customer_order_id) is not None
    assert (
        mes.work_orders.get_work_order(work_order.work_order_id).status.value
        == "On Hold"
    )
    assert mes.tracking.get_tracking(work_order.work_order_id).current_stage == (
        "Aborted / unfinished"
    )
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT status FROM mes_production_queue WHERE work_order_id = ?",
            (work_order.work_order_id,),
        ).fetchone()["status"] == "ON_HOLD"
        assert connection.execute(
            "SELECT COUNT(*) FROM mes_work_order_status_history "
            "WHERE work_order_id = ? AND to_status = 'ON_HOLD' "
            "AND stage = 'Aborted / unfinished'",
            (work_order.work_order_id,),
        ).fetchone()[0] >= 1

    recovered.start()
    recovered.advance(10_000)
    assert recovered.get_order(engine_order_id).status is ProductionOrderStatus.ABORTED
    assert recovered.machine_jobs("M06") == ()
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM packaging_records",
        ).fetchone()[0] == 0


def test_clear_previous_orders_requires_safe_stop_and_preserves_history(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    configure_materials(engine)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"source": "clear-previous-orders"},
    )
    with pytest.raises(ValueError, match="confirmation"):
        engine.clear_previous_orders("CLEAR")

    engine.start()
    with pytest.raises(RuntimeError, match="STOPPED"):
        engine.clear_previous_orders("CLEAR ALL ORDERS")
    assert engine.get_order(order_id) is not None
    engine.force_stop("test cleanup")


def test_clear_previous_orders_removes_only_completed_standalone_orders(database):
    engine = engine_for(database)
    engine.set_simulation_speed(1)
    configure_materials(engine)
    engine.final_testing.configure_criteria(
        LampVariant.BASIC,
        {
            operation.name: {"profile": f"clear-history {operation.name}"}
            for operation in PRODUCTION_CONFIGURATION.station("M06").operations
        },
    )
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={"source": "clear-completed-order"},
    )
    engine.start()
    engine.advance(40)
    complete_component_qc(engine)
    engine.advance(69)
    engine.advance(45)
    engine.submit_final_test_results(
        order_id, passing_final_results(), FinalTestOutcome.PASS
    )
    engine.advance(35)
    assert engine.get_order(order_id).status is ProductionOrderStatus.PACKAGED
    engine.stop()
    assert engine.status is EngineStatus.STOPPED

    with database.read_connection() as connection:
        history_before = {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "component_quality_inspections",
                "final_test_records",
                "packaging_records",
                "material_transactions",
            )
        }
    count, blockers = engine.order_clear_status()
    assert (count, blockers) == (1, ())

    assert engine.clear_previous_orders("CLEAR ALL ORDERS") == 1

    assert engine.get_order(order_id) is None
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM production_orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM machine_runtime_jobs WHERE order_id = ?",
            (order_id,),
        ).fetchone()[0] == 0
        assert history_before == {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in history_before
        }
        assert connection.execute(
            "SELECT COUNT(*) FROM factory_events "
            "WHERE event_type = 'production.orders_cleared'"
        ).fetchone()[0] == 1


def test_clear_previous_orders_protects_mes_linked_customer_and_work_orders(database):
    engine = engine_for(database)
    mes, customer_order, work_order, engine_order_id = create_released_mes_order(
        database, engine
    )

    count, blockers = engine.order_clear_status()

    assert count == 0
    assert any("MES-linked orders" in blocker for blocker in blockers)
    with pytest.raises(RuntimeError, match="MES-linked orders"):
        engine.clear_previous_orders("CLEAR ALL ORDERS")
    assert engine.get_order(engine_order_id) is not None
    assert mes.get_customer_order(customer_order.customer_order_id) is not None
    assert mes.work_orders.get_work_order(work_order.work_order_id) is not None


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