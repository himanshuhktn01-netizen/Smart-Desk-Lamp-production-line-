"""End-to-end tests for automatic Basic Lamp demo production."""

from __future__ import annotations

import json

import pytest

from lampline.core.engine import EngineStatus, ProductionEngine, ProductionOrderStatus
from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import assembly_bom_name
from lampline.production.packaging import packaging_bom_name
from lampline.storage.database import Database, SCHEMA_VERSION
from HMI.demo_production import BasicLampDemoProduction, DEMO_ORDER_COUNT


def make_demo(tmp_path):
    database = Database(tmp_path / "demo.db")
    engine = ProductionEngine(database)
    demo = BasicLampDemoProduction(engine)
    return database, engine, demo


def restart_with_active_machine_job(tmp_path, machine_id):
    database, engine, demo = make_demo(tmp_path)
    engine.set_simulation_speed(20)
    run_id = demo.start()
    active_job = None
    for _ in range(300):
        engine.advance(1)
        demo.tick()
        active_job = next(
            (
                job
                for job in engine.machine_jobs(machine_id)
                if job.status.value == "RUNNING"
            ),
            None,
        )
        if active_job is not None and active_job.total_elapsed_seconds > 0:
            break
    assert active_job is not None, f"{machine_id} did not receive an active job"
    original_progress = (
        active_job.job_id,
        active_job.current_operation_index,
        active_job.operation_elapsed_seconds,
        active_job.total_elapsed_seconds,
    )
    database.close()

    reopened = Database(tmp_path / "demo.db")
    resumed_engine = ProductionEngine(reopened)
    resumed_demo = BasicLampDemoProduction(resumed_engine)
    return reopened, resumed_engine, resumed_demo, run_id, original_progress


def approve_interrupted_jobs(engine):
    for item in engine.interruption_recovery_items():
        engine.resolve_interruption(
            item.interruption_id,
            approved=True,
            operator_id="test-operator",
            inspection_notes="Inspected the persisted checkpoint before resuming.",
        )


def test_start_creates_ten_basic_demo_orders_and_duplicate_start_is_idempotent(
    tmp_path,
) -> None:
    database, engine, demo = make_demo(tmp_path)
    try:
        assert engine.list_orders() == ()
        assert engine.status is EngineStatus.STOPPED
        run_id = demo.start()
        assert run_id
        initial = demo.snapshot()
        assert initial["run_id"] == run_id
        assert initial["order_count"] == DEMO_ORDER_COUNT
        assert initial["lamp_quantity"] == 25
        assert len(initial["orders"]) == DEMO_ORDER_COUNT
        assert {order["quantity"] for order in initial["orders"]} == {2, 3}
        assert all(
            order["variant"] == LampVariant.BASIC.value
            for order in initial["orders"]
        )
        assert len(engine.list_orders()) == 25
        assert {order.variant for order in engine.list_orders()} == {
            LampVariant.BASIC
        }
        assert demo.start() == run_id
        assert len(engine.list_orders()) == 25
        assert engine.status is EngineStatus.RUNNING
        assert engine.inventory.get_bom_requirements(
            assembly_bom_name(LampVariant.BASIC)
        )
        assert engine.inventory.get_bom_requirements(
            packaging_bom_name(LampVariant.BASIC)
        )
        assert engine.inventory.get_material_stock("Assembly fastener").quantity == 25
        assert engine.inventory.get_material_stock("Carton").quantity == 25
    finally:
        database.close()


