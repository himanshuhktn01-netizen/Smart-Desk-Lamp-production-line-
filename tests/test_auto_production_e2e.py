"""Comprehensive integration tests for one-click automatic production & Engine Host."""

from __future__ import annotations

import os
import signal
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from HMI.main_window import MainWindow
from HMI.mes.main_window import MESMainWindow
from HMI.mes.workers import create_mes_runtime_services
from HMI.workers import create_shared_hmi_services
from lampline.core.auto_production import AutoProductionCoordinator, ProductionProfile
from lampline.core.demo_bootstrap import DemoInventoryService
from lampline.core.engine import EngineStatus, ProductionEngine, ProductionOrderStatus
from lampline.core.engine_host import ensure_engine_host
from lampline.core.engine_ipc import EngineInstanceLock, ProductionEngineClient
from lampline.core.models import ComponentType, FaultSeverity, LampVariant, MachineState
from lampline.core.notifications import FactoryNotificationService, NotificationSeverity
from lampline.core.settings import DEFAULT_MATERIALS, SimulationSettingsStore
from lampline.mes import CustomerPriority, MESService
from lampline.production.final_testing import FinalTestOutcome
from lampline.production.quality import InspectionOutcome
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def wait_until(application: QApplication, predicate: Any, timeout: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        application.thread().msleep(20)
    application.processEvents()
    return bool(predicate())


def _stop_host_process(database_path: Path) -> None:
    """Terminate any spawned EngineHost process for the test database."""

    if not database_path.exists():
        return
    try:
        with sqlite3.connect(database_path, timeout=2.0) as conn:
            row = conn.execute(
                "SELECT pid FROM engine_host_process WHERE singleton_id = 1"
            ).fetchone()
        if row is not None:
            pid = int(row[0])
            if pid != os.getpid():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
    except Exception:
        pass


def _make_clock(start: datetime | None = None):
    current = [start or datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone.utc)]

    def clock() -> datetime:
        return current[0]

    def advance_seconds(sec: float) -> None:
        current[0] = current[0] + timedelta(seconds=sec)

    return clock, advance_seconds


# 1. Production started from normal HMI
def test_01_production_started_from_normal_hmi(
    application: QApplication, tmp_path: Path
) -> None:
    db_path = tmp_path / "hmi_start.db"
    window = MainWindow(partial(create_shared_hmi_services, db_path))
    try:
        assert wait_until(application, lambda: window._last_snapshot is not None)
        assert window._last_snapshot["engine_status"] == "STOPPED"
        window.start_button.click()
        assert wait_until(
            application,
            lambda: window._last_snapshot is not None
            and window._last_snapshot["engine_status"] == "RUNNING",
        )
        assert len(window._last_snapshot["orders"]) == 2
        assert window._last_snapshot["demo_run"]["profile"] == "BASIC_ONLY"
        assert window._last_snapshot["demo_run"]["generated_order_count"] == 1
        assert {item["variant"] for item in window._last_snapshot["orders"]} == {"Basic"}
        assert "BASIC ONLY" in window.production_profile_label.text()
        assert "0/10 done" in window.demo_run_progress_label.text()
        assert "1/10 orders" in window.demo_run_progress_label.text()
    finally:
        if window._last_snapshot and window._last_snapshot.get("engine_status") != "STOPPED":
            window._dispatch("force_stop", "test cleanup")
            wait_until(
                application,
                lambda: window._last_snapshot["engine_status"] == "STOPPED",
                timeout=5.0,
            )
        window.close()
        wait_until(application, lambda: not window.worker_thread.isRunning(), timeout=5.0)
        _stop_host_process(db_path)


