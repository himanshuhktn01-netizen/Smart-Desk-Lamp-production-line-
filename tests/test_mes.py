"""MES customer, work-order, scheduling, queue, and migration tests."""

from datetime import datetime, timedelta, timezone
from threading import Event, Thread

import pytest

from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.models import ComponentType, LampVariant, Machine
from lampline.mes import (
    CustomerPriority,
    MESService,
    PRODUCT_VARIANTS,
)
from lampline.production.final_testing import FinalTestOutcome, OperationTestResult
from lampline.production.inventory import InsufficientMaterialError
from lampline.production.quality import InspectionOutcome
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database, SCHEMA_VERSION
from lampline.storage.sqlite_driver import sqlite3
from lampline.work_orders import WorkOrderStatus


def clock_at(day: int = 1):
    def clock():
        return datetime(2026, 12, day, 8, 0, tzinfo=timezone.utc)
    return clock


@pytest.fixture
def mes(tmp_path):
    database = Database(tmp_path / "mes.db")
    engine = ProductionEngine(database, clock=clock_at())
    service = MESService(database, engine, clock=clock_at())
    yield database, engine, service
    database.close()


def make_confirmed_order(service, *, is_sample=False):
    customer = service.create_customer(
        "Test Customer",
        {"email": "test@example.com"},
        customer_id="customer-1",
        created_at=clock_at()(),
    )
    order = service.create_customer_order(
        customer.customer_id,
        clock_at(10)(),
        [
            {"variant": LampVariant.BASIC, "quantity": 2},
            {"variant": LampVariant.SMART, "quantity": 3},
            {"variant": LampVariant.PREMIUM, "quantity": 1},
        ],
        priority=CustomerPriority.HIGH,
        is_sample=is_sample,
        created_at=clock_at()(),
    )
    return service.confirm_customer_order(order.customer_order_id)


def configure_mes_manufacturing(engine, variant, *, quantity=1):
    engine.inventory.receive_material("Assembly material", 20 * quantity, unit="unit")
    engine.inventory.set_bom_requirements(
        f"assembly:{variant.value}", {"Assembly material": 1}
    )
    engine.inventory.set_bom_requirements(
        f"packaging:{variant.value}", {"Assembly material": 1}
    )
    engine.final_testing.configure_criteria(
        variant,
        {
            operation.name: {"variant": variant.value, "operation": operation.name}
            for operation in PRODUCTION_CONFIGURATION.station("M06").operations
        },
    )
    engine.set_simulation_speed(1)


def passing_final_test_results():
    return {
        operation.name: OperationTestResult(
            measured_values={"result": "pass"},
            passed=True,
        )
        for operation in PRODUCTION_CONFIGURATION.station("M06").operations
    }


def complete_mes_order(engine, service):
    engine.start()
    engine.advance(100)
    for batch in engine.pending_component_inspections():
        engine.submit_component_inspection(batch.batch_id, InspectionOutcome.PASS)
    engine.advance(250)
    for pending in engine.pending_final_tests():
        engine.submit_final_test_results(
            pending.order_id,
            passing_final_test_results(),
            FinalTestOutcome.PASS,
        )
    engine.advance(250)
    service.tracking.process_factory_events()


def test_three_variants_have_complete_feature_definitions():
    assert set(PRODUCT_VARIANTS) == set(LampVariant)
    basic = PRODUCT_VARIANTS[LampVariant.BASIC].features
    smart = PRODUCT_VARIANTS[LampVariant.SMART].features
    premium = PRODUCT_VARIANTS[LampVariant.PREMIUM].features
    assert "USB-C power input" in basic
    assert "Touch ON/OFF" in smart
    assert "Internal rechargeable lithium-ion battery" in premium
    assert "Portable operation" in premium


def test_manual_multiple_variant_customer_order_and_validation(mes):
    _database, _engine, service = mes
    order = make_confirmed_order(service)
    assert len(order.lines) == 3
    assert order.status.value == "Confirmed"
    assert order.priority is CustomerPriority.HIGH

    with pytest.raises(ValueError, match="ordered quantity"):
        service.create_customer_order(
            "missing",
            clock_at(10)(),
            [{"variant": "Basic", "quantity": 0}],
        )