def test_run_gracefully_finishes_real_seven_machine_flow_and_next_start_is_new_run(
    tmp_path,
) -> None:
    database, engine, demo = make_demo(tmp_path)
    try:
        engine.set_simulation_speed(20)
        first_run_id = demo.start()
        for _ in range(80):
            if engine.status is EngineStatus.RUNNING:
                engine.advance(50)
            demo.tick()
            if engine.status is EngineStatus.STOPPED:
                break

        assert engine.status is EngineStatus.STOPPED
        first_run = demo.snapshot()
        assert first_run["run_id"] == first_run_id
        assert first_run["status"] == "COMPLETED"
        assert first_run["completed_order_count"] == DEMO_ORDER_COUNT
        assert first_run["completed_lamp_count"] == 25
        assert engine.actual_output_count() == 25
        from HMI.workers import HMIWorker, RuntimeServices

        hmi_snapshot = HMIWorker._make_snapshot(
            RuntimeServices(
                database,
                engine,
                engine.fault_manager,
                demo_production=demo,
            )
        )
        assert hmi_snapshot["engine_status"] == EngineStatus.STOPPED.value
        assert hmi_snapshot["production_state"] == "COMPLETED"

        with database.read_connection() as connection:
            first_run_order_ids = [
                row["order_id"]
                for row in connection.execute(
                    """
                    SELECT order_id FROM production_orders
                    WHERE json_extract(shipping_information_json, '$.demo_run_id') = ?
                    ORDER BY order_id
                    """,
                    (first_run_id,),
                )
            ]
        assert len(first_run_order_ids) == 25
        recipient_order_id = first_run_order_ids[-1]
        stranded_order_ids = first_run_order_ids[:6]
        with database.transaction() as connection:
            for order_id in stranded_order_ids:
                connection.execute(
                    """
                    UPDATE machine_runtime_jobs
                    SET order_id = ?
                    WHERE order_id = ?
                        AND job_type IN ('ASSEMBLY', 'FINAL_TEST', 'PACKAGING')
                    """,
                    (recipient_order_id, order_id),
                )
                connection.execute(
                    "UPDATE production_orders SET status = 'WAITING_COMPONENTS' "
                    "WHERE order_id = ?",
                    (order_id,),
                )
        database.close()

        database = Database(tmp_path / "demo.db")
        engine = ProductionEngine(database)
        engine.set_simulation_speed(20)
        demo = BasicLampDemoProduction(engine)
        assert engine.status is EngineStatus.STOPPED
        inconsistent_history = demo.snapshot()
        assert inconsistent_history["run_id"] == first_run_id
        assert inconsistent_history["completed_lamp_count"] == 25
        assert inconsistent_history["status"] == "COMPLETED"

        previous_orders = {
            order.order_id: (order.status, order.updated_at)
            for order in engine.list_orders()
        }
        assert sum(
            order.status is ProductionOrderStatus.WAITING_COMPONENTS
            for order in engine.list_orders()
        ) == len(stranded_order_ids)

        with database.read_connection() as connection:
            completed_machines = {
                row["machine_id"]
                for row in connection.execute(
                    "SELECT DISTINCT machine_id FROM machine_runtime_jobs "
                    "WHERE status = 'COMPLETED'"
                )
            }
            assert completed_machines == {
                f"M{number:02d}" for number in range(1, 8)
            }
            inspections = connection.execute(
                "SELECT result, COUNT(*) AS count "
                "FROM component_quality_inspections GROUP BY result"
            ).fetchall()
            assert [(row["result"], row["count"]) for row in inspections] == [
                ("PASS", 100)
            ]
            assert connection.execute(
                "SELECT COUNT(*) FROM final_test_records WHERE outcome = 'PASS'"
            ).fetchone()[0] == 25
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_records"
            ).fetchone()[0] == 25
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs "
                "WHERE status IN ('RUNNING', 'QUEUED')"
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT status FROM engine_runtime_state WHERE singleton_id = 1"
            ).fetchone()[0] == EngineStatus.STOPPED.value
            assert connection.execute("PRAGMA user_version").fetchone()[0] == (
                SCHEMA_VERSION
            )

        previous_order_ids = set(previous_orders)
        second_run_id = demo.start()
        assert second_run_id and second_run_id != first_run_id
        assert len(engine.list_orders()) == len(previous_orders) + 25
        second_run_orders = {
            order.order_id: order
            for order in engine.list_orders()
            if order.order_id not in previous_order_ids
        }
        assert len(second_run_orders) == 25
        assert all(
            order.status is ProductionOrderStatus.QUEUED
            or order.status is ProductionOrderStatus.COMPONENTS_IN_PROGRESS
            for order in second_run_orders.values()
        )
        changed_previous_orders = {}
        for order_id in previous_order_ids:
            order = engine.get_order(order_id)
            assert order is not None
            current_state = (order.status, order.updated_at)
            if current_state != previous_orders[order_id]:
                changed_previous_orders[order_id] = (
                    previous_orders[order_id],
                    current_state,
                )
        assert not changed_previous_orders, changed_previous_orders
        second_run = demo.snapshot()
        assert second_run["run_id"] == second_run_id
        assert second_run["order_count"] == DEMO_ORDER_COUNT
        assert second_run["completed_lamp_count"] == 0
        for machine_id in ("M01", "M02", "M03", "M04"):
            fresh_jobs = [
                job
                for job in engine.machine_jobs(machine_id)
                if job.order_id in second_run_orders
            ]
            assert len(fresh_jobs) == 25
            assert all(
                job.status.value in {"RUNNING", "QUEUED"} for job in fresh_jobs
            )
        assert {order.variant for order in engine.list_orders()} == {
            LampVariant.BASIC
        }
        engine.advance(1)
        demo.tick()
        for machine_id in ("M01", "M02", "M03", "M04"):
            assert any(
                job.total_elapsed_seconds > 0
                for job in engine.machine_jobs(machine_id)
                if job.order_id in second_run_orders
            )

        for _ in range(80):
            if engine.status is EngineStatus.RUNNING:
                engine.advance(50)
            demo.tick()
            if engine.status is EngineStatus.STOPPED:
                break

        assert engine.status is EngineStatus.STOPPED
        second_run = demo.snapshot()
        assert second_run["run_id"] == second_run_id
        assert second_run["status"] == "COMPLETED"
        assert second_run["completed_lamp_count"] == 25
        assert engine.actual_output_count() == 50
        assert all(
            (order.status, order.updated_at) == previous_orders[order_id]
            for order_id, order in (
                (order_id, engine.get_order(order_id))
                for order_id in previous_order_ids
            )
        )
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_records"
            ).fetchone()[0] == 50
            assert connection.execute(
                "SELECT COUNT(*) FROM final_test_records WHERE outcome = 'PASS'"
            ).fetchone()[0] == 50
            second_order_ids = tuple(second_run_orders)
            placeholders = ",".join("?" for _ in second_order_ids)
            approved_bin_genealogy = connection.execute(
                f"""
                SELECT COUNT(DISTINCT genealogy.component_batch_id)
                FROM assembly_component_genealogy AS genealogy
                JOIN assembly_records AS assembly
                    ON assembly.assembly_id = genealogy.assembly_id
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = assembly.lamp_id
                    AND job.job_type = 'ASSEMBLY'
                    AND job.order_id IN ({placeholders})
                JOIN component_bin_items AS bin_item
                    ON bin_item.batch_id = genealogy.component_batch_id
                    AND bin_item.component_type = genealogy.component_type
                    AND bin_item.consumed_at IS NOT NULL
                JOIN component_quality_inspections AS inspection
                    ON inspection.component_batch_id = genealogy.component_batch_id
                    AND inspection.result = 'PASS'
                """,
                second_order_ids,
            ).fetchone()[0]
            assert approved_bin_genealogy == 100
    finally:
        if engine.status is not EngineStatus.STOPPED:
            engine.force_stop("test cleanup")
        database.close()