# 2. Production started from MES HMI alone (and closing MES does not stop production)
def test_02_production_started_from_mes_hmi_alone_and_survives_close(
    application: QApplication, tmp_path: Path
) -> None:
    db_path = tmp_path / "mes_start.db"
    mes = MESMainWindow(partial(create_mes_runtime_services, db_path))
    try:
        assert wait_until(application, lambda: mes._snapshot is not None)
        mes.start_production_button.click()
        assert wait_until(
            application,
            lambda: mes._snapshot is not None
            and mes._snapshot["engine_status"] == "RUNNING"
            and mes._snapshot["totals"]["ordered"] == 2
            and isinstance(mes._snapshot.get("demo_run"), dict),
        )
        assert mes._snapshot["demo_run"]["profile"] == "MULTI_VARIANT"
        assert "MULTI VARIANT" in mes.production_profile_label.text()
        mes.close()
        assert wait_until(application, lambda: not mes.worker_thread.isRunning(), timeout=5.0)

        # EngineHost must still be running after MES closed
        with Database(db_path) as db:
            client = ProductionEngineClient(db)
            assert client.get_status() == "RUNNING"
            client.force_stop("test cleanup")
    finally:
        _stop_host_process(db_path)


# 3. Both HMIs running simultaneously & 4. One authoritative engine only
def test_03_04_both_hmis_simultaneously_share_one_authoritative_engine(
    application: QApplication, tmp_path: Path
) -> None:
    db_path = tmp_path / "both_hmis.db"
    mes = MESMainWindow(partial(create_mes_runtime_services, db_path))
    hmi = MainWindow(partial(create_shared_hmi_services, db_path))
    try:
        assert wait_until(
            application,
            lambda: mes._snapshot is not None and hmi._last_snapshot is not None,
        )
        # EngineInstanceLock must reject a second engine for the same database
        second_lock = EngineInstanceLock(db_path)
        with pytest.raises(RuntimeError, match="already owns the production engine"):
            second_lock.acquire()

        mes.start_production_button.click()
        assert wait_until(
            application,
            lambda: hmi._last_snapshot["engine_status"] == "RUNNING"
            and mes._snapshot["engine_status"] == "RUNNING",
        )
        assert len(hmi._last_snapshot["orders"]) == 2
        assert mes._snapshot["totals"]["ordered"] == 2
        assert hmi._last_snapshot["demo_run"]["profile"] == "MULTI_VARIANT"
        with Database(db_path) as db:
            response = ProductionEngineClient(db).start_production("BASIC_ONLY")
            with db.read_connection() as connection:
                run_count = connection.execute(
                    "SELECT COUNT(*) FROM demo_production_runs"
                ).fetchone()[0]
        assert response["profile"] == "MULTI_VARIANT"
        assert run_count == 1
        assert wait_until(
            application,
            lambda: any(
                item["event_type"] == "mes.demo_order_created"
                for item in hmi._last_snapshot.get("notifications", ())
            )
            and any(
                item["event_type"] == "mes.demo_order_created"
                for item in mes._snapshot.get("notifications", ())
            ),
            timeout=10.0,
        )
    finally:
        hmi._dispatch("force_stop", "test cleanup")
        wait_until(
            application,
            lambda: hmi._last_snapshot["engine_status"] == "STOPPED",
            timeout=5.0,
        )
        mes.close()
        hmi.close()
        wait_until(
            application,
            lambda: not mes.worker_thread.isRunning() and not hmi.worker_thread.isRunning(),
            timeout=5.0,
        )
        _stop_host_process(db_path)


# 5. Automatic order creation & 7. Duplicate Start requests
def test_05_07_automatic_order_creation_and_duplicate_start_idempotency(
    tmp_path: Path,
) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "auto_order.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coord = AutoProductionCoordinator(engine, mes)

        first = coord.start_production()
        assert first["created_demo_order_id"] is not None
        assert len(mes.list_customer_orders()) == 1
        demo_order = mes.list_customer_orders()[0]
        assert demo_order.is_sample is True
        assert {line.variant: line.ordered_quantity for line in demo_order.lines} == {
            LampVariant.BASIC: 2,
        }
        assert len(mes.work_orders.list_work_orders()) == 1
        assert len(engine.list_orders()) == 2
        assert first["profile"] == ProductionProfile.MULTI_VARIANT.value
        active_run_id = first["demo_run"]["run_id"]

        # Calling start_production again must NOT create a duplicate demo order
        second = coord.start_production(ProductionProfile.BASIC_ONLY)
        assert second["created_demo_order_id"] is None
        assert len(mes.list_customer_orders()) == 1
        assert len(engine.list_orders()) == 2
        assert second["demo_run"]["run_id"] == active_run_id
        assert second["profile"] == ProductionProfile.MULTI_VARIANT.value