def test_sample_orders_are_marked_demo_and_idempotent(mes):
    _database, _engine, service = mes
    first = service.generate_sample_orders(3)
    second = service.generate_sample_orders(3)
    assert len(first) == 3
    assert all(order.is_sample for order in second)
    assert tuple(order.customer_order_id for order in first) == tuple(
        order.customer_order_id for order in second
    )


def test_customer_order_edit_cancel_and_history(mes):
    _database, _engine, service = mes
    customer = service.create_customer(
        "Editing Customer",
        {"phone": "555-0100"},
        customer_id="edit-customer",
        created_at=clock_at()(),
    )
    order = service.create_customer_order(
        customer.customer_id,
        clock_at(10)(),
        [{"variant": "Basic", "quantity": 2}],
        created_at=clock_at()(),
    )
    edited = service.edit_customer_order(
        order.customer_order_id,
        lines=[{"variant": LampVariant.SMART, "quantity": 4}],
        notes="Edited",
    )
    assert edited.lines[0].variant is LampVariant.SMART
    assert edited.lines[0].ordered_quantity == 4
    confirmed = service.confirm_customer_order(order.customer_order_id)
    with pytest.raises(ValueError, match="only draft"):
        service.edit_customer_order(order.customer_order_id, notes="No longer allowed")
    cancelled = service.cancel_customer_order(confirmed.customer_order_id)
    assert cancelled.status.value == "Cancelled"
    assert len(service.list_customer_orders()) >= 1


def test_work_order_generation_duplicates_quantities_and_status_transitions(mes):
    _database, _engine, service = mes
    order = make_confirmed_order(service)
    first = service.generate_work_orders(order.customer_order_id)
    second = service.generate_work_orders(order.customer_order_id)
    assert len(first) == 3
    assert tuple(work.work_order_id for work in first) == tuple(
        work.work_order_id for work in second
    )
    quantities = {
        work.variant: work.ordered_quantity
        for work in first
    }
    assert quantities == {
        LampVariant.BASIC: 2,
        LampVariant.SMART: 3,
        LampVariant.PREMIUM: 1,
    }
    work = first[0]
    with pytest.raises(ValueError, match="planned quantity"):
        service.work_orders.set_planned_quantity(work.work_order_id, 99)
    work = service.work_orders.transition(work.work_order_id, WorkOrderStatus.QUEUED)
    work = service.work_orders.transition(work.work_order_id, WorkOrderStatus.ON_HOLD)
    work = service.work_orders.transition(work.work_order_id, WorkOrderStatus.QUEUED)
    assert work.status is WorkOrderStatus.QUEUED


def test_scheduling_queue_priority_hold_release_and_engine_interface(mes):
    _database, engine, service = mes
    order = make_confirmed_order(service)
    work_orders = service.generate_work_orders(order.customer_order_id)
    work = work_orders[0]

    with pytest.raises(PermissionError):
        service.add_confirmed_work_order_to_queue(work.work_order_id)
    entry = service.add_confirmed_work_order_to_queue(
        work.work_order_id,
        planned_start_at=clock_at(5)(),
        authorized=True,
    )
    assert entry.queue_position == 1
    assert entry.priority is CustomerPriority.HIGH
    assert entry.priority is order.priority

    held = service.hold_queue_entry(work.work_order_id, authorized=True)
    assert held.status.value == "On Hold"
    released = service.release_queue_entry(work.work_order_id, authorized=True)
    assert released.status.value == "Queued"

    rescheduled = service.change_schedule(
        work.work_order_id,
        clock_at(6)(),
        authorized=True,
    )
    assert rescheduled.planned_start_at == clock_at(6)()
    assert engine.status is EngineStatus.STOPPED
    assert service.schedule_due_queue(
        now=clock_at(7)(),
        authorized=True,
    ) == ()
    assert engine.list_orders() == ()