def test_stale_running_state_with_completed_demo_opens_stopped(tmp_path) -> None:
    path = tmp_path / "stale-running-completed.db"
    database = Database(path)
    engine = ProductionEngine(database)
    demo = BasicLampDemoProduction(engine)
    try:
        engine.set_simulation_speed(20)
        run_id = demo.start()
        for _ in range(100):
            engine.advance(50)
            demo.tick()
            if engine.status is EngineStatus.STOPPED:
                break
        assert engine.status is EngineStatus.STOPPED
        assert demo.snapshot()["status"] == "COMPLETED"
        with database.transaction() as connection:
            connection.execute(
                "UPDATE engine_runtime_state SET status = 'RUNNING' "
                "WHERE singleton_id = 1"
            )
    finally:
        database.close()

    reopened = Database(path)
    try:
        restored_engine = ProductionEngine(reopened)
        restored_demo = BasicLampDemoProduction(restored_engine)
        assert restored_engine.status is EngineStatus.STOPPED
        snapshot = restored_demo.snapshot()
        assert snapshot["run_id"] == run_id
        assert snapshot["status"] == "COMPLETED"
        assert snapshot["completed_lamp_count"] == 25
        assert restored_engine.actual_output_count() == 25
        with reopened.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs "
                "WHERE status IN ('RUNNING', 'QUEUED')"
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_records"
            ).fetchone()[0] == 25
    finally:
        reopened.close()


