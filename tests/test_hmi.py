"""Focused offscreen coverage for the operator HMI."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from HMI.main_window import PAGE_LABELS, MainWindow
from HMI.pages.machine_monitor import MachineMonitorPage
from HMI.workers import RuntimeServices, create_runtime_services
from lampline.core.engine import ProductionEngine
from lampline.core.models import LampVariant
from lampline.storage.database import Database


def test_hmi_loads_project_env_without_parent_variables_from_other_directory(
    tmp_path: Any,
) -> None:
    """The launcher loads its own .env before importing E10 services."""

    launch_root = tmp_path / "project"
    working_directory = tmp_path / "other-directory"
    launch_root.mkdir()
    working_directory.mkdir()
    launcher = launch_root / "hmi.py"
    shutil.copyfile(os.path.join(os.path.dirname(__file__), "..", "hmi.py"), launcher)
    buffer_path = tmp_path / "telemetry-outbox.db"
    (launch_root / ".env").write_text(
        "\n".join(
            (
                "E10_ENABLED=true",
                "INFLUX_URL=http://127.0.0.1:8087",
                "INFLUX_TOKEN=unit-test-token",
                "INFLUX_ORG=unit-test-org",
                "INFLUX_BUCKET=unit-test-bucket",
                f"E10_BUFFER_PATH={buffer_path}",
            )
        ),
        encoding="utf-8",
    )
    script = """
import runpy
import sys
from pathlib import Path

repository, entrypoint, database_path, expected_buffer, expected_project_database = (
    sys.argv[1:]
)
sys.path[:0] = [repository, str(Path(repository) / "src")]
launcher = runpy.run_path(entrypoint, run_name="hmi_env_test")
assert launcher["DATABASE_PATH"] == Path(expected_project_database)

from HMI.workers import create_runtime_services

services = create_runtime_services(database_path)
try:
    assert services.telemetry_producer is not None
    delivery = services.telemetry_delivery_worker
    assert delivery is not None
    config = delivery.sink.config
    assert config.url == "http://127.0.0.1:8087"
    assert config.token == "unit-test-token"
    assert config.org == "unit-test-org"
    assert config.bucket == "unit-test-bucket"
    assert config.buffer_path == Path(expected_buffer)
    assert services.telemetry_health.snapshot(0)["enabled"] is True
finally:
    if services.telemetry_delivery_worker is not None:
        services.telemetry_delivery_worker.stop()
    if services.telemetry_producer is not None:
        services.telemetry_producer.close()
    services.database.close()