def test_persistence_and_migration_preserve_existing_production(tmp_path):
    path = tmp_path / "mes-migration.db"
    work_order_id = None
    with Database(path) as database:
        database.insert_machine(
            Machine(machine_id="M01", name="Aluminium Base")
        )
        engine = ProductionEngine(database, clock=clock_at())
        service = MESService(database, engine, clock=clock_at())
        customer = service.create_customer(
            "Migration Customer",
            {"email": "migration@example.test"},
            customer_id="migration-customer",
            created_at=clock_at()(),
        )
        order = service.create_customer_order(
            customer.customer_id,
            clock_at(10)(),
            [{"variant": LampVariant.BASIC, "quantity": 1}],
            customer_order_id="migration-order",
            created_at=clock_at()(),
        )
        service.confirm_customer_order(order.customer_order_id)
        (work_order,) = service.generate_work_orders(order.customer_order_id)
        work_order_id = work_order.work_order_id

    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DROP TABLE engine_control_endpoint")
        connection.execute("DROP INDEX idx_engine_release_requests_status")
        connection.execute("DROP TABLE engine_release_requests")
        connection.execute("DROP TABLE mes_next_order_workflows")
        connection.execute("DROP INDEX idx_mes_customer_order_history")
        connection.execute("DROP TABLE mes_customer_order_status_history")
        connection.execute(
            "ALTER TABLE mes_customer_orders DROP COLUMN completion_at"
        )
        connection.execute("DROP INDEX idx_production_orders_request_key")
        connection.execute("ALTER TABLE production_orders DROP COLUMN request_key")
        for table in (
            "mes_processed_factory_events",
            "mes_product_genealogy",
            "mes_work_order_status_history",
            "mes_work_order_tracking",
            "mes_engine_order_links",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("PRAGMA user_version = 6")
        connection.commit()
    finally:
        connection.close()

    with Database(path) as reopened:
        assert reopened.get_machine("M01") is not None
        with reopened.read_connection() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert connection.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type = 'table' AND name LIKE 'mes_%'"
            ).fetchone()[0] == 12
            tracking = connection.execute(
                "SELECT customer_order_id, current_stage FROM mes_work_order_tracking "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            assert tracking["customer_order_id"] == "migration-order"
            assert tracking["current_stage"] == "Draft"


def test_authorized_release_links_engine_orders_without_starting_engine(mes):
    database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.BASIC
    )
    configure_mes_manufacturing(engine, work_order.variant, quantity=2)
    service.work_orders.set_planned_quantity(work_order.work_order_id, 2)
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )

    with pytest.raises(PermissionError):
        service.release_work_order(work_order.work_order_id)
    assert engine.list_orders() == ()

    engine_order_ids = service.release_work_order(
        work_order.work_order_id, authorized=True
    )
    assert len(engine_order_ids) == 2
    assert engine.status is EngineStatus.STOPPED
    assert all(engine.get_order(order_id) is not None for order_id in engine_order_ids)
    with database.read_connection() as connection:
        links = connection.execute(
            "SELECT engine_order_id FROM mes_engine_order_links "
            "WHERE work_order_id = ? ORDER BY engine_order_id",
            (work_order.work_order_id,),
        ).fetchall()
    assert {row["engine_order_id"] for row in links} == set(engine_order_ids)
    assert all(
        engine.get_order(order_id).shipping_information["customer_order_id"]
        == order.customer_order_id
        for order_id in engine_order_ids
    )


def test_concurrent_authorized_release_is_idempotent(mes):
    database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.BASIC
    )
    service.work_orders.set_planned_quantity(work_order.work_order_id, 1)
    configure_mes_manufacturing(engine, work_order.variant)
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )

    request_started = Event()
    allow_first_request = Event()
    first_result = []
    first_error = []

    def release_first():
        worker_database = Database(database.path)
        try:
            worker_engine = ProductionEngine(worker_database, clock=clock_at())
            original_request = worker_engine.request_production

            def blocked_request(*args, **kwargs):
                request_started.set()
                if not allow_first_request.wait(timeout=10):
                    raise TimeoutError(
                        "test did not release the first engine request"
                    )
                return original_request(*args, **kwargs)

            worker_engine.request_production = blocked_request
            worker_service = MESService(
                worker_database, worker_engine, clock=clock_at()
            )
            first_result.extend(
                worker_service.release_work_order(
                    work_order.work_order_id, authorized=True
                )
            )
        except Exception as error:
            first_error.append(error)
        finally:
            worker_database.close()

    thread = Thread(target=release_first)
    thread.start()
    assert request_started.wait(timeout=10), repr(first_error)
    try:
        second_service = MESService(database, engine, clock=clock_at())
        second_ids = second_service.release_work_order(
            work_order.work_order_id, authorized=True
        )
    finally:
        allow_first_request.set()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert not first_error
    assert tuple(first_result) == second_ids
    assert len(engine.list_orders()) == 1
    assert service.work_orders.get_work_order(
        work_order.work_order_id
    ).engine_order_ids == second_ids