def test_hold_and_graceful_stop_preserve_incomplete_demo_run_for_resume(tmp_path) -> None:
    database, engine, demo = make_demo(tmp_path)
    try:
        run_id = demo.start()
        order_count = len(engine.list_orders())
        engine.hold()
        demo.tick()
        assert engine.status is EngineStatus.HELD
        assert demo.snapshot()["completed_lamp_count"] == 0
        engine.stop()
        assert engine.status is EngineStatus.STOPPED

        resumed_run_id = demo.start()
        assert resumed_run_id == run_id
        assert len(engine.list_orders()) == order_count
        assert demo.snapshot()["order_count"] == DEMO_ORDER_COUNT
        engine.force_stop("test cleanup")
    finally:
        database.close()


def test_restart_requires_approval_before_resuming_active_demo_run(
    tmp_path,
) -> None:
    database, engine, demo = make_demo(tmp_path)
    run_id = demo.start()
    existing_order_count = len(engine.list_orders())
    database.close()

    reopened = Database(tmp_path / "demo.db")
    try:
        resumed_engine = ProductionEngine(reopened)
        resumed_demo = BasicLampDemoProduction(resumed_engine)
        assert resumed_engine.status is EngineStatus.RECOVERY_REQUIRED
        assert len(resumed_engine.interruption_recovery_items()) == 4
        with pytest.raises(RuntimeError, match="recovery required"):
            resumed_demo.start()
        approve_interrupted_jobs(resumed_engine)
        assert resumed_engine.status is EngineStatus.RUNNING
        assert resumed_engine.interruption_recovery_items() == ()
        assert resumed_demo.start() == run_id
        assert len(resumed_engine.list_orders()) == existing_order_count == 25
        assert resumed_demo.snapshot()["order_count"] == DEMO_ORDER_COUNT
        resumed_engine.force_stop("test cleanup")
    finally:
        reopened.close()


def test_demo_qc_records_only_manufactured_batches_and_keeps_component_routes(
    tmp_path,
) -> None:
    database, engine, demo = make_demo(tmp_path)
    try:
        demo.start()
        engine.advance(10)
        pending = engine.pending_component_inspections()
        assert pending
        assert {inspection.component_type for inspection in pending} <= set(
            ComponentType
        )
        demo.tick()
        with database.read_connection() as connection:
            records = connection.execute(
                "SELECT result FROM component_quality_inspections"
            ).fetchall()
        assert records
        assert {row["result"] for row in records} == {"PASS"}
        assert all(
            engine.inventory.get_bin(component).quantity >= 0
            for component in ComponentType
        )
        engine.force_stop("test cleanup")
    finally:
        database.close()