"""
    child_env = os.environ.copy()
    for key in tuple(child_env):
        if key.startswith("E10_") or key.startswith("INFLUX_"):
            child_env.pop(key)
    repository = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            repository,
            str(launcher),
            str(tmp_path / "production.db"),
            str(buffer_path),
            str(launch_root / "data" / "e10-production.db"),
        ],
        cwd=working_directory,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "unit-test-token" not in result.stdout + result.stderr


class RecordingDatabase(Database):
    """Record the constructing and closing thread for connection ownership tests."""

    def __init__(self, path: str) -> None:
        self.created_thread = threading.get_ident()
        self.closed_thread: int | None = None
        super().__init__(path)

    def close(self) -> None:
        self.closed_thread = threading.get_ident()
        super().close()


class RecordingEngine(ProductionEngine):
    """Capture control calls and their execution thread."""

    def __init__(self, database: Database, calls: list[tuple[str, int]]) -> None:
        self.calls = calls
        super().__init__(database)

    def _record_call(self, action: str) -> None:
        self.calls.append((action, threading.get_ident()))

    def start(self) -> None:
        self._record_call("start")
        super().start()

    def stop(self) -> None:
        self._record_call("stop")
        super().stop()

    def force_stop(self, reason: str = "operator force stop") -> tuple[Any, ...]:
        self._record_call("force_stop")
        return super().force_stop(reason)

    def reset(self) -> None:
        self._record_call("reset")
        super().reset()

    def hold(self) -> None:
        self._record_call("pause")
        super().hold()

    def pause_machine(self, machine_id: str) -> None:
        self._record_call("pause_machine")
        super().pause_machine(machine_id)

    def resume(self, machine_id: str | None = None) -> None:
        self._record_call("resume")
        super().resume(machine_id)

    def resume_machine(self, machine_id: str) -> None:
        self._record_call("resume_machine")
        super().resume(machine_id)


class FakeFaultManager:
    """Fault service double implementing the injected manager contract."""

    def __init__(self, faults: tuple[Any, ...] = ()) -> None:
        self.faults = faults
        self.actions: list[tuple[str, tuple[Any, ...], int]] = []

    def list_faults(self, active_only: bool = False) -> tuple[Any, ...]:
        if active_only:
            return tuple(fault for fault in self.faults if fault.active)
        return self.faults

    def list_history(self, fault_id: str) -> tuple[Any, ...]:
        del fault_id
        return ()

    def acknowledge_fault(self, fault_id: str, actor_id: str) -> None:
        self._record("acknowledge", fault_id, actor_id)

    def resolve_fault(
        self,
        fault_id: str,
        actor_id: str,
        *,
        inspection_notes: str = "",
        disposition: str = "",
    ) -> None:
        self._record("resolve", fault_id, actor_id, inspection_notes, disposition)

    def close_notification(self, fault_id: str, actor_id: str) -> None:
        self._record("close_notification", fault_id, actor_id)

    def resume_after_resolution(self, fault_id: str, actor_id: str) -> None:
        self._record("resume_after_resolution", fault_id, actor_id)

    def _record(self, action: str, *args: Any) -> None:
        self.actions.append((action, args, threading.get_ident()))


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def wait_until(application: QApplication, predicate: Any, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        application.thread().msleep(10)
    application.processEvents()
    return bool(predicate())


def make_services(
    path: str,
    *,
    faults: tuple[Any, ...] = (),
    calls: list[tuple[str, int]] | None = None,
    observations: dict[str, Any] | None = None,
) -> RuntimeServices:
    database = RecordingDatabase(path)
    engine = RecordingEngine(database, calls if calls is not None else [])
    manager = FakeFaultManager(faults)
    if observations is not None:
        observations["database"] = database
        observations["engine"] = engine
        observations["fault_manager"] = manager
    return RuntimeServices(database, engine, manager)


def test_window_has_eight_navigable_pages(application: QApplication, tmp_path: Any) -> None:
    """The fault dialog remains separate from the primary navigation pages."""

    window = MainWindow(lambda: make_services(str(tmp_path / "line.db")))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    assert len(window._pages) == len(PAGE_LABELS) == 8
    assert window.stack.count() == 8
    assert tuple(button.text() for button in window._nav_buttons) == PAGE_LABELS

    for index, button in enumerate(window._nav_buttons):
        button.click()
        assert window.stack.currentIndex() == index

    window.fault_button.click()
    application.processEvents()
    assert window._fault_dialog is not None
    assert window.stack.count() == 8
    assert "not authenticated or configured" in window._fault_dialog.authorization_notice.text()
    window.close()
    assert not window.worker_thread.isRunning()


def test_recovery_page_and_line_status_show_pending_operator_action(
    application: QApplication, tmp_path: Any
) -> None:
    window = MainWindow(lambda: make_services(str(tmp_path / "recovery-page.db")))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    snapshot = dict(window._last_snapshot)
    snapshot.update(
        {
            "engine_status": "RECOVERY REQUIRED",
            "recovery_required": True,
            "recovery_items": [
                {
                    "interruption_id": "interruption-1",
                    "job_id": "job-1",
                    "order_id": "order-1",
                    "subject_id": "lamp-1",
                    "variant": "Basic",
                    "job_type": "ASSEMBLY",
                    "machine_id": "M05",
                    "machine_name": "Final Assembly",
                    "operation_index": 2,
                    "operation_name": "head assembly",
                    "operation_elapsed_seconds": 4.0,
                    "total_elapsed_seconds": 28.0,
                    "total_operations": 5,
                    "completed_operations": ("Base assembly", "arm assembly"),
                    "progress_percent": 40.0,
                    "interrupted_at": "2025-01-01T00:00:00+00:00",
                    "reason": "engine restarted while work was active; inspection required",
                    "material_consumption": [
                        {"material_name": "Assembly fastener", "quantity": 1.0}
                    ],
                    "component_genealogy": [
                        {"component_type": "aluminium_base", "batch_id": "base-1"}
                    ],
                }
            ],
        }
    )
    window._on_snapshot(snapshot)
    assert window.engine_status_label.text() == "RECOVERY REQUIRED"
    assert not window.start_button.isEnabled()
    page = window._pages[7]
    assert page.status_label.text().startswith("RECOVERY REQUIRED")
    assert "could not be recovered automatically" in page.status_label.text()
    assert page.table.rowCount() == 1
    assert page.table.item(0, 0).text() == "M05 — Final Assembly"
    assert page.table.cellWidget(0, 8).text() == "Inspect & Resume"
    snapshot.update(
        {
            "engine_status": "RUNNING",
            "recovery_required": False,
            "recovery_items": [],
        }
    )
    window._on_snapshot(snapshot)
    assert window.engine_status_label.text() == "RUNNING"
    assert not window.start_button.isEnabled()
    assert window.stop_button.isEnabled()
    assert page.status_label.text() == "No unresolved interrupted work."
    window.close()


def test_e10_monitoring_page_displays_read_only_health_and_opens_grafana(
    application: QApplication,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The E10 page shows worker health without exposing production controls."""

    from HMI.pages.e10_monitoring import E10MonitoringPage
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QPushButton

    window = MainWindow(lambda: make_services(str(tmp_path / "e10-page.db")))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    window.navigate_to(6)
    page = window._pages[6]
    assert isinstance(page, E10MonitoringPage)
    page.update_snapshot(
        {
            "e10_health": {
                "enabled": True,
                "influx_status": "Connected",
                "delivery_status": "Delivered",
                "pending_buffer_count": 3,
                "last_successful_at": "2026-12-01T10:00:00+00:00",
                "recent_errors": (
                    {"occurred_at": "10:01", "message": "temporary outage"},
                ),
            },
            "machines": [
                {
                    "machine_id": "M01",
                    "state": "Running",
                    "operation": "drilling",
                    "cycle_time_seconds": 40,
                    "job": {"elapsed_seconds": 10, "order_id": "order-7"},
                }
            ],
        }
    )
    assert page.enabled_label.text() == "Enabled"
    assert page.influx_status_label.text() == "Connected"
    assert page.delivery_status_label.text() == "Delivered"
    assert page.pending_count_label.text() == "3"
    assert page.last_success_label.text() == "2026-12-01T10:00:00+00:00"
    assert page.recent_errors.toPlainText() == "10:01: temporary outage"
    assert page.table is not None
    assert page.table.item(0, 0).text() == "M01"
    assert page.table.item(0, 4).text() == "25.0%"
    assert [button.text() for button in page.findChildren(QPushButton)] == [
        "Open Grafana"
    ]

    opened_urls: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened_urls.append(url.toString()) or True,
    )
    page.grafana_button.click()
    assert opened_urls == ["http://localhost:3000"]
    window.close()