def test_version_four_main_database_migrates_without_production_data_loss(tmp_path):
    path = tmp_path / "main-v4-migration.db"
    with Database(path) as database:
        database.insert_machine(Machine(machine_id="M01", name="Aluminium Base"))
        engine = ProductionEngine(database, clock=clock_at())
        (order_id,) = engine.request_production(
            LampVariant.BASIC,
            shipping_information={"source": "legacy-main-order"},
        )
        event_ids = {event.event_id for event in database.list_events()}

    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DROP INDEX idx_production_orders_request_key")
        connection.execute("ALTER TABLE production_orders DROP COLUMN request_key")
        connection.execute("DROP TABLE engine_control_endpoint")
        connection.execute("DROP INDEX idx_engine_release_requests_status")
        connection.execute("DROP TABLE engine_release_requests")
        connection.execute("DROP TABLE mes_next_order_workflows")
        connection.execute("DROP INDEX idx_mes_customer_order_history")
        connection.execute("DROP TABLE mes_customer_order_status_history")
        connection.execute(
            "ALTER TABLE mes_customer_orders DROP COLUMN completion_at"
        )
        connection.execute("DROP INDEX idx_fault_active_condition")
        connection.execute("DROP INDEX idx_fault_action_history_fault")
        connection.execute("DROP INDEX idx_machine_interruptions_fault")
        connection.execute("DROP TABLE fault_action_history")
        connection.execute(
            "ALTER TABLE machine_interruption_records DROP COLUMN fault_id"
        )
        for column in (
            "recovery_completed_at",
            "affected_work_json",
            "resolution_disposition",
            "resolution_notes",
            "resolved_at",
            "resolved_by",
            "notification_closed_at",
            "acknowledged_at",
            "acknowledged_by",
            "condition_key",
        ):
            connection.execute(f"ALTER TABLE fault_records DROP COLUMN {column}")
        connection.execute("PRAGMA user_version = 4")
        connection.commit()
    finally:
        connection.close()

    with Database(path) as migrated:
        restored = ProductionEngine(migrated, clock=clock_at())
        assert restored.get_order(order_id) is not None
        assert len(restored.machine_jobs("M01")) == 1
        assert {event.event_id for event in migrated.list_events()} == event_ids
        with migrated.read_connection() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
            assert connection.execute(
                "SELECT COUNT(*) FROM mes_work_orders"
            ).fetchone()[0] == 0


@pytest.mark.parametrize("variant", list(LampVariant))
def test_variant_material_requirements_and_genealogy_use_configured_boms(
    tmp_path, variant
):
    path = tmp_path / f"{variant.value}-mes-genealogy.db"
    with Database(path) as database:
        engine = ProductionEngine(database, clock=clock_at())
        service = MESService(database, engine, clock=clock_at())
        customer = service.create_customer(
            "Genealogy Customer",
            {"email": "genealogy@example.test"},
            customer_id=f"customer-{variant.value}",
            created_at=clock_at()(),
        )
        order = service.create_customer_order(
            customer.customer_id,
            clock_at(10)(),
            [{"variant": variant, "quantity": 1}],
            customer_order_id=f"order-{variant.value}",
            created_at=clock_at()(),
        )
        service.confirm_customer_order(order.customer_order_id)
        (work_order,) = service.generate_work_orders(order.customer_order_id)
        configure_mes_manufacturing(engine, variant)

        materials = service.manufacturing_material_requirements(variant)
        assert materials[f"assembly:{variant.value}"] == {"Assembly material": 1}
        assert materials[f"packaging:{variant.value}"] == {"Assembly material": 1}
        service.add_confirmed_work_order_to_queue(
            work_order.work_order_id, authorized=True
        )
        (engine_order_id,) = service.release_work_order(
            work_order.work_order_id, authorized=True
        )
        complete_mes_order(engine, service)

        assert service.tracking.process_factory_events() == 0
        tracking = service.tracking.get_tracking(work_order.work_order_id)
        assert tracking.actual_completed_quantity == 1
        assert tracking.remaining_quantity == 0
        assert tracking.status is WorkOrderStatus.COMPLETED
        assert tracking.completion_at is not None
        jobs = [
            job for job in engine.machine_jobs("M05")
            if job.order_id == engine_order_id
        ]
        lamp_id = jobs[-1].subject_id
        genealogy = service.tracking.get_genealogy(lamp_id)
        assert genealogy.customer_order_id == order.customer_order_id
        assert genealogy.work_order_id == work_order.work_order_id
        assert genealogy.engine_order_id == engine_order_id
        assert genealogy.variant is variant
        assert set(genealogy.component_batch_ids) == set(ComponentType)
        assert genealogy.final_test_history[-1].outcome is FinalTestOutcome.PASS
        assert service.tracking.get_genealogy_by_work_order(
            work_order.work_order_id
        ) == (genealogy,)
        assert service.tracking.get_genealogy_by_customer_order(
            order.customer_order_id
        ) == (genealogy,)
        assert service.tracking.get_tracking(
            work_order.work_order_id
        ).production_start_at is not None

        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE mes_product_genealogy SET variant = ? WHERE lamp_id = ?",
                    (variant.value, lamp_id),
                )