def test_basic_demo_run_validates_order_contents_and_caps_at_ten(
    tmp_path: Path,
) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "basic_demo_run.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coordinator = AutoProductionCoordinator(engine, mes)
        result = coordinator.start_production(ProductionProfile.BASIC_ONLY)
        run_id = str(result["demo_run"]["run_id"])
        customer_id = mes.list_customer_orders()[0].customer_id

        with pytest.raises(ValueError, match="Basic-only"):
            mes.create_customer_order(
                customer_id,
                clock() + timedelta(days=1),
                [{"variant": LampVariant.SMART, "quantity": 2}],
                is_sample=True,
                demo_run_id=run_id,
            )
        assert len(mes.list_customer_orders()) == 1
        assert coordinator.get_run_snapshot()["generated_order_count"] == 1

        for _ in range(9):
            run = coordinator._get_run(run_id)
            assert coordinator._create_next_demo_order(run) is not None
        assert coordinator._create_next_demo_order(coordinator._get_run(run_id)) is None
        run = coordinator._get_run(run_id)
        assert run["generated_order_count"] == 10
        orders = mes.list_customer_orders()
        assert len(orders) == 10
        assert all(
            order.lines[0].variant is LampVariant.BASIC
            and sum(line.ordered_quantity for line in order.lines) in (2, 3)
            for order in orders
        )


