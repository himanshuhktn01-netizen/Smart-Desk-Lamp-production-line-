"""Integration coverage for the single-engine MES IPC boundary."""

from __future__ import annotations

from functools import partial
import os
from pathlib import Path
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QMetaObject, QObject, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication
from HMI.main_window import MainWindow

from HMI.mes.main_window import MESMainWindow
from HMI.mes.workers import create_mes_runtime_services
from HMI.workers import create_runtime_services, create_shared_hmi_services
from lampline.core.auto_production import AutoProductionCoordinator
from lampline.core.engine import ProductionEngine
from lampline.core.engine_host import EngineHostRunner
from lampline.core.engine_ipc import (
    EngineControlServer,
    EngineInstanceLock,
    EngineUnavailableError,
    MESProductionGateway,
    ProductionEngineClient,
)
from lampline.core.models import LampVariant, MachineState
from lampline.core.settings import SimulationSettingsStore
from lampline.core.snapshot import build_engine_snapshot
from lampline.mes import MESService
from lampline.production.assembly import assembly_bom_name
from lampline.production.packaging import packaging_bom_name
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database, SCHEMA_VERSION
from lampline.storage.sqlite_driver import sqlite3


class _AuthoritativeEngineWorker(QObject):
    ready = Signal()
    failed = Signal(str)
    closed = Signal()

    def __init__(self, database_path: Path, *, start_with_job: bool = True) -> None:
        super().__init__()
        self.database_path = database_path
        self.start_with_job = start_with_job
        self.runtime = None

    @Slot()
    def initialize(self) -> None:
        try:
            runtime = create_runtime_services(self.database_path)
            runtime.engine_control_server.close()
            coordinator = AutoProductionCoordinator(
                runtime.engine, MESService(runtime.database, runtime.engine)
            )
            runtime.engine_control_server = EngineControlServer(
                runtime.database,
                runtime.engine,
                coordinator=coordinator,
            )
            runtime.engine_control_server.listen()
            runtime.engine.set_simulation_speed(1)
            if self.start_with_job:
                runtime.engine.inventory.set_bom_requirements(
                    assembly_bom_name(LampVariant.BASIC),
                    {"IPC test assembly material": 1},
                )
                runtime.engine.inventory.receive_material(
                    "IPC test assembly material", 10
                )
                runtime.engine.inventory.set_bom_requirements(
                    packaging_bom_name(LampVariant.BASIC),
                    {"IPC test packaging material": 1},
                )
                runtime.engine.inventory.receive_material(
                    "IPC test packaging material", 10
                )
                runtime.engine.request_production(
                    LampVariant.BASIC,
                    shipping_information={"source": "running-before-mes"},
                )
            runtime.engine.start()
            self.runtime = runtime
            self.ready.emit()
        except Exception as error:
            self.failed.emit(str(error))

    @Slot()
    def shutdown(self) -> None:
        if self.runtime is not None:
            self.runtime.engine_control_server.close()
            self.runtime.database.close()
            self.runtime.engine_lock.release()
        self.closed.emit()
        thread = self.thread()
        if isinstance(thread, QThread):
            thread.quit()


