"""Safety and transactional tests for clearing completed production orders."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from HMI.workers import HMIWorker, RuntimeServices
from lampline.core.engine import ProductionEngine
from lampline.core.models import LampVariant
from lampline.storage.database import Database


CONFIRMATION = "CLEAR ALL ORDERS"


def _engine(path: Path) -> tuple[Database, ProductionEngine]:
    database = Database(path)
    return database, ProductionEngine(database)


def _completed_order(
    path: Path,
) -> tuple[Database, ProductionEngine, str, str]:
    database, initial_engine = _engine(path)
    order_id = initial_engine.request_production(
        LampVariant.BASIC,
        shipping_information={"purpose": "order-clear regression"},
    )[0]
    initial_engine.inventory.receive_material("Assembly fastener", 8)
    initial_engine.inventory.set_bom_requirements(
        "assembly:Basic", {"Assembly fastener": 1}
    )
    initial_engine.inventory.receive_material("Carton", 8)
    initial_engine.inventory.set_bom_requirements("packaging:Basic", {"Carton": 1})
    timestamp = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        jobs = connection.execute(
            """
            SELECT job_id, machine_id FROM machine_runtime_jobs
            WHERE order_id = ? ORDER BY job_id
            """,
            (order_id,),
        ).fetchall()
        connection.execute(
            "UPDATE machine_runtime_jobs SET status = 'COMPLETED' WHERE order_id = ?",
            (order_id,),
        )
        connection.execute(
            "UPDATE production_orders SET status = 'PACKAGED' WHERE order_id = ?",
            (order_id,),
        )
        first_job = jobs[0]
        connection.execute(
            """
            INSERT INTO machine_interruption_records
                (interruption_id, job_id, order_id, machine_id, subject_id,
                 operation_index, operation_name, operation_elapsed_seconds,
                 total_elapsed_seconds, interrupted_at, reason, resolved_at,
                 disposition, inspection_notes)
            VALUES (?, ?, ?, ?, NULL, 0, ?, 0, 0, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                first_job["job_id"],
                order_id,
                first_job["machine_id"],
                "Resolved test interruption",
                timestamp,
                "resolved fixture history",
                timestamp,
                "resume",
                "inspected",
            ),
        )
    return database, ProductionEngine(database), order_id, first_job["job_id"]


def test_safe_clear_removes_order_fk_dependents_and_retains_configuration(
    tmp_path: Path,
) -> None:
    database, engine, order_id, job_id = _completed_order(tmp_path / "line.db")
    try:
        before_capacity = engine.machine_capacity("M01")
        before_stock = {
            item.material_name: (item.quantity, item.unit)
            for item in engine.inventory.list_material_stock()
        }
        assert engine.order_clear_status() == (1, ())

        assert engine.clear_previous_orders(CONFIRMATION) == 1
        assert engine.list_orders() == ()
        assert engine.machine_jobs("M01") == ()

        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records WHERE order_id = ?",
                (order_id,),
            ).fetchone()[0] == 0
            assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
            audit = connection.execute(
                """
                SELECT timestamp, details_json FROM factory_events
                WHERE event_type = 'production.orders_cleared'
                """
            ).fetchone()
            assert audit is not None
            details = json.loads(audit["details_json"])
            assert details == {"order_count": 1, "order_ids": [order_id]}
            assert datetime.fromisoformat(audit["timestamp"]).utcoffset() is not None
            assert connection.execute(
                "SELECT quantity FROM raw_material_inventory "
                "WHERE material_name = 'Carton'"
            ).fetchone()[0] == 8
            assert connection.execute(
                "SELECT quantity_per_lamp FROM bill_of_material_requirements "
                "WHERE bom_name = 'assembly:Basic' "
                "AND material_name = 'Assembly fastener'"
            ).fetchone()[0] == 1
        assert engine.machine_capacity("M01") == before_capacity
        assert {
            item.material_name: (item.quantity, item.unit)
            for item in engine.inventory.list_material_stock()
        } == before_stock

        worker = HMIWorker(lambda: RuntimeServices(database, engine, engine.fault_manager))
        worker._services = RuntimeServices(database, engine, engine.fault_manager)
        worker.dispatch("start", ())
        orders = engine.list_orders()
        assert len(orders) == 60
        assert all(order.variant is LampVariant.BASIC for order in orders)
        assert len(
            {
                order.shipping_information["demo_logical_order_id"]
                for order in orders
            }
        ) == 10
        assert engine.status.value == "RUNNING"
    finally:
        database.close()