def test_final_product_rework_is_tracked_and_kept_in_genealogy(mes):
    _database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.BASIC
    )
    service.work_orders.set_planned_quantity(work_order.work_order_id, 1)
    configure_mes_manufacturing(engine, work_order.variant)
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )
    (engine_order_id,) = service.release_work_order(
        work_order.work_order_id, authorized=True
    )

    engine.start()
    engine.advance(100)
    for batch in engine.pending_component_inspections():
        engine.submit_component_inspection(batch.batch_id, InspectionOutcome.PASS)
    engine.advance(250)
    pending = engine.pending_final_tests()
    assert len(pending) == 1
    failed_results = passing_final_test_results()
    first_operation = next(iter(failed_results))
    failed_results[first_operation] = OperationTestResult(
        measured_values={"result": "fail"},
        passed=False,
        defect_reason="Deterministic final rework",
    )
    engine.submit_final_test_results(
        engine_order_id,
        failed_results,
        FinalTestOutcome.REWORK_REQUIRED,
        defect_reason="Deterministic final rework",
    )
    engine.resubmit_after_final_rework(engine_order_id)
    engine.advance(100)
    pending = engine.pending_final_tests()
    assert len(pending) == 1
    engine.submit_final_test_results(
        engine_order_id,
        passing_final_test_results(),
        FinalTestOutcome.PASS,
    )
    engine.advance(100)

    tracking = service.tracking.get_tracking(work_order.work_order_id)
    assert tracking.actual_completed_quantity == 1
    assert tracking.rejected_quantity == 1
    assert tracking.reworked_quantity == 1
    assert tracking.scrapped_quantity == 0
    assembly_job = next(
        job
        for job in engine.machine_jobs("M05")
        if job.order_id == engine_order_id
    )
    genealogy = service.tracking.get_genealogy(assembly_job.subject_id)
    assert tuple(record.outcome for record in genealogy.final_test_history) == (
        FinalTestOutcome.REWORK_REQUIRED,
        FinalTestOutcome.PASS,
    )


def test_tracking_and_genealogy_persist_after_database_reopen(tmp_path):
    path = tmp_path / "mes-reopen.db"
    variant = LampVariant.PREMIUM
    with Database(path) as database:
        engine = ProductionEngine(database, clock=clock_at())
        service = MESService(database, engine, clock=clock_at())
        customer = service.create_customer(
            "Persistent Customer",
            {"email": "persistent@example.test"},
            customer_id="persistent-customer",
            created_at=clock_at()(),
        )
        order = service.create_customer_order(
            customer.customer_id,
            clock_at(10)(),
            [{"variant": variant, "quantity": 1}],
            customer_order_id="persistent-order",
            created_at=clock_at()(),
        )
        service.confirm_customer_order(order.customer_order_id)
        (work_order,) = service.generate_work_orders(order.customer_order_id)
        configure_mes_manufacturing(engine, variant)
        service.add_confirmed_work_order_to_queue(
            work_order.work_order_id, authorized=True
        )
        (engine_order_id,) = service.release_work_order(
            work_order.work_order_id, authorized=True
        )
        complete_mes_order(engine, service)
        assembly_job = next(
            job
            for job in engine.machine_jobs("M05")
            if job.order_id == engine_order_id
        )
        lamp_id = assembly_job.subject_id
        expected = service.tracking.get_tracking(work_order.work_order_id)

    with Database(path) as reopened:
        engine = ProductionEngine(reopened, clock=clock_at())
        service = MESService(reopened, engine, clock=clock_at())
        actual = service.tracking.get_tracking(work_order.work_order_id)
        genealogy = service.tracking.get_genealogy(lamp_id)
        assert actual == expected
        assert genealogy.lamp_id == lamp_id
        assert genealogy.customer_order_id == order.customer_order_id
        assert genealogy.work_order_id == work_order.work_order_id
        assert genealogy.engine_order_id == engine_order_id