class _EngineHostWorker(QObject):
    ready = Signal()
    failed = Signal(str)
    closed = Signal()

    def __init__(self, database_path: Path) -> None:
        super().__init__()
        self.database_path = database_path
        self.runner: EngineHostRunner | None = None

    @Slot()
    def initialize(self) -> None:
        try:
            self.runner = EngineHostRunner(
                self.database_path, tick_interval_ms=50
            )
            self.runner.start_loop()
            self.ready.emit()
        except Exception as error:
            self.failed.emit(str(error))

    @Slot()
    def shutdown(self) -> None:
        if self.runner is not None:
            self.runner.shutdown()
            self.runner = None
        self.closed.emit()
        thread = self.thread()
        if isinstance(thread, QThread):
            thread.quit()


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def wait_until(application: QApplication, predicate: Any, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        application.thread().msleep(10)
    application.processEvents()
    return bool(predicate())


def start_authority(
    application: QApplication,
    database_path: Path,
    *,
    start_with_job: bool = True,
):
    thread = QThread()
    worker = _AuthoritativeEngineWorker(
        database_path, start_with_job=start_with_job
    )
    state: dict[str, object] = {}
    worker.ready.connect(lambda: state.update(ready=True))
    worker.failed.connect(lambda message: state.update(error=message))
    thread.started.connect(worker.initialize)
    worker.moveToThread(thread)
    thread.finished.connect(worker.deleteLater)
    thread.start()
    assert wait_until(
        application,
        lambda: state.get("ready") is True or "error" in state,
    ), "authoritative engine did not initialize"
    assert "error" not in state, state.get("error")
    return thread, worker


def start_engine_host(application: QApplication, database_path: Path):
    thread = QThread()
    worker = _EngineHostWorker(database_path)
    state: dict[str, object] = {}
    worker.ready.connect(lambda: state.update(ready=True))
    worker.failed.connect(lambda message: state.update(error=message))
    thread.started.connect(worker.initialize)
    worker.moveToThread(thread)
    thread.finished.connect(worker.deleteLater)
    thread.start()
    assert wait_until(
        application,
        lambda: state.get("ready") is True or "error" in state,
    ), "Engine Host did not initialize"
    assert "error" not in state, state.get("error")
    return thread, worker


def emit_engine_host_tick(runner: EngineHostRunner) -> None:
    if runner._timer is None:
        runner.start_loop()
    assert runner._timer is not None
    runner._timer.stop()
    runner._elapsed = None
    runner._timer.timeout.emit()


def _read_scalar(database_path: Path, query: str, parameters: tuple = ()) -> Any:
    with sqlite3.connect(database_path) as connection:
        return connection.execute(query, parameters).fetchone()[0]


def _seed_orphan_m06_job(database_path: Path) -> None:
    job_id = "de37a12e-4999-4595-9260-b15164c8d8ff"
    order_id = "495d39b1-a75f-434c-bf54-96218981c2cc"
    now = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    station = PRODUCTION_CONFIGURATION.station("M06")
    assert station is not None
    elapsed_before_operation = sum(
        operation.duration_seconds for operation in station.operations[:4]
    )
    with Database(database_path) as database:
        ProductionEngine(database)
        with database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO production_orders
                    (order_id, variant, status, requested_at, updated_at,
                     shipping_information_json)
                VALUES (?, 'Smart', 'TESTING', ?, ?, '{}')
                """,
                (order_id, now, now),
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
                (job_id, order_id, job_id, elapsed_before_operation, now, now),
            )
            connection.execute(
                "UPDATE machines SET state = ? WHERE machine_id = 'M06'",
                (MachineState.BLOCKED_WAITING.value,),
            )


def test_engine_host_logs_tick_failures_and_shutdown_context(
    application: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = tmp_path / "engine-host-log.db"
    runner = EngineHostRunner(database_path, tick_interval_ms=50)
    restarted: EngineHostRunner | None = None
    try:
        assert runner.engine is not None
        runner.engine.request_production(
            LampVariant.BASIC,
            shipping_information={"source": "host tick failure recovery"},
        )
        runner.engine.start()

        def fail_advance(_elapsed: float) -> None:
            raise RuntimeError("injected tick diagnostic")

        def unexpected_force_stop(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("an engine tick failure must not force-stop work")

        monkeypatch.setattr(runner.engine, "advance", fail_advance)
        monkeypatch.setattr(runner.engine, "force_stop", unexpected_force_stop)
        runner._elapsed = None
        runner._on_tick()
        assert runner.engine.status.value == "RUNNING"
        assert runner.database is not None
        with runner.database.read_connection() as connection:
            persisted_status = connection.execute(
                "SELECT status FROM engine_runtime_state WHERE singleton_id = 1"
            ).fetchone()["status"]
            active_job_count = connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'RUNNING'"
            ).fetchone()[0]
            failure = connection.execute(
                "SELECT details_json FROM factory_events "
                "WHERE event_type = 'system.engine_execution_failed' "
                "ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        assert persisted_status == "RUNNING"
        assert active_job_count > 0
        assert failure is not None
        assert "no force-stop issued" in failure["details_json"]
        log_path = database_path.parent / "logs" / "engine-host.log"
        assert log_path.is_file()
        log_text = log_path.read_text(encoding="utf-8")
        assert "Engine tick failed" in log_text
        assert "injected tick diagnostic" in log_text
        assert "Traceback" in log_text
    finally:
        runner.shutdown("logging regression complete")
    assert "Engine Host shutdown" in log_path.read_text(encoding="utf-8")
    restarted = EngineHostRunner(database_path, tick_interval_ms=50)
    try:
        assert restarted.engine is not None
        assert restarted.database is not None
        assert restarted.engine.status.value == "STOPPED"
        assert build_engine_snapshot(restarted.database, restarted.engine)[
            "engine_diagnostic"
        ] is None
        with restarted.database.read_connection() as connection:
            recovered = connection.execute(
                "SELECT 1 FROM factory_events "
                "WHERE event_type = 'system.engine_recovered' LIMIT 1"
            ).fetchone()
            queued_job_count = connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'QUEUED'"
            ).fetchone()[0]
            aborted_order_count = connection.execute(
                "SELECT COUNT(*) FROM production_orders WHERE status = 'ABORTED'"
            ).fetchone()[0]
            resumed_interruption_count = connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records "
                "WHERE disposition = 'RESUMED'"
            ).fetchone()[0]
        assert recovered is not None
        assert queued_job_count > 0
        assert aborted_order_count == 0
        assert resumed_interruption_count > 0
    finally:
        restarted.shutdown("recovery regression complete")


def test_coordinator_failure_retries_without_stopping_engine(
    application: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = EngineHostRunner(tmp_path / "coordinator-failure.db")
    try:
        assert runner.engine is not None
        assert runner.coordinator is not None
        assert runner.database is not None
        runner.engine.start()
        advance_calls: list[float] = []
        monkeypatch.setattr(
            runner.engine, "advance", lambda elapsed: advance_calls.append(elapsed)
        )
        coordinator_calls: list[str] = []

        def fail_coordinator() -> None:
            coordinator_calls.append("failed")
            raise RuntimeError("injected coordinator failure")

        def unexpected_force_stop(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("a coordinator error must not force-stop work")

        monkeypatch.setattr(runner.coordinator, "on_tick", fail_coordinator)
        monkeypatch.setattr(runner.engine, "force_stop", unexpected_force_stop)
        runner._elapsed = None
        runner._on_tick()
        assert runner.engine.status.value == "RUNNING"
        assert runner._coordinator_failure_count == 1
        assert len(advance_calls) == 1

        runner._on_tick()
        assert runner.engine.status.value == "RUNNING"
        assert len(coordinator_calls) == 1
        assert len(advance_calls) == 2
        diagnostic = build_engine_snapshot(runner.database, runner.engine)[
            "engine_diagnostic"
        ]
        assert diagnostic is not None
        assert diagnostic["source"] == "system.coordinator_failed"
        assert diagnostic["message"] == "injected coordinator failure"

        for _ in range(8):
            runner._coordinator_retry_at = 0.0
            runner._on_tick()
        assert runner._coordinator_failure_count == 9
        assert runner._coordinator_retry_delay_seconds == 30.0

        monkeypatch.setattr(
            runner.coordinator,
            "on_tick",
            lambda: coordinator_calls.append("recovered"),
        )
        runner._coordinator_retry_at = 0.0
        runner._on_tick()
        assert runner._coordinator_failure_count == 0
        assert coordinator_calls == ["failed"] * 9 + ["recovered"]
        assert build_engine_snapshot(runner.database, runner.engine)[
            "engine_diagnostic"
        ] is None
    finally:
        runner.shutdown("coordinator retry regression complete")


def test_engine_host_completes_two_lamp_mes_order_without_real_time_waits(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "two-lamp-mes-order.db"
    with Database(database_path) as database:
        SimulationSettingsStore(database).update_settings(
            auto_demo_mode=True, auto_demo_orders=False
        )
        engine = ProductionEngine(database, auto_demo_mode=True)
        mes = MESService(database, engine)
        customer = mes.create_customer(
            "Two Lamp Test Customer", {"email": "two-lamps@example.test"}
        )
        order = mes.create_customer_order(
            customer.customer_id,
            datetime.now(timezone.utc) + timedelta(days=1),
            [{"variant": LampVariant.BASIC, "quantity": 2}],
        )
        mes.confirm_customer_order(order.customer_order_id)

    runner = EngineHostRunner(database_path, tick_interval_ms=30_000)
    try:
        assert runner.engine is not None
        assert runner.coordinator is not None
        assert runner.database is not None
        runner._elapsed = None
        runner.coordinator.start_production("BASIC_ONLY")
        current_order = build_engine_snapshot(
            runner.database, runner.engine
        )["current_order"]
        assert isinstance(current_order, dict)
        assert current_order["customer_order_id"] == order.customer_order_id
        assert current_order["planned_quantity"] == 2
        assert current_order["actual_completed_quantity"] == 0
        status = "CONFIRMED"
        for _ in range(40):
            emit_engine_host_tick(runner)
            with runner.database.read_connection() as connection:
                status = connection.execute(
                    "SELECT status FROM mes_customer_orders "
                    "WHERE customer_order_id = ?",
                    (order.customer_order_id,),
                ).fetchone()["status"]
            if status == "COMPLETED" and runner.engine.status.value == "STOPPED":
                break
        assert status == "COMPLETED"
        assert runner.engine.status.value == "STOPPED"
        assert runner.engine.actual_output_count() == 2
        with runner.database.read_connection() as connection:
            work_order = connection.execute(
                """
                SELECT work.actual_completed_quantity, work.status
                FROM mes_work_orders AS work
                WHERE work.customer_order_id = ?
                """,
                (order.customer_order_id,),
            ).fetchone()
        assert work_order["actual_completed_quantity"] == 2
        assert work_order["status"] == "COMPLETED"
    finally:
        runner.shutdown("two-lamp MES order regression complete")


def test_engine_host_completes_full_multi_variant_demo_run(
    application: QApplication, tmp_path: Path
) -> None:
    runner = EngineHostRunner(
        tmp_path / "full-multi-variant-run.db", tick_interval_ms=30_000
    )
    try:
        assert runner.engine is not None
        assert runner.coordinator is not None
        runner._elapsed = None
        runner.coordinator.start_production("MULTI_VARIANT")
        for _ in range(160):
            emit_engine_host_tick(runner)
            run = runner.coordinator.get_run_snapshot()
            if (
                runner.engine.status.value == "STOPPED"
                and run is not None
                and run["status"] == "COMPLETED"
            ):
                break
        run = runner.coordinator.get_run_snapshot()
        assert run is not None
        assert run["status"] == "COMPLETED"
        assert run["generated_order_count"] == 10
        assert run["completed_order_count"] == 10
        assert run["packaged_quantity"] == 25
        assert runner.engine.actual_output_count() == 25
    finally:
        runner.shutdown("full multi-variant run regression complete")


def test_mes_discard_and_replacement_use_the_authoritative_engine_host(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "host-discard.db"
    authority_thread, authority = start_engine_host(application, database_path)
    try:
        with Database(database_path) as database:
            client = ProductionEngineClient(database)
            started = client.start_production("BASIC_ONLY")
            original_order_id = str(started["created_demo_order_id"])
            preview = client.preview_current_order_discard()
            assert preview is not None
            assert preview["customer_order_id"] == original_order_id
            discarded = client.discard_current_order(
                original_order_id, "IPC operator discard regression"
            )
            assert discarded["replacement_pending"] is True
            assert client.start_production("MULTI_VARIANT")["demo_run"]["run_id"] == (
                started["demo_run"]["run_id"]
            )
            with database.read_connection() as connection:
                orders = connection.execute(
                    """
                    SELECT customer_order_id, status, demo_order_number
                    FROM mes_customer_orders
                    WHERE demo_run_id = ?
                    ORDER BY status
                    """,
                    (started["demo_run"]["run_id"],),
                ).fetchall()
                old_order_status = connection.execute(
                    "SELECT status FROM mes_customer_orders "
                    "WHERE customer_order_id = ?",
                    (original_order_id,),
                ).fetchone()[0]
            assert old_order_status == "CANCELLED"
            assert len(orders) == 2
            assert any(row["demo_order_number"] == 1 for row in orders)
            assert not any(
                row["customer_order_id"] == original_order_id
                and row["demo_order_number"] is not None
                for row in orders
            )
            client.force_stop("IPC regression cleanup")
    finally:
        QMetaObject.invokeMethod(
            authority, "shutdown", Qt.ConnectionType.QueuedConnection
        )
        assert wait_until(application, lambda: not authority_thread.isRunning())
        authority_thread.wait()


def test_engine_host_restart_reconciles_before_scheduler_and_reconnects(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "host-recovery.db"
    _seed_orphan_m06_job(database_path)
    job_id = "de37a12e-4999-4595-9260-b15164c8d8ff"
    order_id = "495d39b1-a75f-434c-bf54-96218981c2cc"
    authority_thread, authority = start_engine_host(application, database_path)

    with Database(database_path) as database:
        client = ProductionEngineClient(database)
        assert client.get_status() == "STOPPED"
        assert _read_scalar(
            database_path,
            "SELECT status FROM production_orders WHERE order_id = ?",
            (order_id,),
        ) == "ABORTED"
        assert _read_scalar(
            database_path,
            "SELECT state FROM machines WHERE machine_id = 'M06'",
        ) == MachineState.STOPPED.value
        assert _read_scalar(
            database_path,
            "SELECT status FROM machine_runtime_jobs WHERE job_id = ?",
            (job_id,),
        ) == "INTERRUPTED"
        assert _read_scalar(
            database_path,
            "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'RUNNING'",
        ) == 0
        assert _read_scalar(
            database_path,
            "SELECT COUNT(*) FROM machine_interruption_records WHERE job_id = ?",
            (job_id,),
        ) == 1
        audit_count = _read_scalar(
            database_path,
            "SELECT COUNT(*) FROM factory_events "
            "WHERE event_type = 'machine.work_interrupted' "
            "AND json_extract(details_json, '$.job_id') = ?",
            (job_id,),
        )
        assert audit_count == 1

        QMetaObject.invokeMethod(
            authority, "shutdown", Qt.ConnectionType.QueuedConnection
        )
        assert wait_until(application, lambda: not authority_thread.isRunning())
        authority_thread.wait()
        with pytest.raises(EngineUnavailableError):
            client.get_status()

        authority_thread, authority = start_engine_host(application, database_path)
        assert client.get_status() == "STOPPED"
        assert _read_scalar(
            database_path,
            "SELECT COUNT(*) FROM machine_interruption_records WHERE job_id = ?",
            (job_id,),
        ) == 1
        assert _read_scalar(
            database_path,
            "SELECT COUNT(*) FROM factory_events "
            "WHERE event_type = 'machine.work_interrupted' "
            "AND json_extract(details_json, '$.job_id') = ?",
            (job_id,),
        ) == audit_count
        assert _read_scalar(
            database_path,
            "SELECT COUNT(*) FROM packaging_records",
        ) == 0

    QMetaObject.invokeMethod(
        authority, "shutdown", Qt.ConnectionType.QueuedConnection
    )
    assert wait_until(application, lambda: not authority_thread.isRunning())
    authority_thread.wait()


def test_mes_uses_authoritative_engine_and_release_requests_are_idempotent(
    application: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = tmp_path / "one-engine.db"
    authority_thread, authority = start_authority(application, database_path)
    with Database(database_path) as client_database:
        assert ProductionEngineClient(client_database).get_status() == "RUNNING"
    assert _read_scalar(
        database_path,
        "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'RUNNING'",
    ) > 0

    def unexpected_engine_construction(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("MES must not construct a ProductionEngine")

    monkeypatch.setattr(ProductionEngine, "__init__", unexpected_engine_construction)
    mes = MESMainWindow(partial(create_mes_runtime_services, database_path))
    mes.show()
    assert wait_until(application, lambda: mes._snapshot is not None)
    assert mes._snapshot["engine_status"] == "RUNNING", mes._snapshot["engine_error"]
    assert mes._snapshot["engine_connection"] == "Connected"
    mes.close()
    assert not mes.worker_thread.isRunning()

    with Database(database_path) as mes_database:
        client = ProductionEngineClient(mes_database)
        mes_service = MESService(
            mes_database,
            MESProductionGateway(mes_database, client),
        )
        customer = mes_service.create_customer(
            "IPC Customer", {"email": "ipc@example.test"}
        )
        order = mes_service.create_customer_order(
            customer.customer_id,
            datetime.now(timezone.utc) + timedelta(days=7),
            [{"variant": "Basic", "quantity": 1}],
        )
        mes_service.confirm_customer_order(order.customer_order_id)
        (work_order,) = mes_service.generate_work_orders(order.customer_order_id)
        mes_service.add_confirmed_work_order_to_queue(
            work_order.work_order_id, authorized=True
        )
        mes_service.work_orders.set_planned_quantity(work_order.work_order_id, 1)
        existing_orders = _read_scalar(
            database_path, "SELECT COUNT(*) FROM production_orders"
        )
        engine_order_ids = mes_service.release_work_order(
            work_order.work_order_id, authorized=True
        )
        assert mes_service.work_orders.get_work_order(
            work_order.work_order_id
        ).engine_order_ids == engine_order_ids
        request_key = f"{work_order.work_order_id}:plan:1"
        assert client.get_status() == "RUNNING"
        assert client.resubmit_request(request_key) == engine_order_ids
        assert _read_scalar(
            database_path, "SELECT COUNT(*) FROM production_orders"
        ) == existing_orders + 1

    with Database(database_path) as client_database:
        assert ProductionEngineClient(client_database).get_status() == "RUNNING"
    assert _read_scalar(
        database_path,
        "SELECT COUNT(*) FROM machine_interruption_records",
    ) == 0
    QMetaObject.invokeMethod(
        authority, "shutdown", Qt.ConnectionType.QueuedConnection
    )
    assert wait_until(application, lambda: not authority_thread.isRunning())
    authority_thread.wait()


def test_mes_reports_unavailable_engine_and_retains_release_request(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "unavailable-engine.db"
    window = MESMainWindow(partial(create_mes_runtime_services, database_path))
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)
    assert window._snapshot["engine_status"] == "UNAVAILABLE"
    assert window._snapshot["engine_connection"] == "Unavailable"
    assert "UNAVAILABLE" in window.engine_status_label.text()

    with Database(database_path) as database:
        client = ProductionEngineClient(database, timeout_ms=100)
        with pytest.raises(EngineUnavailableError, match="unavailable"):
            client.request_production(
                LampVariant.BASIC,
                1,
                shipping_information={"customer_order_id": "unavailable-customer"},
                request_key="unavailable-request-1",
            )
    assert wait_until(
        application,
        lambda: len(window._snapshot["pending_release_requests"]) == 1,
    )
    assert "1 release request(s) pending" in window.engine_status_label.text()
    window.close()
    assert not window.worker_thread.isRunning()


def test_database_lock_blocks_a_second_authoritative_engine(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "engine-lock.db"
    services = create_runtime_services(database_path)
    try:
        with pytest.raises(RuntimeError, match="already owns"):
            create_runtime_services(database_path)
    finally:
        services.engine_control_server.close()
        services.database.close()
        services.engine_lock.release()

    lock = EngineInstanceLock(database_path)
    lock.acquire()
    lock.release()


def test_clear_previous_orders_uses_authoritative_engine_ipc(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "clear-orders-ipc.db"
    authority_thread, authority = start_authority(application, database_path)
    try:
        with Database(database_path) as database:
            client = ProductionEngineClient(database)
            status = client.order_clear_status()
            assert isinstance(status.get("order_count"), int)
            assert isinstance(status.get("blockers"), (tuple, list))
            with pytest.raises(RuntimeError, match="confirmation text"):
                client.clear_previous_orders("not the exact confirmation")
            assert client.get_status() == "RUNNING"
            assert _read_scalar(
                database_path, "SELECT COUNT(*) FROM production_orders"
            ) == 1
    finally:
        QMetaObject.invokeMethod(
            authority, "shutdown", Qt.ConnectionType.QueuedConnection
        )
        assert wait_until(application, lambda: not authority_thread.isRunning())
        authority_thread.wait()


def test_release_request_migration_preserves_existing_orders(tmp_path: Path) -> None:
    database_path = tmp_path / "request-migration.db"
    with Database(database_path) as database:
        from lampline.core.engine import ProductionEngine

        (order_id,) = ProductionEngine(database).request_production(
            LampVariant.SMART,
            shipping_information={"source": "pre-ipc"},
        )

    with sqlite3.connect(database_path) as connection:
        connection.execute("DROP TABLE engine_control_endpoint")
        connection.execute("DROP INDEX idx_engine_release_requests_status")
        connection.execute("DROP TABLE engine_release_requests")
        connection.execute("PRAGMA user_version = 10")
        connection.commit()

    with Database(database_path) as migrated:
        with migrated.read_connection() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            assert connection.execute(
                "SELECT order_id FROM production_orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()["order_id"] == order_id
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
                "AND name='engine_release_requests'"
            ).fetchone()[0] == 1


def test_root_compatibility_modules_import_without_pythonpath() -> None:
    repository_root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import mes, work_orders; "
            "assert mes.MESService; assert work_orders.WorkOrderManager",
        ],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
