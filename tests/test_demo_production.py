"""End-to-end tests for automatic Basic Lamp demo production."""

from __future__ import annotations

import pytest

from lampline.core.engine import EngineStatus, ProductionEngine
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
            assert connection.execute("PRAGMA user_version").fetchone()[0] == (
                SCHEMA_VERSION
            )

        previous_orders = len(engine.list_orders())
        second_run_id = demo.start()
        assert second_run_id and second_run_id != first_run_id
        assert len(engine.list_orders()) == previous_orders + 25
        second_run = demo.snapshot()
        assert second_run["run_id"] == second_run_id
        assert second_run["order_count"] == DEMO_ORDER_COUNT
        assert second_run["completed_lamp_count"] == 0
        assert {order.variant for order in engine.list_orders()} == {
            LampVariant.BASIC
        }
        engine.force_stop("test cleanup")
    finally:
        database.close()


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


def test_restart_resumes_persisted_active_demo_run_without_duplicate_orders(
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
        pending = resumed_engine.interruption_recovery_items()
        assert len(pending) == 4
        for item in pending:
            assert resumed_engine.resolve_interruption(
                item.interruption_id,
                approved=True,
                operator_id="test-operator",
                inspection_notes="Startup work inspected and safe to resume.",
            )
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


def test_restart_during_m05_requires_inspection_and_resumes_original_job_once(
    tmp_path,
) -> None:
    database, engine, demo, run_id, progress = restart_with_active_machine_job(
        tmp_path, "M05"
    )
    try:
        assert engine.status is EngineStatus.RECOVERY_REQUIRED
        assert demo.snapshot()["run_id"] == run_id
        with pytest.raises(RuntimeError, match="recovery required"):
            demo.start()
        assert len(engine.list_orders()) == 25
        item = next(
            recovery
            for recovery in engine.interruption_recovery_items()
            if recovery.machine_id == "M05"
        )
        assert (
            item.job_id,
            item.operation_index,
            item.operation_elapsed_seconds,
            item.total_elapsed_seconds,
        ) == progress
        assert item.material_consumption
        assert len(item.component_genealogy) == 4
        with database.read_connection() as connection:
            before_assemblies = connection.execute(
                "SELECT COUNT(*) FROM assembly_records WHERE lamp_id = ?",
                (item.subject_id,),
            ).fetchone()[0]
            before_material_uses = connection.execute(
                """
                SELECT COUNT(*) FROM assembly_material_usage AS usage
                JOIN assembly_records AS assemblies
                    ON assemblies.assembly_id = usage.assembly_id
                WHERE assemblies.lamp_id = ?
                """,
                (item.subject_id,),
            ).fetchone()[0]

        with pytest.raises(ValueError, match="approval"):
            engine.resolve_interruption(
                item.interruption_id,
                approved=False,
                operator_id="test-operator",
                inspection_notes="Inspected the assembly.",
            )
        with pytest.raises(ValueError, match="scrap"):
            engine.resolve_interruption(
                item.interruption_id,
                approved=True,
                operator_id="test-operator",
                inspection_notes="Scrap is not supported for this job type.",
                disposition="scrap",
            )
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT resolved_at FROM machine_interruption_records "
                "WHERE interruption_id = ?",
                (item.interruption_id,),
            ).fetchone()[0] is None

        assert engine.resolve_interruption(
            item.interruption_id,
            approved=True,
            operator_id="test-operator",
            inspection_notes="Assembly and consumed materials inspected; safe to resume.",
        )
        recovered = next(
            job for job in engine.machine_jobs("M05") if job.job_id == progress[0]
        )
        assert recovered.status.value in {"QUEUED", "RUNNING"}
        assert (
            recovered.current_operation_index,
            recovered.operation_elapsed_seconds,
            recovered.total_elapsed_seconds,
        ) == progress[1:]
        assert not engine.resolve_interruption(
            item.interruption_id,
            approved=True,
            operator_id="test-operator",
            inspection_notes="Repeated approval click.",
        )
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM assembly_records WHERE lamp_id = ?",
                (item.subject_id,),
            ).fetchone()[0] == before_assemblies
            assert connection.execute(
                """
                SELECT COUNT(*) FROM assembly_material_usage AS usage
                JOIN assembly_records AS assemblies
                    ON assemblies.assembly_id = usage.assembly_id
                WHERE assemblies.lamp_id = ?
                """,
                (item.subject_id,),
            ).fetchone()[0] == before_material_uses
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records "
                "WHERE interruption_id = ?",
                (item.interruption_id,),
            ).fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM factory_events "
                "WHERE event_type = 'machine.interruption_recovery_approved' "
                "AND json_extract(details_json, '$.interruption_id') = ?",
                (item.interruption_id,),
            ).fetchone()[0] == 1
        from HMI.workers import HMIWorker, RuntimeServices

        snapshot = HMIWorker._make_snapshot(
            RuntimeServices(
                database,
                engine,
                engine.fault_manager,
                demo_production=demo,
            )
        )
        history_item = next(
            record
            for record in snapshot["interruptions"]
            if record["interruption_id"] == item.interruption_id
        )
        assert history_item["recovery_operator_id"] == "test-operator"
        assert "safe to resume" in history_item["inspection_notes"]
    finally:
        database.close()