def test_default_service_factory_starts_with_engine_owned_fault_manager(
    application: QApplication,
    tmp_path: Any,
) -> None:
    """The production factory constructs all database services on its worker."""

    database_path = tmp_path / "default-runtime.db"
    window = MainWindow(partial(create_runtime_services, database_path))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    assert window._last_snapshot["engine_status"] == "STOPPED"
    assert all(
        machine["state"] == "Idle" and machine["job"] is None
        for machine in window._last_snapshot["machines"]
    )
    assert not window.error_banner.isVisible()
    assert window._last_snapshot["faults"] == ()
    machine_by_id = {
        machine["machine_id"]: machine for machine in window._last_snapshot["machines"]
    }
    assert machine_by_id["M01"]["cycle_time_seconds"] == 40
    assert machine_by_id["M01"]["capacity"] == 1
    assert window._last_snapshot["pacing"]["target_lamps_per_hour"] == 10
    window.navigate_to(1)
    line_page = window._pages[1]
    assert set(line_page.component_cards) == {"M01", "M02", "M03", "M04"}
    assert set(line_page.downstream_cards) == {"M05", "M06", "M07"}
    window.navigate_to(2)
    monitor = window._pages[2]
    assert isinstance(monitor, MachineMonitorPage)
    assert "Cycle 40s" in monitor.cards[0].capacity_label.text()
    window.close()
    assert database_path.exists()
    assert not window.worker_thread.isRunning()