def test_missing_purchased_electronic_material_blocks_mes_release(mes):
    _database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.SMART
    )
    engine.inventory.set_bom_requirements(
        "assembly:Smart", {"PCBs": 2, "LEDs": 1}
    )
    engine.inventory.receive_material("LEDs", 3, unit="unit")
    engine.inventory.set_bom_requirements(
        "packaging:Smart", {"Carton": 1}
    )
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )

    with pytest.raises(InsufficientMaterialError, match="PCBs"):
        service.release_work_order(work_order.work_order_id, authorized=True)
    assert not work_order.engine_order_ids
    assert engine.list_orders() == ()


def test_partial_packaging_counts_only_real_finished_lamps(mes):
    _database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.BASIC
    )
    service.work_orders.set_planned_quantity(work_order.work_order_id, 2)
    configure_mes_manufacturing(engine, work_order.variant, quantity=2)
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )
    engine_order_ids = service.release_work_order(
        work_order.work_order_id, authorized=True
    )
    engine.start()
    engine.advance(100)
    for batch in engine.pending_component_inspections():
        engine.submit_component_inspection(batch.batch_id, InspectionOutcome.PASS)
    engine.advance(600)
    pending = engine.pending_final_tests()
    assert len(pending) == 2
    engine.submit_final_test_results(
        pending[0].order_id,
        passing_final_test_results(),
        FinalTestOutcome.PASS,
    )
    engine.advance(100)

    tracking = service.tracking.get_tracking(work_order.work_order_id)
    assert tracking.engine_order_ids == engine_order_ids
    assert tracking.actual_completed_quantity == 1
    assert tracking.remaining_quantity == 1
    assert tracking.status is WorkOrderStatus.IN_PROGRESS
    assert tracking.completion_at is None

    engine.submit_final_test_results(
        pending[1].order_id,
        passing_final_test_results(),
        FinalTestOutcome.PASS,
    )
    engine.advance(100)
    tracking = service.tracking.get_tracking(work_order.work_order_id)
    assert tracking.actual_completed_quantity == 2
    assert tracking.remaining_quantity == 0
    assert tracking.status is WorkOrderStatus.COMPLETED


def test_work_order_hold_interruption_event_and_duplicate_processing(mes):
    _database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.BASIC
    )
    service.work_orders.set_planned_quantity(work_order.work_order_id, 1)
    configure_mes_manufacturing(engine, work_order.variant)
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )
    assert service.hold_queue_entry(
        work_order.work_order_id, authorized=True
    ).status.value == "On Hold"
    assert service.release_queue_entry(
        work_order.work_order_id, authorized=True
    ).status.value == "Queued"
    (engine_order_id,) = service.release_work_order(
        work_order.work_order_id, authorized=True
    )
    engine.start()
    engine.advance(1)
    engine.force_stop("deterministic interruption")

    first_count = service.tracking.process_factory_events()
    second_count = service.tracking.process_factory_events()
    assert first_count > 0
    assert second_count == 0
    tracking = service.tracking.get_tracking(work_order.work_order_id)
    assert tracking.status is WorkOrderStatus.ON_HOLD
    assert tracking.current_stage == "Aborted / unfinished"
    assert engine.get_order(engine_order_id).status.value == "ABORTED"
    assert engine.get_order(engine_order_id) is not None
    stages = {
        item["stage"]
        for item in service.work_orders.status_history(work_order.work_order_id)
    }
    assert "Interrupted" in stages
    assert "Aborted / unfinished" in stages


