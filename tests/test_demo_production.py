"""Engine-backed lifecycle tests for automatic Basic Lamp demo demand."""

from __future__ import annotations

import pytest

from HMI.demo_production import (
    BasicLampDemoProduction,
    DEMO_PROFILE,
    DEMO_TARGET_QUANTITY,
)
from HMI.workers import HMIWorker, RuntimeServices
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.models import ComponentType, LampVariant, MachineState
from lampline.storage.database import Database


def make_demo(tmp_path):
    database = Database(tmp_path / "demo.db")
    engine = ProductionEngine(database)
    demo = BasicLampDemoProduction(engine)
    return database, engine, demo


def test_demo_creates_demand_runs_all_stages_and_starts_a_fresh_next_run(
    tmp_path,
) -> None:
    database, engine, demo = make_demo(tmp_path)
    try:
        engine.set_simulation_speed(20)
        assert engine.status is EngineStatus.STOPPED
        assert engine.list_orders() == ()
        assert {
            engine.machine_state(f"M{number:02d}")
            for number in range(1, 8)
        } == {MachineState.IDLE}
        assert demo.snapshot()["production_state"] == "READY"

        first_run_id = demo.start()
        first_snapshot = demo.snapshot()
        assert first_snapshot["run_id"] == first_run_id
        assert first_snapshot["target_quantity"] == DEMO_TARGET_QUANTITY
        assert first_snapshot["packaged_quantity"] == 0
        assert first_snapshot["production_state"] == "RUNNING"
        assert first_snapshot["order_id"]
        first_orders = engine.list_orders()
        assert len(first_orders) == DEMO_TARGET_QUANTITY
        assert len({order.order_id for order in first_orders}) == DEMO_TARGET_QUANTITY
        assert all(
            order.variant is LampVariant.BASIC
            and order.shipping_information["demo_profile"] == DEMO_PROFILE
            and order.shipping_information["demo_run_id"] == first_run_id
            for order in first_orders
        )
        assert demo.start() == first_run_id
        assert len(engine.list_orders()) == DEMO_TARGET_QUANTITY

        for machine_id in ("M01", "M02", "M03", "M04"):
            jobs = [
                job
                for job in engine.machine_jobs(machine_id)
                if job.order_id in {order.order_id for order in first_orders}
            ]
            assert len(jobs) == DEMO_TARGET_QUANTITY
            assert any(job.status.value == "RUNNING" for job in jobs)
            assert any(job.status.value == "QUEUED" for job in jobs)

        engine.advance(0.01)
        demo.tick()
        hmi_snapshot = HMIWorker._make_snapshot(
            RuntimeServices(
                database,
                engine,
                engine.fault_manager,
                demo_production=demo,
            )
        )
        machine_snapshots = {
            machine["machine_id"]: machine
            for machine in hmi_snapshot["machines"]
        }
        for machine_id in ("M01", "M02", "M03", "M04"):
            machine = machine_snapshots[machine_id]
            assert machine["job"]["status"] == "RUNNING"
            assert machine["operation_elapsed_seconds"] > 0
            assert machine["operation_duration_seconds"] > 0

        for _ in range(80):
            if engine.status is EngineStatus.RUNNING:
                engine.advance(60)
            demo.tick()
            if demo.snapshot()["production_state"] == "COMPLETED":
                break

        assert engine.status is EngineStatus.STOPPED
        completed_snapshot = demo.snapshot()
        assert completed_snapshot["run_id"] == first_run_id
        assert completed_snapshot["production_state"] == "COMPLETED"
        assert completed_snapshot["packaged_quantity"] == DEMO_TARGET_QUANTITY
        previous_orders = {
            order.order_id: (order.status, order.updated_at)
            for order in engine.list_orders()
        }
        with database.read_connection() as connection:
            assert connection.execute(
                """
                SELECT COUNT(*) FROM packaging_records AS package
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = package.lamp_id
                    AND job.job_type = 'PACKAGING'
                WHERE job.order_id IN (
                    SELECT order_id FROM production_orders
                    WHERE json_extract(shipping_information_json, '$.demo_run_id') = ?
                )
                """,
                (first_run_id,),
            ).fetchone()[0] == DEMO_TARGET_QUANTITY
            assert connection.execute(
                """
                SELECT COUNT(*) FROM final_test_records AS test
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = test.lamp_id
                    AND job.job_type = 'FINAL_TEST'
                WHERE job.order_id IN (
                    SELECT order_id FROM production_orders
                    WHERE json_extract(shipping_information_json, '$.demo_run_id') = ?
                ) AND test.outcome = 'PASS'
                """,
                (first_run_id,),
            ).fetchone()[0] == DEMO_TARGET_QUANTITY
            approved_bin_batches = connection.execute(
                """
                SELECT COUNT(DISTINCT genealogy.component_batch_id)
                FROM assembly_component_genealogy AS genealogy
                JOIN assembly_records AS assembly
                    ON assembly.assembly_id = genealogy.assembly_id
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = assembly.lamp_id
                    AND job.job_type = 'ASSEMBLY'
                JOIN component_bin_items AS bin_item
                    ON bin_item.batch_id = genealogy.component_batch_id
                    AND bin_item.component_type = genealogy.component_type
                JOIN component_quality_inspections AS inspection
                    ON inspection.component_batch_id = genealogy.component_batch_id
                    AND inspection.result = 'PASS'
                WHERE job.order_id IN (
                    SELECT order_id FROM production_orders
                    WHERE json_extract(shipping_information_json, '$.demo_run_id') = ?
                )
                """,
                (first_run_id,),
            ).fetchone()[0]
            assert approved_bin_batches == DEMO_TARGET_QUANTITY * len(ComponentType)
            completed_machines = {
                row["machine_id"]
                for row in connection.execute(
                    """
                    SELECT DISTINCT job.machine_id
                    FROM machine_runtime_jobs AS job
                    JOIN production_orders AS orders
                        ON orders.order_id = job.order_id
                    WHERE json_extract(
                        orders.shipping_information_json, '$.demo_run_id'
                    ) = ? AND job.status = 'COMPLETED'
                    """,
                    (first_run_id,),
                )
            }
            assert completed_machines == {
                f"M{number:02d}" for number in range(1, 8)
            }

        second_run_id = demo.start()
        second_snapshot = demo.snapshot()
        assert second_run_id != first_run_id
        assert second_snapshot["run_id"] == second_run_id
        assert second_snapshot["order_id"] != first_snapshot["order_id"]
        assert second_snapshot["packaged_quantity"] == 0
        assert second_snapshot["target_quantity"] == DEMO_TARGET_QUANTITY
        assert second_snapshot["production_state"] == "RUNNING"
        assert len(engine.list_orders()) == DEMO_TARGET_QUANTITY * 2
        assert all(
            (order.status, order.updated_at) == previous_orders[order_id]
            for order_id, order in (
                (order_id, engine.get_order(order_id))
                for order_id in previous_orders
            )
        )
        for machine_id in ("M01", "M02", "M03", "M04"):
            assert sum(
                job.order_id not in previous_orders
                and job.status.value in {"RUNNING", "QUEUED"}
                for job in engine.machine_jobs(machine_id)
            ) == DEMO_TARGET_QUANTITY

        for _ in range(80):
            if engine.status is EngineStatus.RUNNING:
                engine.advance(60)
            demo.tick()
            if demo.snapshot()["production_state"] == "COMPLETED":
                break

        assert engine.status is EngineStatus.STOPPED
        assert demo.snapshot()["production_state"] == "COMPLETED"
        assert demo.snapshot()["packaged_quantity"] == DEMO_TARGET_QUANTITY
        assert len(engine.list_orders()) == DEMO_TARGET_QUANTITY * 2
        assert all(
            (order.status, order.updated_at) == previous_orders[order_id]
            for order_id, order in (
                (order_id, engine.get_order(order_id))
                for order_id in previous_orders
            )
        )
    finally:
        if engine.status is not EngineStatus.STOPPED:
            engine.force_stop("test cleanup")
        database.close()


def test_demo_start_requires_recovery_for_interrupted_work(tmp_path) -> None:
    database, engine, demo = make_demo(tmp_path)
    try:
        demo.start()
        engine.force_stop("test interruption")
        with pytest.raises(RuntimeError, match="explicit recovery"):
            demo.start()
        assert len(engine.list_orders()) == DEMO_TARGET_QUANTITY
    finally:
        database.close()