# 6. Existing genuine customer orders are prioritized and never overwritten
def test_06_genuine_customer_orders_prioritized_and_preserved(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "genuine.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        customer = mes.create_customer("Acme Corp", {"email": "orders@acme.example"})
        genuine = mes.create_customer_order(
            customer.customer_id,
            clock() + timedelta(days=2),
            [{"variant": LampVariant.SMART, "quantity": 2}],
            priority=CustomerPriority.HIGH,
            notes="Genuine customer order",
            is_sample=False,
        )
        mes.confirm_customer_order(genuine.customer_order_id)

        coord = AutoProductionCoordinator(engine, mes)
        result = coord.start_production()
        assert result["created_demo_order_id"] is None
        orders = mes.list_customer_orders()
        assert len(orders) == 1
        assert orders[0].customer_order_id == genuine.customer_order_id
        assert orders[0].is_sample is False
        assert orders[0].lines[0].ordered_quantity == 2
        assert len(engine.list_orders()) == 2


# 8. Initial inventory loading & 9. Automatic stock replenishment
def test_08_09_initial_inventory_once_and_automatic_replenishment(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "inv.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        bootstrap = DemoInventoryService(
            db, engine.inventory, engine.final_testing, clock=clock
        )
        assert bootstrap.ensure_initialized() is True
        # Second call does not re-initialize or overwrite
        assert bootstrap.ensure_initialized() is False

        # Manual adjustment must persist across restart / re-init
        engine.inventory.adjust_material("Aluminium 6061", -160.0, reason="manual check")
        assert engine.inventory.get_material_stock("Aluminium 6061").quantity == pytest.approx(40.0)
        assert bootstrap.ensure_initialized() is False
        assert engine.inventory.get_material_stock("Aluminium 6061").quantity == pytest.approx(40.0)

        # Low stock (40 <= threshold 50) triggers automatic replenishment to target 200
        replenished = bootstrap.replenish_low_stock()
        assert any(item["material_name"] == "Aluminium 6061" for item in replenished)
        assert engine.inventory.get_material_stock("Aluminium 6061").quantity == pytest.approx(200.0)

        # Immediate second call does not create duplicate replenishment
        assert bootstrap.replenish_low_stock() == []

        notifications = FactoryNotificationService(db).list_notifications()
        assert any(n.event_type == "inventory.initially_loaded" for n in notifications)
        assert any(n.event_type == "inventory.raw_material_replenished" for n in notifications)


# 10. Automatic component manufacturing, 11. Auto QC & testing, 13. Complete M01-M07 flow
def test_10_11_13_complete_automatic_production_m01_to_m07(tmp_path: Path) -> None:
    clock, advance_clock = _make_clock()
    with Database(tmp_path / "full_flow.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coord = AutoProductionCoordinator(engine, mes)

        SimulationSettingsStore(db).update_settings(sample_order_quantity=1)
        coord.start_production()
        assert len(engine.list_orders()) == 2  # one Basic-only demo order, two lamps

        # The next order is created only after the first order is actually packaged.
        for _ in range(240):
            advance_clock(1.0)
            engine.advance(1.0)
            coord.on_tick()
            if engine.actual_output_count() >= 3:
                break

        assert engine.actual_output_count() == 3
        packaged = [order for order in engine.list_orders() if order.status is ProductionOrderStatus.PACKAGED]
        assert len(packaged) == 3
        assert {order.variant for order in packaged} == {
            LampVariant.BASIC,
            LampVariant.SMART,
        }

        # Explicitly failed component must NEVER be auto-approved
        # Start manual order to test that failed inspection stays in rework
        extra_ids = engine.request_production(
            LampVariant.BASIC, 1, shipping_information={"dest": "test"}
        )
        engine.set_auto_demo_mode(False)
        for _ in range(60):
            engine.advance(1.0)
            if engine.pending_component_inspections():
                break
        pending = engine.pending_component_inspections()[0]
        engine.submit_component_inspection(
            pending.batch_id,
            InspectionOutcome.REWORK_REQUIRED,
            defect_description="scratch",
            defect_reason="surface",
            repairable=True,
        )
        engine.set_auto_demo_mode(True)
        engine.advance(1.0)
        # Rework batch must NOT be auto-approved into BIN
        assert (
            engine.quality.inspection_history(pending.batch_id)[-1].outcome
            is InspectionOutcome.REWORK_REQUIRED
        )


# 12. BIN capacity and FIFO
def test_12_bin_capacity_and_fifo(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "bins.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        DemoInventoryService(db, engine.inventory, engine.final_testing, clock=clock).ensure_initialized()
        for ctype in ComponentType:
            assert engine.inventory.get_bin(ctype).capacity == 10

        # Produce 11 orders while holding M05 so M01-M04 fill BINs to 10 and block on 11th
        engine.request_production(
            LampVariant.BASIC, 11, shipping_information={"dest": "bin-test"}
        )
        engine.start()
        engine.pause_machine("M05")
        for _ in range(600):
            engine.advance(1.0)

        for ctype in ComponentType:
            comp_bin = engine.inventory.get_bin(ctype)
            assert comp_bin.quantity == 10
            assert comp_bin.is_full
        for mid in ("M01", "M02", "M03", "M04"):
            assert engine.machine_state(mid) is MachineState.BLOCKED_WAITING

        # Resume M05 -> FIFO consumes oldest batch and unblocks M01-M04
        first_base = engine.inventory.get_bin(ComponentType.ALUMINIUM_BASE).batch_ids[0]
        engine.resume("M05")
        engine.advance(10.0)
        assert first_base not in engine.inventory.get_bin(ComponentType.ALUMINIUM_BASE).batch_ids


def test_full_bin_blocks_only_its_component_route(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "single_full_bin.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        DemoInventoryService(
            db, engine.inventory, engine.final_testing, clock=clock
        ).ensure_initialized()
        engine.inventory.set_bin_capacity(ComponentType.ALUMINIUM_BASE, 1)
        engine.request_production(
            LampVariant.BASIC, 3, shipping_information={"dest": "single-bin-test"}
        )
        engine.start()
        engine.pause_machine("M05")
        for _ in range(300):
            engine.advance(1.0)

        base_bin = engine.inventory.get_bin(ComponentType.ALUMINIUM_BASE)
        assert base_bin.quantity == base_bin.capacity == 1
        assert engine.machine_state("M01") is MachineState.BLOCKED_WAITING
        for machine_id in ("M02", "M03", "M04"):
            assert engine.machine_state(machine_id) is not MachineState.BLOCKED_WAITING


# 14. Automatic notifications & deduplication
def test_14_notifications_deduplicated_on_repeated_sync(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "notif.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coord = AutoProductionCoordinator(engine, mes)
        SimulationSettingsStore(db).update_settings(sample_order_quantity=1)
        coord.start_production()
        for _ in range(120):
            engine.advance(1.0)
            coord.on_tick()
            if engine.actual_output_count() >= 3:
                break

        service = FactoryNotificationService(db)
        first_list = service.list_notifications(limit=500)
        # Repeated sync/list must not create duplicates
        assert service.sync_from_events() == 0
        second_list = service.list_notifications(limit=500)
        assert len(first_list) == len(second_list)
        event_types = {n.event_type for n in first_list}
        assert "mes.demo_order_created" in event_types
        assert "mes.work_order_created" in event_types
        assert "production.started" in event_types
        assert "inventory.initially_loaded" in event_types
        assert "quality.component_inspected" in event_types
        assert "quality.final_test_recorded" in event_types
        assert "production.packaging_completed" in event_types


# 15. Automatic next-demo-order creation
def test_15_automatic_next_demo_order_created_on_completion(tmp_path: Path) -> None:
    clock, advance_clock = _make_clock()
    with Database(tmp_path / "next_demo.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coord = AutoProductionCoordinator(engine, mes)
        SimulationSettingsStore(db).update_settings(sample_order_quantity=1)
        coord.start_production()

        next_id = None
        for _ in range(150):
            advance_clock(1.0)
            engine.advance(1.0)
            created = coord.on_tick()
            if created is not None:
                next_id = created
                break

        assert next_id is not None
        orders = mes.list_customer_orders()
        assert len(orders) == 2
        assert any(n.event_type == "mes.next_demo_order_created" for n in FactoryNotificationService(db).list_notifications())


def test_demo_run_limits_orders_persists_progress_and_starts_a_later_run(
    tmp_path: Path,
) -> None:
    clock, advance_clock = _make_clock()
    with Database(tmp_path / "demo_run_lifecycle.db") as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coordinator = AutoProductionCoordinator(engine, mes)
        started = coordinator.start_production(ProductionProfile.MULTI_VARIANT)
        first_run_id = str(started["demo_run"]["run_id"])

        for _ in range(2400):
            if (
                engine.status is EngineStatus.STOPPED
                and coordinator.get_run_snapshot()["status"] == "COMPLETED"
            ):
                break
            advance_clock(5.0)
            engine.advance(5.0)
            coordinator.on_tick()

        run = coordinator.get_run_snapshot()
        assert run is not None
        assert run["run_id"] == first_run_id
        assert run["status"] == "COMPLETED"
        assert run["generated_order_count"] == 10
        assert run["completed_order_count"] == 10
        assert run["packaged_quantity"] == 25
        assert len(mes.list_customer_orders()) == 10
        assert [
            order.lines[0].variant for order in mes.list_customer_orders()
        ] == [
            LampVariant.BASIC,
            LampVariant.SMART,
            LampVariant.PREMIUM,
            LampVariant.BASIC,
            LampVariant.SMART,
            LampVariant.PREMIUM,
            LampVariant.BASIC,
            LampVariant.SMART,
            LampVariant.PREMIUM,
            LampVariant.BASIC,
        ]
        assert [
            order.lines[0].ordered_quantity for order in mes.list_customer_orders()
        ] == [2, 3] * 5
        assert engine.actual_output_count() == 25
        assert {
            order.variant for order in engine.list_orders()
        } == {LampVariant.BASIC, LampVariant.SMART, LampVariant.PREMIUM}
        assert len(
            [
                item
                for item in FactoryNotificationService(db).list_notifications(limit=500)
                if item.event_type == "mes.demo_run_completed"
            ]
        ) == 1

        next_start = coordinator.start_production(ProductionProfile.BASIC_ONLY)
        next_run = coordinator.get_run_snapshot()
        assert next_run is not None
        assert next_run["run_id"] != first_run_id
        assert next_run["profile"] == "BASIC_ONLY"
        assert next_start["created_demo_order_id"] is not None
        assert next_run["generated_order_count"] == 1
        assert any(
            item.event_type == "mes.next_demo_run_started"
            for item in FactoryNotificationService(db).list_notifications(limit=500)
        )


# 16. Manual customer order entry & 17. Manual QC mode
def test_16_17_manual_customer_order_and_manual_qc_mode(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "manual.db") as db:
        SimulationSettingsStore(db).set_demo_mode(False)
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=False)
        mes = MESService(db, engine, clock=clock)
        DemoInventoryService(db, engine.inventory, engine.final_testing, clock=clock).ensure_initialized()

        customer = mes.create_customer("Manual Client", {"email": "m@example.com"})
        order = mes.create_customer_order(
            customer.customer_id,
            clock() + timedelta(days=1),
            [{"variant": LampVariant.BASIC, "quantity": 1}],
            is_sample=False,
        )
        mes.confirm_customer_order(order.customer_order_id)
        coord = AutoProductionCoordinator(engine, mes)
        coord.start_production()

        for _ in range(60):
            engine.advance(1.0)
            if engine.pending_component_inspections():
                break

        # In manual mode, components wait for explicit operator QC decision
        pending = engine.pending_component_inspections()
        assert len(pending) > 0
        for item in pending:
            engine.submit_component_inspection(item.batch_id, InspectionOutcome.PASS)


# 18. Fault handling
def test_18_fault_handling_holds_and_resumes_machine(tmp_path: Path) -> None:
    clock, _ = _make_clock()
    with Database(tmp_path / "fault.db") as db:
        engine = ProductionEngine(
            db, clock=clock, auto_demo_mode=True, fault_authorize=lambda *_args: True
        )
        mes = MESService(db, engine, clock=clock)
        coord = AutoProductionCoordinator(engine, mes)
        SimulationSettingsStore(db).update_settings(sample_order_quantity=1)
        coord.start_production()
        engine.advance(1.0)

        fault = engine.fault_manager.report_fault(
            FaultSeverity.CRITICAL,
            "Overheat on M01",
            machine_id="M01",
            condition_key="overheat",
        )
        engine.advance(10.0)
        assert engine.machine_state("M01") is MachineState.PAUSED
        engine.fault_manager.acknowledge_fault(fault.fault_id, "operator")
        engine.fault_manager.resolve_fault(
            fault.fault_id, "operator", inspection_notes="cooled", disposition="resume"
        )
        engine.fault_manager.resume_after_resolution(fault.fault_id, "operator")
        assert engine.machine_state("M01") is not MachineState.FAULT


# 19. Graceful and emergency shutdown & 20. Restart and data persistence
def test_19_20_graceful_force_stop_and_restart_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"
    clock, _ = _make_clock()
    with Database(db_path) as db:
        engine = ProductionEngine(db, clock=clock, auto_demo_mode=True)
        mes = MESService(db, engine, clock=clock)
        coord = AutoProductionCoordinator(engine, mes)
        SimulationSettingsStore(db).update_settings(sample_order_quantity=1)
        coord.start_production()
        engine.advance(1.0)

        # Force stop records MachineInterruption
        interruptions = engine.force_stop("emergency test")
        assert len(interruptions) > 0
        assert engine.status is EngineStatus.STOPPED

    # Reopen database and verify persistence of orders, stock, and notifications
    with Database(db_path) as reopened:
        engine2 = ProductionEngine(reopened, clock=clock, auto_demo_mode=True)
        assert len(engine2.list_orders()) == 2
        assert len(engine2.interruptions()) == len(interruptions)
        assert engine2.inventory.get_material_stock(DEFAULT_MATERIALS[0].material_name).quantity > 0
        assert len(FactoryNotificationService(reopened).list_notifications()) > 0
        restarted_coordinator = AutoProductionCoordinator(
            engine2, MESService(reopened, engine2, clock=clock)
        )
        persisted_run = restarted_coordinator.get_run_snapshot()
        assert persisted_run is not None
        assert persisted_run["status"] == "ACTIVE"
        assert persisted_run["profile"] == "MULTI_VARIANT"
        assert persisted_run["generated_order_count"] == 1