def test_component_qc_rework_and_scrap_traceability(mes):
    _database, engine, service = mes
    order = make_confirmed_order(service)
    work_order = next(
        item
        for item in service.generate_work_orders(order.customer_order_id)
        if item.variant is LampVariant.BASIC
    )
    service.work_orders.set_planned_quantity(work_order.work_order_id, 1)
    configure_mes_manufacturing(engine, work_order.variant)
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )
    (engine_order_id,) = service.release_work_order(
        work_order.work_order_id, authorized=True
    )
    engine.start()
    engine.advance(40)
    batches = engine.pending_component_inspections()
    repair_batch = batches[0]
    scrap_batch = batches[1]
    engine.submit_component_inspection(
        repair_batch.batch_id,
        InspectionOutcome.REWORK_REQUIRED,
        defect_description="Repairable fit issue",
        defect_reason="Deterministic rework",
        repairable=True,
    )
    engine.complete_component_rework(repair_batch.batch_id, "Corrected fit")
    engine.submit_component_inspection(
        repair_batch.batch_id, InspectionOutcome.PASS
    )
    engine.submit_component_inspection(
        scrap_batch.batch_id,
        InspectionOutcome.SCRAP_REQUIRED,
        defect_description="Cracked component",
        defect_reason="Deterministic scrap",
        repairable=False,
    )

    trace = service.tracking.component_traceability(work_order.work_order_id)
    by_batch = {item.component_batch_id: item for item in trace}
    assert by_batch[repair_batch.batch_id].rework_history
    assert by_batch[scrap_batch.batch_id].scrap_record is not None
    tracking = service.tracking.get_tracking(work_order.work_order_id)
    assert tracking.rejected_quantity >= 2
    assert tracking.reworked_quantity == 1
    assert tracking.scrapped_quantity == 1
    assert engine.get_order(engine_order_id) is not None


def _create_demo_order(service, *, order_id, status="DRAFT"):
    customer = service.create_customer(
        f"Demo {order_id}",
        {"email": f"{order_id}@example.test"},
        customer_id=f"customer-{order_id}",
        created_at=clock_at()(),
    )
    order = service.create_customer_order(
        customer.customer_id,
        clock_at(10)(),
        [{"variant": LampVariant.BASIC, "quantity": 1}],
        is_sample=True,
        customer_order_id=order_id,
        created_at=clock_at()(),
    )
    if status in {"CONFIRMED", "CANCELLED"}:
        service.confirm_customer_order(order_id)
    if status == "CANCELLED":
        service.cancel_customer_order(order_id)
    return order


def test_delete_demo_order_removes_only_unlinked_demo_and_preserves_customer(mes):
    database, _engine, service = mes
    order = _create_demo_order(service, order_id="delete-demo")
    genuine_customer = service.create_customer(
        "Genuine customer",
        {"email": "genuine@example.test"},
        customer_id="genuine-customer",
        created_at=clock_at()(),
    )
    genuine = service.create_customer_order(
        genuine_customer.customer_id,
        clock_at(10)(),
        [{"variant": LampVariant.SMART, "quantity": 2}],
        customer_order_id="genuine-order",
        created_at=clock_at()(),
    )

    assert service.delete_demo_order(order.customer_order_id) == order.customer_order_id
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT 1 FROM mes_customer_orders WHERE customer_order_id = ?",
            (order.customer_order_id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM mes_customer_order_lines WHERE customer_order_id = ?",
            (order.customer_order_id,),
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM mes_customers WHERE customer_id = ?",
            (order.customer_id,),
        ).fetchone() is not None
    assert service.get_customer_order(genuine.customer_order_id) == genuine


def test_demo_order_deletion_rejects_genuine_and_non_deletable_statuses(mes):
    _database, _engine, service = mes
    genuine_customer = service.create_customer(
        "Not a demo",
        {"email": "not-demo@example.test"},
        customer_id="not-demo",
        created_at=clock_at()(),
    )
    genuine = service.create_customer_order(
        genuine_customer.customer_id,
        clock_at(10)(),
        [{"variant": LampVariant.BASIC, "quantity": 1}],
        customer_order_id="not-demo-order",
        created_at=clock_at()(),
    )
    confirmed_demo = _create_demo_order(
        service, order_id="confirmed-demo", status="CONFIRMED"
    )

    with pytest.raises(PermissionError, match="genuine"):
        service.delete_demo_order(genuine.customer_order_id)
    with pytest.raises(ValueError, match="draft or cancelled"):
        service.delete_demo_order(confirmed_demo.customer_order_id)