def test_opening_hmi_does_not_resume_interrupted_production(
    application: QApplication,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("E10_ENABLED", "false")
    database_path = tmp_path / "interrupted-startup.db"
    initial = create_runtime_services(database_path)
    initial.engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "startup recovery test"},
    )
    initial.engine.start()
    initial.engine.advance(0.1)
    initial.database.close()

    window = MainWindow(partial(create_runtime_services, database_path))
    window.show()
    assert wait_until(
        application,
        lambda: window._last_snapshot is not None
        and window._last_snapshot["engine_status"] == "RECOVERY REQUIRED",
    )
    assert not window.start_button.isEnabled()
    assert all(
        machine["state"] != "Running"
        for machine in window._last_snapshot["machines"]
    )
    with Database(database_path) as database:
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_runtime_jobs WHERE status = 'RUNNING'"
            ).fetchone()[0] == 0
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records "
                "WHERE resolved_at IS NULL"
            ).fetchone()[0] == 4
            assert connection.execute(
                "SELECT COUNT(*) FROM production_orders"
            ).fetchone()[0] == 1
    window.close()
    assert not window.worker_thread.isRunning()


def test_completed_run_status_does_not_change_engine_control_state(
    application: QApplication,
    tmp_path: Any,
) -> None:
    window = MainWindow(
        partial(create_runtime_services, tmp_path / "completed-status.db")
    )
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    snapshot = dict(window._last_snapshot)
    snapshot.update(
        {
            "engine_status": "STOPPED",
            "production_state": "COMPLETED",
        }
    )

    window._on_snapshot(snapshot)

    assert window.engine_status_label.text() == "COMPLETED"
    assert window.start_button.isEnabled()
    assert not window.stop_button.isEnabled()
    window.close()