def test_restart_during_m05_requires_approval_without_duplicate_material(
    tmp_path,
) -> None:
    database, engine, demo, run_id, progress = restart_with_active_machine_job(
        tmp_path, "M05"
    )
    try:
        assert engine.status is EngineStatus.RECOVERY_REQUIRED
        assert demo.snapshot()["run_id"] == run_id
        assert len(engine.list_orders()) == 25
        pending = engine.interruption_recovery_items()
        assert pending
        item = next(item for item in pending if item.job_id == progress[0])
        assert item.job_id == progress[0]
        assert (
            item.operation_index,
            item.operation_elapsed_seconds,
            item.total_elapsed_seconds,
        ) == progress[1:]
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'RUNNING'"
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT status FROM machine_runtime_jobs WHERE job_id = ?",
                (progress[0],),
            ).fetchone()[0] == "INTERRUPTED"
        approve_interrupted_jobs(engine)
        assert engine.status is EngineStatus.RUNNING
        recovered = next(
            job for job in engine.machine_jobs("M05") if job.job_id == progress[0]
        )
        assert (
            recovered.job_id,
            recovered.current_operation_index,
            recovered.operation_elapsed_seconds,
            recovered.total_elapsed_seconds,
        ) == progress
        assert recovered.status.value == "RUNNING"
        assert recovered.subject_id is not None
        with database.read_connection() as connection:
            before_assemblies = connection.execute(
                "SELECT COUNT(*) FROM assembly_records WHERE lamp_id = ?",
                (recovered.subject_id,),
            ).fetchone()[0]
            before_material_uses = connection.execute(
                """
                SELECT COUNT(*) FROM assembly_material_usage AS usage
                JOIN assembly_records AS assemblies
                    ON assemblies.assembly_id = usage.assembly_id
                WHERE assemblies.lamp_id = ?
                """,
                (recovered.subject_id,),
            ).fetchone()[0]
            operator_recovery = connection.execute(
                """
                SELECT details_json FROM factory_events
                WHERE event_type = 'machine.interruption_recovery_approved'
                    AND json_extract(details_json, '$.job_id') = ?
                """,
                (recovered.job_id,),
            ).fetchone()
            interruption_id = connection.execute(
                "SELECT interruption_id FROM machine_interruption_records "
                "WHERE job_id = ?",
                (recovered.job_id,),
            ).fetchone()["interruption_id"]
            assert connection.execute(
                "SELECT resolved_at FROM machine_interruption_records "
                "WHERE interruption_id = ?",
                (interruption_id,),
            ).fetchone()[0] is not None
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM assembly_records WHERE lamp_id = ?",
                (recovered.subject_id,),
            ).fetchone()[0] == before_assemblies
            assert connection.execute(
                """
                SELECT COUNT(*) FROM assembly_material_usage AS usage
                JOIN assembly_records AS assemblies
                    ON assemblies.assembly_id = usage.assembly_id
                WHERE assemblies.lamp_id = ?
                """,
                (recovered.subject_id,),
            ).fetchone()[0] == before_material_uses
        details = json.loads(operator_recovery["details_json"])
        assert details["machine_id"] == "M05"
        assert details["operator_id"] == "test-operator"
    finally:
        database.close()


def test_restart_during_m07_preserves_final_test_and_packaging_progress(tmp_path) -> None:
    database, engine, _, _, progress = restart_with_active_machine_job(
        tmp_path, "M07"
    )
    try:
        assert engine.status is EngineStatus.RECOVERY_REQUIRED
        pending = engine.interruption_recovery_items()
        assert pending
        item = next(item for item in pending if item.job_id == progress[0])
        assert (
            item.operation_index,
            item.operation_elapsed_seconds,
            item.total_elapsed_seconds,
        ) == progress[1:]
        approve_interrupted_jobs(engine)
        assert engine.status is EngineStatus.RUNNING
        recovered = next(
            job for job in engine.machine_jobs("M07") if job.job_id == progress[0]
        )
        assert (
            recovered.current_operation_index,
            recovered.operation_elapsed_seconds,
            recovered.total_elapsed_seconds,
        ) == progress[1:]
        assert recovered.status.value == "RUNNING"
        assert recovered.subject_id is not None
        with database.read_connection() as connection:
            before_tests = connection.execute(
                "SELECT COUNT(*) FROM final_test_records WHERE lamp_id = ?",
                (recovered.subject_id,),
            ).fetchone()[0]
            assert before_tests == 1
            before_packages = connection.execute(
                "SELECT COUNT(*) FROM packaging_records WHERE lamp_id = ?",
                (recovered.subject_id,),
            ).fetchone()[0]
            before_material_uses = connection.execute(
                """
                SELECT COUNT(*) FROM packaging_material_usage AS usage
                JOIN packaging_records AS packages
                    ON packages.package_id = usage.package_id
                WHERE packages.lamp_id = ?
                """,
                (recovered.subject_id,),
            ).fetchone()[0]
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM final_test_records WHERE lamp_id = ?",
                (recovered.subject_id,),
            ).fetchone()[0] == before_tests
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_records WHERE lamp_id = ?",
                (recovered.subject_id,),
            ).fetchone()[0] == before_packages
            assert connection.execute(
                """
                SELECT COUNT(*) FROM packaging_material_usage AS usage
                JOIN packaging_records AS packages
                    ON packages.package_id = usage.package_id
                WHERE packages.lamp_id = ?
                """,
                (recovered.subject_id,),
            ).fetchone()[0] == before_material_uses
    finally:
        database.close()