def test_clear_requires_exact_confirmation(tmp_path: Path) -> None:
    database, engine = _engine(tmp_path / "line.db")
    try:
        order_id = engine.request_production(
            LampVariant.BASIC, shipping_information={"purpose": "confirmation test"}
        )[0]
        with pytest.raises(ValueError, match="exactly match"):
            engine.clear_previous_orders("CLEAR ALL ORDER")
        assert engine.get_order(order_id) is not None
    finally:
        database.close()


def test_queued_jobs_block_clear(tmp_path: Path) -> None:
    database, engine = _engine(tmp_path / "queued.db")
    try:
        engine.request_production(
            LampVariant.BASIC, shipping_information={"purpose": "queued test"}
        )
        _count, blockers = engine.order_clear_status()
        assert any("active or waiting production jobs" in item for item in blockers)
        assert any("not complete or scrapped" in item for item in blockers)
        with pytest.raises(RuntimeError, match="Cannot clear previous orders"):
            engine.clear_previous_orders(CONFIRMATION)
    finally:
        database.close()


def test_running_and_interrupted_work_block_clear(tmp_path: Path) -> None:
    database, engine = _engine(tmp_path / "running.db")
    try:
        engine.request_production(
            LampVariant.BASIC, shipping_information={"purpose": "running test"}
        )
        engine.start()
        _count, blockers = engine.order_clear_status()
        assert any("fully STOPPED" in item for item in blockers)
        assert any("operations are still active" in item for item in blockers)
        with pytest.raises(RuntimeError, match="Cannot clear previous orders"):
            engine.clear_previous_orders(CONFIRMATION)

        engine.force_stop("clear interlock test")
        _count, blockers = engine.order_clear_status()
        assert any("require recovery" in item for item in blockers)
        with pytest.raises(RuntimeError, match="require recovery"):
            engine.clear_previous_orders(CONFIRMATION)
    finally:
        database.close()


def test_pending_qc_and_open_rework_block_clear(tmp_path: Path) -> None:
    database, engine, order_id, _job_id = _completed_order(tmp_path / "quality.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                """
                UPDATE machine_runtime_jobs SET status = 'WAITING_QC'
                WHERE job_id = (
                    SELECT job_id FROM machine_runtime_jobs
                    WHERE order_id = ? ORDER BY job_id LIMIT 1
                )
                """,
                (order_id,),
            )
        _count, blockers = engine.order_clear_status()
        assert any("await QC" in item for item in blockers)
        with pytest.raises(RuntimeError, match="await QC"):
            engine.clear_previous_orders(CONFIRMATION)

        with database.transaction() as connection:
            connection.execute(
                "UPDATE machine_runtime_jobs SET status = 'COMPLETED' WHERE order_id = ?",
                (order_id,),
            )
            batch_id = str(uuid4())
            inspection_id = str(uuid4())
            timestamp = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """
                INSERT INTO component_batches
                    (batch_id, component_type, machine_id, status, registered_at)
                VALUES (?, 'Aluminium Base', 'M01', 'REWORK_REQUIRED', ?)
                """,
                (batch_id, timestamp),
            )
            connection.execute(
                """
                INSERT INTO component_quality_inspections
                    (inspection_id, component_batch_id, machine_id, inspected_at,
                     result, defect_description, defect_reason, repairable)
                VALUES (?, ?, 'M01', ?, 'REWORK_REQUIRED', ?, ?, 1)
                """,
                (inspection_id, batch_id, timestamp, "surface defect", "repair"),
            )
            connection.execute(
                """
                INSERT INTO rework_records
                    (rework_id, component_batch_id, origin_inspection_id,
                     component_type, defect_reason, assigned_to, created_at, status)
                VALUES (?, ?, ?, 'Aluminium Base', 'repair', '', ?, 'OPEN')
                """,
                (str(uuid4()), batch_id, inspection_id, timestamp),
            )
        _count, blockers = engine.order_clear_status()
        assert any("rework item(s) remain unresolved" in item for item in blockers)
        with pytest.raises(RuntimeError, match="rework item"):
            engine.clear_previous_orders(CONFIRMATION)
    finally:
        database.close()


def test_deletion_failure_rolls_back_orders_jobs_and_audit(tmp_path: Path) -> None:
    database, engine, order_id, job_id = _completed_order(tmp_path / "rollback.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                """
                CREATE TRIGGER reject_order_clear
                BEFORE DELETE ON production_orders
                BEGIN
                    SELECT RAISE(ABORT, 'injected order deletion failure');
                END
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            engine.clear_previous_orders(CONFIRMATION)

        assert engine.get_order(order_id) is not None
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records WHERE order_id = ?",
                (order_id,),
            ).fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM factory_events "
                "WHERE event_type = 'production.orders_cleared'"
            ).fetchone()[0] == 0
    finally:
        database.close()