def test_restart_during_m07_preserves_final_test_and_packaging_progress(tmp_path) -> None:
    database, engine, _, _, progress = restart_with_active_machine_job(
        tmp_path, "M07"
    )
    try:
        assert engine.status is EngineStatus.RECOVERY_REQUIRED
        item = next(
            recovery
            for recovery in engine.interruption_recovery_items()
            if recovery.machine_id == "M07"
        )
        assert item.job_id == progress[0]
        assert (
            item.operation_index,
            item.operation_elapsed_seconds,
            item.total_elapsed_seconds,
        ) == progress[1:]
        with database.read_connection() as connection:
            before_tests = connection.execute(
                "SELECT COUNT(*) FROM final_test_records WHERE lamp_id = ?",
                (item.subject_id,),
            ).fetchone()[0]
            assert before_tests == 1
            before_packages = connection.execute(
                "SELECT COUNT(*) FROM packaging_records WHERE lamp_id = ?",
                (item.subject_id,),
            ).fetchone()[0]
            before_material_uses = connection.execute(
                """
                SELECT COUNT(*) FROM packaging_material_usage AS usage
                JOIN packaging_records AS packages
                    ON packages.package_id = usage.package_id
                WHERE packages.lamp_id = ?
                """,
                (item.subject_id,),
            ).fetchone()[0]
        assert engine.resolve_interruption(
            item.interruption_id,
            approved=True,
            operator_id="test-operator",
            inspection_notes="Final test pass confirmed; packaging progress inspected.",
        )
        recovered = next(
            job for job in engine.machine_jobs("M07") if job.job_id == item.job_id
        )
        assert recovered.status.value in {"QUEUED", "RUNNING"}
        assert (
            recovered.current_operation_index,
            recovered.operation_elapsed_seconds,
            recovered.total_elapsed_seconds,
        ) == progress[1:]
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM final_test_records WHERE lamp_id = ?",
                (item.subject_id,),
            ).fetchone()[0] == before_tests
            assert connection.execute(
                "SELECT COUNT(*) FROM packaging_records WHERE lamp_id = ?",
                (item.subject_id,),
            ).fetchone()[0] == before_packages
            assert connection.execute(
                """
                SELECT COUNT(*) FROM packaging_material_usage AS usage
                JOIN packaging_records AS packages
                    ON packages.package_id = usage.package_id
                WHERE packages.lamp_id = ?
                """
                ,
                (item.subject_id,),
            ).fetchone()[0] == before_material_uses
    finally:
        database.close()


def test_four_restart_interrupted_jobs_resume_without_replacement_orders(tmp_path) -> None:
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
        items = recovered_engine.interruption_recovery_items()
        assert recovered_engine.status is EngineStatus.RECOVERY_REQUIRED
        assert len(items) == 4
        assert {item.job_id for item in items} == original_job_ids
        with reopened.read_connection() as connection:
            assert connection.execute(
                "SELECT status FROM engine_runtime_state WHERE singleton_id = 1"
            ).fetchone()[0] == EngineStatus.STOPPED.value
        for item in items:
            assert recovered_engine.resolve_interruption(
                item.interruption_id,
                approved=True,
                operator_id="test-operator",
                inspection_notes="Restarted component operation inspected and safe to resume.",
            )
        assert recovered_engine.status is EngineStatus.RUNNING
        assert len(recovered_engine.list_orders()) == 1
        assert recovered_engine.list_orders()[0].order_id == order_id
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
        pending = engine.interruption_recovery_items()
        for item in pending:
            assert engine.resolve_interruption(
                item.interruption_id,
                approved=True,
                operator_id="test-operator",
                inspection_notes="Interrupted work inspected; resume approved.",
            )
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
