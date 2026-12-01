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

from HMI.mes.main_window import MESMainWindow
from HMI.mes.workers import create_mes_runtime_services
from HMI.workers import create_runtime_services
from lampline.core.engine import ProductionEngine
from lampline.core.engine_ipc import (
    EngineInstanceLock,
    EngineUnavailableError,
    MESProductionGateway,
    ProductionEngineClient,
)
from lampline.core.models import LampVariant
from lampline.mes import MESService
from lampline.production.assembly import assembly_bom_name
from lampline.production.packaging import packaging_bom_name
from lampline.storage.database import Database, SCHEMA_VERSION
from lampline.storage.sqlite_driver import sqlite3


class _AuthoritativeEngineWorker(QObject):
    ready = Signal()
    failed = Signal(str)
    closed = Signal()

    def __init__(self, database_path: Path) -> None:
        super().__init__()
        self.database_path = database_path
        self.runtime = None

    @Slot()
    def initialize(self) -> None:
        try:
            runtime = create_runtime_services(self.database_path)
            runtime.engine.set_simulation_speed(1)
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


def start_authority(application: QApplication, database_path: Path):
    thread = QThread()
    worker = _AuthoritativeEngineWorker(database_path)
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


def _read_scalar(database_path: Path, query: str, parameters: tuple = ()) -> Any:
    with sqlite3.connect(database_path) as connection:
        return connection.execute(query, parameters).fetchone()[0]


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
