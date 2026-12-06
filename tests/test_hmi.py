"""Focused offscreen coverage for the operator HMI."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from CMMS.services.maintenance_service import MaintenanceService
from HMI.demo_production import BasicLampDemoProduction
from HMI.main_window import PAGE_LABELS, MainWindow
from HMI.pages.machine_monitor import MachineMonitorPage
from HMI.pages.maintenance import MaintenancePage
from HMI.workers import RuntimeServices, create_runtime_services
from lampline.core.engine import ProductionEngine
from lampline.core.models import LampVariant
from lampline.storage.database import Database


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
    return RuntimeServices(
        database,
        engine,
        manager,
        demo_production=BasicLampDemoProduction(engine),
    )


def test_window_has_seven_navigable_pages(application: QApplication, tmp_path: Any) -> None:
    """The maintenance page is additive to the existing production navigation."""

    window = MainWindow(lambda: make_services(str(tmp_path / "line.db")))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    assert len(window._pages) == len(PAGE_LABELS) == 7
    assert window.stack.count() == 7
    assert PAGE_LABELS[:6] == (
        "Overview",
        "Production Line",
        "Machine Monitoring",
        "Quality Control",
        "Inventory & BINs",
        "Production History",
    )
    assert tuple(button.text() for button in window._nav_buttons) == PAGE_LABELS

    for index, button in enumerate(window._nav_buttons):
        button.click()
        assert window.stack.currentIndex() == index

    maintenance_page = window._pages[6]
    assert isinstance(maintenance_page, MaintenancePage)
    assert tuple(
        maintenance_page.tabs.tabText(index)
        for index in range(maintenance_page.tabs.count())
    ) == (
        "Dashboard",
        "Overview",
        "Weekly Schedule",
        "Upcoming",
        "Due",
        "Overdue",
        "In Progress",
        "Completed",
        "Execution",
        "Work Orders",
        "Active Breakdowns",
        "Breakdowns",
        "Corrective Work",
        "Technicians",
        "Assignments",
        "Checklists",
        "Spare Parts",
        "Part Reservations",
        "Part History",
        "History",
        "Reports",
    )

    window.fault_button.click()
    application.processEvents()
    assert window._fault_dialog is not None
    assert window.stack.count() == 7
    assert "not authenticated or configured" in window._fault_dialog.authorization_notice.text()
    window.close()
    assert not window.worker_thread.isRunning()


def test_default_service_factory_starts_with_engine_owned_fault_manager(
    application: QApplication,
    tmp_path: Any,
) -> None:
    """The production factory constructs all database services on its worker."""

    database_path = tmp_path / "default-runtime.db"
    window = MainWindow(partial(create_runtime_services, database_path))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    assert not window.error_banner.isVisible()
    assert window._last_snapshot["faults"] == ()
    assert window._last_snapshot["engine_status"] == "STOPPED"
    assert window._last_snapshot["production_state"] == "READY"
    assert window._last_snapshot["orders"] == []
    machine_by_id = {
        machine["machine_id"]: machine for machine in window._last_snapshot["machines"]
    }
    assert {machine["state"] for machine in machine_by_id.values()} == {"Idle"}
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


def test_maintenance_tab_displays_all_machines_from_independent_database(
    application: QApplication,
    tmp_path: Any,
) -> None:
    """The normal worker feeds maintenance data without changing engine state."""

    window = MainWindow(
        partial(
            create_runtime_services,
            tmp_path / "line.db",
            maintenance_database_path=tmp_path / "cmms.db",
        )
    )
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    window.navigate_to(6)

    page = window._pages[6]
    assert isinstance(page, MaintenancePage)
    assert page.machines_page.table is not None
    assert page.machines_page.table.rowCount() == 7
    assert page.machines_page.table.item(0, 0).text() == "M01"
    assert page.machines_page.table.item(6, 0).text() == "M07"
    assert page.summary_page.table is not None
    assert page.summary_page.table.item(0, 0).text() == "5"
    assert page.upcoming_page.table is not None
    assert page.upcoming_page.table.rowCount() == 5
    tab_names = {
        page.tabs.tabText(index) for index in range(page.tabs.count())
    }
    assert {
        "Active Breakdowns",
        "Corrective Work",
        "Technicians",
        "Assignments",
        "Checklists",
        "Spare Parts",
        "Part Reservations",
        "Part History",
    } <= tab_names
    assert page.corrective_orders_page.table is not None
    assert page.checklists_page.table is not None
    assert page.parts_page.table is not None
    emitted_actions: list[tuple[str, object]] = []
    page.action_requested.connect(
        lambda action, args: emitted_actions.append((action, args))
    )
    page.corrective_summary_edit.setText("Manual pump inspection")
    page._create_corrective_order()
    assert emitted_actions[-1][0] == "create_corrective_work_order"
    assert emitted_actions[-1][1][0] == "M01"
    assert window._last_snapshot["engine_status"] == "STOPPED"
    assert len(window._last_snapshot["machines"]) == 7
    window.close()


def test_maintenance_execution_actions_follow_live_machine_and_work_order_state(
    application: QApplication,
    tmp_path: Any,
) -> None:
    service = MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "line.db",
    )
    service.run_preventive_scheduler(0)
    maintenance_data = service.dashboard_snapshot(0)
    work_order = next(
        order
        for order in maintenance_data["work_orders"]
        if order["machine_id"] == "M01"
    )
    machine = next(
        item for item in maintenance_data["machines"] if item["machine_id"] == "M01"
    )
    machine.update(
        {
            "production_state": "Running",
            "active_operation": "Press operation",
            "active_job": {"status": "RUNNING"},
            "outstanding_faults": (),
        }
    )
    page = MaintenancePage()
    page.update_snapshot({"maintenance": maintenance_data})
    actions: list[tuple[str, object]] = []
    page.action_requested.connect(
        lambda action, arguments: actions.append((action, arguments))
    )
    table = page.work_orders_page.table
    assert table is not None

    def select_order() -> None:
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if (
                item is not None
                and item.data(Qt.ItemDataRole.UserRole)
                == work_order["work_order_id"]
            ):
                table.selectRow(row)
                page._work_order_selected(row, 0)
                return
        raise AssertionError("M01 preventive work order was not displayed")

    select_order()
    assert page.request_maintenance_button.isEnabled()
    page.request_maintenance_button.click()
    assert actions[-1][0] == "request_engine_maintenance"

    execution_request = {
        "request_id": "execution-1",
        "work_order_id": work_order["work_order_id"],
        "machine_id": "M01",
        "status": "READY_FOR_MAINTENANCE",
        "blocking_reason": "",
    }
    work_order["maintenance_execution"] = execution_request
    maintenance_data["maintenance_execution_requests"] = [execution_request]
    machine.update({"production_state": "Maintenance", "active_job": None})
    page.update_snapshot({"maintenance": maintenance_data})
    select_order()
    assert not page.start_work_button.isEnabled()
    maintenance_data["assignments"] = [
        {
            "work_order_id": work_order["work_order_id"],
            "technician_id": "TECH-001",
            "technician_name": "Avery Morgan",
            "unassigned_at": None,
        }
    ]
    page.update_snapshot({"maintenance": maintenance_data})
    select_order()
    assert page.start_work_button.isEnabled()
    page.start_work_button.click()
    assert actions[-1][0] == "start_engine_maintenance"

    execution_request["status"] = "IN_MAINTENANCE"
    work_order["lifecycle_status"] = "IN_PROGRESS"
    page.update_snapshot({"maintenance": maintenance_data})
    select_order()
    assert page.complete_work_button.isEnabled()
    page.complete_work_button.click()
    assert actions[-1][0] == "complete_engine_maintenance"

    execution_request["status"] = "COMPLETED_AWAITING_RELEASE"
    work_order["lifecycle_status"] = "COMPLETED"
    page.update_snapshot({"maintenance": maintenance_data})
    select_order()
    assert page.release_machine_button.isEnabled()
    page.release_machine_button.click()
    assert actions[-1][0] == "release_engine_maintenance"
    page.close()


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
    assert len(window._last_snapshot["orders"]) == 25
    first_run = window._last_snapshot["demo_production"]["run_id"]
    first_order = window._last_snapshot["demo_production"]["order_id"]
    assert first_run and first_order
    assert window._last_snapshot["demo_production"]["packaged_quantity"] == 0
    assert window._last_snapshot["demo_production"]["target_quantity"] == 25
    window.pause_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "HELD")
    window.resume_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "RUNNING")
    window.stop_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "STOPPED")

    window.start_button.click()
    assert wait_until(application, lambda: window._last_snapshot["engine_status"] == "RUNNING")
    assert len(window._last_snapshot["orders"]) == 25
    assert window._last_snapshot["demo_production"]["run_id"] == first_run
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
    window.start_button.click()
    assert wait_until(application, lambda: window.error_banner.isVisible())
    assert "explicit recovery" in window.error_banner.text()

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

    window.close()
    assert not window.worker_thread.isRunning()
    database = observations["database"]
    assert database.created_thread == worker_thread_id
    assert database.closed_thread == worker_thread_id
    assert [action for action, _thread_id in calls].count("stop") == 1
    assert [action for action, _thread_id in calls].count("force_stop") == 1

    closing_calls: list[tuple[str, int]] = []
    closing_observations: dict[str, Any] = {}
    closing_window = MainWindow(
        lambda: make_services(
            str(tmp_path / "close-running.db"),
            calls=closing_calls,
            observations=closing_observations,
        )
    )
    closing_window.show()
    assert wait_until(application, lambda: closing_window._last_snapshot is not None)
    closing_window.start_button.click()
    assert wait_until(
        application,
        lambda: closing_window._last_snapshot["engine_status"] == "RUNNING",
    )
    closing_window.close()
    assert closing_observations["engine"].status.value == "RUNNING"
    assert [action for action, _thread_id in closing_calls] == ["start"]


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