def test_demo_order_deletion_rejects_linked_work_order_engine_and_packaging(mes):
    database, engine, service = mes
    work_order_demo = _create_demo_order(
        service, order_id="demo-with-work-order", status="CONFIRMED"
    )
    (work_order,) = service.generate_work_orders(work_order_demo.customer_order_id)
    service.cancel_customer_order(work_order_demo.customer_order_id)
    with pytest.raises(ValueError, match="linked work or production history"):
        service.delete_demo_order(work_order_demo.customer_order_id)

    packaged_demo = _create_demo_order(service, order_id="demo-with-package")
    (engine_order_id,) = engine.request_production(
        LampVariant.BASIC,
        shipping_information={
            "customer_order_id": packaged_demo.customer_order_id,
            "work_order_id": "external-demo-work-order",
        },
    )
    with database.transaction() as connection:
        connection.execute(
            """
            INSERT INTO finished_lamps (lamp_id, variant, assembled_at, status)
            VALUES ('demo-lamp', 'Basic', ?, 'PACKAGED')
            """,
            (clock_at()().isoformat(),),
        )
        connection.execute(
            """
            INSERT INTO final_test_records
                (test_id, lamp_id, variant, outcome, tested_at,
                 defect_reason, criteria_json)
            VALUES ('demo-test', 'demo-lamp', 'Basic', 'PASS', ?, '', '{}')
            """,
            (clock_at()().isoformat(),),
        )
        connection.execute(
            """
            INSERT INTO packaging_records
                (package_id, lamp_id, final_test_id, variant, packaged_at,
                 shipping_information_json)
            VALUES ('demo-package', 'demo-lamp', 'demo-test', 'Basic', ?, ?)
            """,
            (
                clock_at()().isoformat(),
                '{"customer_order_id":"demo-with-package"}',
            ),
        )

    assert engine.get_order(engine_order_id) is not None
    assert work_order.customer_order_id == work_order_demo.customer_order_id
    with pytest.raises(ValueError, match="linked work or production history"):
        service.delete_demo_order(work_order_demo.customer_order_id)
    with pytest.raises(ValueError, match="linked work or production history"):
        service.delete_demo_order(packaged_demo.customer_order_id)


def test_clear_cancelled_demo_orders_skips_genuine_and_linked_orders(mes):
    _database, _engine, service = mes
    eligible = _create_demo_order(
        service, order_id="clear-eligible", status="CANCELLED"
    )
    linked = _create_demo_order(
        service, order_id="clear-linked", status="CANCELLED"
    )
    # A cancelled order cannot generate work through the public service. Insert
    # a real linked work-order row to model legacy data and ensure it is retained.
    with service.database.transaction() as connection:
        connection.execute(
            """
            INSERT INTO mes_work_orders
                (work_order_id, customer_order_id, variant, ordered_quantity,
                 planned_quantity, actual_completed_quantity, created_at,
                 start_at, completion_at, status, engine_order_ids_json)
            VALUES ('legacy-linked-work', ?, 'Basic', 1, 0, 0, ?, NULL, NULL,
                    'CANCELLED', '[]')
            """,
            (linked.customer_order_id, clock_at()().isoformat()),
        )
    draft = _create_demo_order(service, order_id="clear-draft")
    genuine_customer = service.create_customer(
        "Cancelled genuine",
        {"email": "cancelled-genuine@example.test"},
        customer_id="cancelled-genuine",
        created_at=clock_at()(),
    )
    genuine = service.create_customer_order(
        genuine_customer.customer_id,
        clock_at(10)(),
        [{"variant": LampVariant.BASIC, "quantity": 1}],
        customer_order_id="cancelled-genuine-order",
        created_at=clock_at()(),
    )
    service.confirm_customer_order(genuine.customer_order_id)
    service.cancel_customer_order(genuine.customer_order_id)

    deleted = service.clear_cancelled_demo_orders()
    assert deleted == (eligible.customer_order_id,)
    assert service.get_customer_order(linked.customer_order_id).status.value == "Cancelled"
    assert service.get_customer_order(draft.customer_order_id).status.value == "Draft"
    assert service.get_customer_order(genuine.customer_order_id).is_sample is False


def test_demo_order_delete_rolls_back_on_database_failure(mes):
    database, _engine, service = mes
    order = _create_demo_order(service, order_id="rollback-demo")
    with database.transaction() as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_demo_order_delete
            BEFORE DELETE ON mes_customer_orders
            WHEN OLD.customer_order_id = 'rollback-demo'
            BEGIN
                SELECT RAISE(ABORT, 'simulated delete failure');
            END
            """
        )

    with pytest.raises(sqlite3.IntegrityError, match="simulated delete failure"):
        service.delete_demo_order(order.customer_order_id)
    assert service.get_customer_order(order.customer_order_id) == order