def test_four_restart_interrupted_jobs_require_approval_without_replacement_orders(
    tmp_path,
) -> None:
    path = tmp_path / "four-jobs.db"
    database = Database(path)
    engine = ProductionEngine(database)
    (order_id,) = engine.request_production(
        LampVariant.BASIC,
        quantity=1,
        shipping_information={"carrier": "Test carrier"},
    )
    engine.start()
    engine.advance(1)
    original_job_ids = {
        job.job_id
        for machine_id in ("M01", "M02", "M03", "M04")
        for job in engine.machine_jobs(machine_id)
    }
    database.close()

    reopened = Database(path)
    try:
        recovered_engine = ProductionEngine(reopened)
        assert recovered_engine.status is EngineStatus.RECOVERY_REQUIRED
        pending = recovered_engine.interruption_recovery_items()
        assert len(pending) == 4
        with reopened.read_connection() as connection:
            assert connection.execute(
                "SELECT status FROM engine_runtime_state WHERE singleton_id = 1"
            ).fetchone()[0] == EngineStatus.STOPPED.value
            assert connection.execute(
                "SELECT COUNT(*) FROM factory_events "
                "WHERE event_type = 'machine.interruption_startup_review' "
                "AND json_extract(details_json, '$.recovery_result') = "
                "'REQUIRES_OPERATOR'"
            ).fetchone()[0] == 4
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'RUNNING'"
            ).fetchone()[0] == 0
            persisted_job_ids = {
                row["job_id"]
                for row in connection.execute(
                    "SELECT job_id FROM machine_runtime_jobs"
                )
            }
        assert recovered_engine.status is EngineStatus.RECOVERY_REQUIRED
        assert len(recovered_engine.list_orders()) == 1
        assert recovered_engine.list_orders()[0].order_id == order_id
        assert persisted_job_ids == original_job_ids
        assert len(recovered_engine.interruptions(unresolved_only=True)) == 4
        approve_interrupted_jobs(recovered_engine)
        assert recovered_engine.status is EngineStatus.RUNNING
        assert {
            job.job_id
            for machine_id in ("M01", "M02", "M03", "M04")
            for job in recovered_engine.machine_jobs(machine_id)
        } == original_job_ids
        assert recovered_engine.interruptions(unresolved_only=True) == ()
        assert len(recovered_engine.interruptions()) == 4
    finally:
        reopened.close()


def test_recovered_existing_demo_run_completes_without_duplicate_production(
    tmp_path,
) -> None:
    database, engine, demo, run_id, _ = restart_with_active_machine_job(
        tmp_path, "M05"
    )
    try:
        assert engine.status is EngineStatus.RECOVERY_REQUIRED
        assert engine.interruption_recovery_items()
        approve_interrupted_jobs(engine)
        assert engine.status is EngineStatus.RUNNING
        for _ in range(100):
            engine.advance(50)
            demo.tick()
            if engine.status is EngineStatus.STOPPED:
                break

        result = demo.snapshot()
        assert result["run_id"] == run_id
        assert result["status"] == "COMPLETED"
        assert result["completed_lamp_count"] == 25
        assert engine.actual_output_count() == 25
        assert len(engine.list_orders()) == 25
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM assembly_records"
            ).fetchone()[0] == 25
            assert connection.execute(
                "SELECT COUNT(*) FROM assembly_material_usage "
                "WHERE material_name = 'Assembly fastener'"
            ).fetchone()[0] == 25
            assert connection.execute(
                "SELECT COUNT(*) FROM final_test_records"
            ).fetchone()[0] == 25
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_records"
            ).fetchone()[0] == 25
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_material_usage "
                "WHERE material_name = 'Carton'"
            ).fetchone()[0] == 25
        next_run_id = demo.start()
        assert next_run_id and next_run_id != run_id
        assert len(engine.list_orders()) == 50
    finally:
        database.close()