def test_hmi_start_creates_basic_demo_demand_and_graceful_stop_closes_cleanly(
    application: QApplication,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The normal HMI starts a Basic-only run without manual order entry."""

    monkeypatch.setenv("E10_ENABLED", "false")
    window = MainWindow(partial(create_runtime_services, tmp_path / "demo-hmi.db"))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)

    window.start_button.click()
    assert wait_until(
        application,
        lambda: window._last_snapshot is not None
        and window._last_snapshot["engine_status"] == "RUNNING"
        and window._last_snapshot["demo_run"]["order_count"] == 10,
    )
    assert len(window._last_snapshot["orders"]) == 25
    assert {
        order["variant"] for order in window._last_snapshot["orders"]
    } == {LampVariant.BASIC.value}

    def component_machines_are_processing() -> bool:
        snapshot = window._last_snapshot
        if snapshot is None:
            return False
        machines = {
            machine["machine_id"]: machine for machine in snapshot["machines"]
        }
        return all(
            machines[machine_id]["state"] == "Running"
            and machines[machine_id]["job"] is not None
            and machines[machine_id]["job"]["status"] == "RUNNING"
            and machines[machine_id]["operation_elapsed_seconds"] > 0
            for machine_id in ("M01", "M02", "M03", "M04")
        )

    assert wait_until(application, component_machines_are_processing, timeout=8.0)
    assert not window.start_button.isEnabled()
    window.navigate_to(1)
    production_line = window._pages[1]
    assert production_line.table is not None
    assert wait_until(
        application,
        lambda: production_line.table is not None
        and production_line.table.rowCount() == 10,
    )
    assert production_line.demo_progress_label.text().endswith("0/25")
    for card in production_line.component_cards.values():
        assert card.progress_bar.isVisible()
        assert card.progress_bar.value() > 0

    window.stop_button.click()
    assert wait_until(
        application,
        lambda: window._last_snapshot["engine_status"] == "STOPPED",
        timeout=6.0,
    )
    assert window.start_button.isEnabled()
    window.close()
    assert not window.worker_thread.isRunning()


def test_controls_run_in_worker_and_database_closes_on_worker(
    application: QApplication,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All engine controls are queued, and closing never stops production."""

    calls: list[tuple[str, int]] = []
    observations: dict[str, Any] = {}
    worker_thread_ids: list[int] = []

    def factory() -> RuntimeServices:
        worker_thread_ids.append(threading.get_ident())
        return make_services(
            str(tmp_path / "control.db"),
            calls=calls,
            observations=observations,
        )

    window = MainWindow(factory)
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    gui_thread_id = threading.get_ident()

    window.start_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "RUNNING")
    window.pause_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "HELD")
    window.resume_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "RUNNING")
    window.stop_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "STOPPED")

    window.start_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "RUNNING")
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    window.force_stop_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "STOPPED")
    window.reset_button.click()
    assert wait_until(
        application,
        lambda: any(action == "reset" for action, _thread_id in calls),
    )

    assert len(worker_thread_ids) == 1
    worker_thread_id = worker_thread_ids[0]
    assert worker_thread_id != gui_thread_id
    assert {thread_id for _action, thread_id in calls} == {worker_thread_id}
    assert {action for action, _thread_id in calls} >= {
        "start",
        "pause",
        "resume",
        "stop",
        "force_stop",
        "reset",
    }

    window.start_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "RUNNING")
    window.close()
    assert not window.worker_thread.isRunning()
    database = observations["database"]
    assert database.created_thread == worker_thread_id
    assert database.closed_thread == worker_thread_id
    assert [action for action, _thread_id in calls].count("stop") == 1
    assert [action for action, _thread_id in calls].count("force_stop") == 1


def test_fault_records_and_admin_gated_actions(
    application: QApplication,
    tmp_path: Any,
) -> None:
    """Faults are displayed and only injected authorization enables resolution."""

    now = datetime.now(timezone.utc)
    fault = SimpleNamespace(
        fault_id="fault-17",
        severity=SimpleNamespace(value="EMERGENCY"),
        description="Temperature threshold exceeded",
        code="TEMP_HIGH",
        machine_id="M02",
        timestamp=now,
        condition_key="M02:temperature",
        acknowledged_by=None,
        acknowledged_at=None,
        resolved_by=None,
        resolved_at=None,
        notification_closed_at=None,
        affected_work=({"order_id": "order-1"},),
        active=True,
    )
    authorized = {"value": False}
    observations: dict[str, Any] = {}

    def factory() -> RuntimeServices:
        return make_services(
            str(tmp_path / "faults.db"),
            faults=(fault,),
            observations=observations,
        )

    window = MainWindow(factory, admin_authorized=lambda: authorized["value"])
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    window.open_fault_dashboard()
    dialog = window._fault_dialog
    assert dialog is not None
    assert dialog.table.rowCount() == 1
    assert dialog.table.item(0, 2).text() == "TEMP_HIGH"
    assert dialog.table.item(0, 4).text() == "Temperature threshold exceeded"
    dialog.table.selectRow(0)
    application.processEvents()
    assert not dialog.resolve_button.isEnabled()
    assert not dialog.close_notification_button.isEnabled()
    assert not dialog.resume_button.isEnabled()

    authorized["value"] = True
    dialog._refresh_authorization()
    dialog.table.selectRow(0)
    application.processEvents()
    assert dialog.resolve_button.isEnabled()
    assert not dialog.close_notification_button.isEnabled()
    dialog.acknowledge_button.click()
    assert wait_until(application, lambda: bool(observations["fault_manager"].actions))
    name, args, action_thread = observations["fault_manager"].actions[0]
    assert (name, args) == ("acknowledge", ("fault-17", "operator"))
    assert action_thread != threading.get_ident()

    window._dispatch(
        "resolve_fault",
        "fault-17",
        "operator",
        "Inspection complete",
        "quarantine",
    )
    assert wait_until(
        application,
        lambda: any(action[0] == "resolve" for action in observations["fault_manager"].actions),
    )
    resolve_action = observations["fault_manager"].actions[-1]
    assert resolve_action[:2] == (
        "resolve",
        ("fault-17", "operator", "Inspection complete", "quarantine"),
    )

    window.close()


def test_fault_recovery_is_operator_action_after_administrator_resolution(
    application: QApplication,
) -> None:
    """Resolved critical holds require operator recovery, not another admin action."""

    from HMI.fault_dashboard import FaultDashboardDialog

    fault = SimpleNamespace(
        fault_id="fault-recovery",
        severity=SimpleNamespace(value="CRITICAL"),
        description="Machine hold",
        code="HOLD",
        machine_id="M01",
        timestamp=datetime.now(timezone.utc),
        condition_key="M01:hold",
        acknowledged_by="operator",
        acknowledged_at=datetime.now(timezone.utc),
        resolved_by="admin",
        resolved_at=datetime.now(timezone.utc),
        resolution_notes="Inspected",
        resolution_disposition="",
        notification_closed_at=None,
        recovery_completed_at=None,
        requires_operator_recovery=True,
        affected_work=(),
        active=True,
    )
    dialog = FaultDashboardDialog()
    dialog.update_faults((fault,))
    dialog.table.selectRow(0)
    application.processEvents()

    assert not dialog.resolve_button.isEnabled()
    assert not dialog.close_notification_button.isEnabled()
    assert dialog.resume_button.isEnabled()
    actions: list[tuple[str, object]] = []
    dialog.action_requested.connect(
        lambda action, arguments: actions.append((action, arguments))
    )
    dialog.resume_button.click()
    assert actions == [
        ("resume_after_resolution", ("fault-recovery", "operator"))
    ]
    dialog.close()


def test_machine_monitor_routes_individual_pause_and_resume_to_engine(
    application: QApplication,
    tmp_path: Any,
) -> None:
    """Machine-specific controls use the worker and preserve engine authority."""

    calls: list[tuple[str, int]] = []

    def factory() -> RuntimeServices:
        services = make_services(str(tmp_path / "machine-controls.db"), calls=calls)
        services.engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "HMI test"},
        )
        return services

    window = MainWindow(factory)
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    window.start_button.click()
    assert wait_until(
        application,
        lambda: any(
            machine["machine_id"] == "M01" and machine["state"] == "Running"
            for machine in window._last_snapshot["machines"]
        ),
    )
    window.navigate_to(2)
    monitor = window._pages[2]
    assert isinstance(monitor, MachineMonitorPage)
    card = next(card for card in monitor.cards if "M01" in card.name_label.text())
    assert card.pause_button is not None and card.pause_button.isEnabled()
    card.pause_button.click()
    assert wait_until(
        application,
        lambda: any(action == "pause_machine" for action, _thread_id in calls),
    )
    assert wait_until(
        application,
        lambda: any(
            machine["machine_id"] == "M01" and machine["state"] == "Paused"
            for machine in window._last_snapshot["machines"]
        ),
    )
    assert card.resume_button is not None and card.resume_button.isEnabled()
    card.resume_button.click()
    assert wait_until(
        application,
        lambda: any(
            machine["machine_id"] == "M01" and machine["state"] == "Running"
            for machine in window._last_snapshot["machines"]
        ),
    )
    window.close()


def test_worker_errors_are_visible_in_window(
    application: QApplication,
    tmp_path: Any,
) -> None:
    """Engine exceptions are surfaced through the HMI error banner."""

    calls: list[tuple[str, int]] = []

    def factory() -> RuntimeServices:
        services = make_services(str(tmp_path / "errors.db"), calls=calls)

        def fail_start() -> None:
            raise RuntimeError("interlock is not satisfied")

        services.engine.start = fail_start  # type: ignore[method-assign]
        return services

    window = MainWindow(factory)
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    window.start_button.click()
    assert wait_until(application, lambda: window.error_banner.isVisible())
    assert "interlock is not satisfied" in window.error_banner.text()
    window.close()
