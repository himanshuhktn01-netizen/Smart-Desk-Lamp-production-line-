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
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

from HMI.main_window import PAGE_LABELS, MainWindow
from HMI.pages.machine_monitor import MachineMonitorPage
from HMI.pages.production_line import ProductionLinePage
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


def close_window(application: QApplication, window: MainWindow) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            QMessageBox,
            "question",
            lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
        )
        window.close()
    assert wait_until(
        application,
        lambda: not window.worker_thread.isRunning() and not window.isVisible(),
        timeout=12.0,
    )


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


def test_window_has_six_navigable_pages(application: QApplication, tmp_path: Any) -> None:
    """The fault dialog remains separate from the six primary navigation pages."""

    window = MainWindow(lambda: make_services(str(tmp_path / "line.db")))
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    assert len(window._pages) == len(PAGE_LABELS) == 6
    assert window.stack.count() == 6
    assert tuple(button.text() for button in window._nav_buttons) == PAGE_LABELS
    assert tuple(
        button.text()
        for button in (
            window.start_button,
            window.stop_button,
            window.clear_previous_orders_button,
            window.force_stop_button,
            window.reset_button,
            window.pause_button,
            window.resume_button,
        )
    ) == (
        "Start",
        "Stop (graceful)",
        "Clear Previous Orders",
        "Force Stop",
        "Reset",
        "Pause",
        "Resume",
    )

    for index, button in enumerate(window._nav_buttons):
        button.click()
        assert window.stack.currentIndex() == index

    window.fault_button.click()
    application.processEvents()
    assert window._fault_dialog is not None
    assert window.stack.count() == 6
    assert "not authenticated or configured" in window._fault_dialog.authorization_notice.text()
    close_window(application, window)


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
    close_window(application, window)
    assert database_path.exists()


def test_machine_and_production_pages_render_without_clipped_cards(
    application: QApplication,
    tmp_path: Any,
) -> None:
    window = MainWindow(
        partial(create_runtime_services, tmp_path / "page-layouts.db")
    )
    try:
        window.show()
        assert wait_until(application, lambda: window._last_snapshot is not None)
        for width, height in ((1280, 720), (1366, 768), (1600, 900)):
            window.resize(width, height)
            window.navigate_to(2)
            application.processEvents()
            monitor = window._pages[2]
            assert isinstance(monitor, MachineMonitorPage)
            monitor_rects = [
                QRect(card.mapTo(monitor.cards_container, QPoint(0, 0)), card.size())
                for card in monitor.cards
            ]
            assert all(monitor.cards_container.rect().contains(rect) for rect in monitor_rects)
            assert all(
                not rect.intersects(other)
                for index, rect in enumerate(monitor_rects)
                for other in monitor_rects[index + 1 :]
            )
            for card in monitor.cards:
                for label in card.findChildren(QLabel):
                    if not label.isVisible() or not label.wordWrap():
                        continue
                    label_rect = QRect(label.mapTo(card, QPoint(0, 0)), label.size())
                    assert card.rect().contains(label_rect)
                    assert label.heightForWidth(label.width()) <= label.height() + 1

            window.navigate_to(1)
            application.processEvents()
            line_page = window._pages[1]
            assert isinstance(line_page, ProductionLinePage)
            component_routes = {
                card.parentWidget() for card in line_page.component_cards.values()
            }
            route_rects = []
            for route in component_routes:
                route_rect = QRect(
                    route.mapTo(line_page.component_container, QPoint(0, 0)),
                    route.size(),
                )
                assert line_page.component_container.rect().contains(route_rect)
                route_rects.append(route_rect)
                card = next(
                    card
                    for card in line_page.component_cards.values()
                    if card.parentWidget() is route
                )
                card_rect = QRect(card.mapTo(route, QPoint(0, 0)), card.size())
                assert route.rect().contains(card_rect)
            assert all(
                not rect.intersects(other)
                for index, rect in enumerate(route_rects)
                for other in route_rects[index + 1 :]
            )
            for card in line_page.downstream_cards.values():
                rect = QRect(
                    card.mapTo(line_page.downstream_container, QPoint(0, 0)),
                    card.size(),
                )
                assert line_page.downstream_container.rect().contains(rect)
            assert not window.grab().isNull()
            assert window.grab().size() == window.size()
    finally:
        close_window(application, window)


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
    close_window(application, window)
    database = observations["database"]
    assert database.created_thread == worker_thread_id
    assert database.closed_thread == worker_thread_id
    assert [action for action, _thread_id in calls].count("stop") == 2
    assert [action for action, _thread_id in calls].count("force_stop") == 1


def test_close_while_running_waits_for_current_operation_to_finish(
    application: QApplication,
    tmp_path: Any,
) -> None:
    calls: list[tuple[str, int]] = []
    observations: dict[str, Any] = {}

    def factory() -> RuntimeServices:
        services = make_services(
            str(tmp_path / "graceful-close.db"),
            calls=calls,
            observations=observations,
        )
        services.engine.set_simulation_speed(20)
        services.engine.request_production(
            LampVariant.BASIC,
            shipping_information={"source": "graceful-close-test"},
        )
        services.engine.start()
        return services

    window = MainWindow(factory)
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    assert wait_until(
        application,
        lambda: window._last_snapshot["engine_status"] == "RUNNING",
    )
    assert any(
        machine["job"] is not None and machine["job"]["status"] == "RUNNING"
        for machine in window._last_snapshot["machines"]
    )

    close_window(application, window)

    assert any(action == "stop" for action, _thread_id in calls)
    assert not any(action == "force_stop" for action, _thread_id in calls)
    assert window._last_snapshot["engine_status"] == "STOPPED"
    database = observations["database"]
    with Database(database.path) as reopened:
        with reopened.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM machine_interruption_records"
            ).fetchone()[0] == 0


def test_close_while_stopping_waits_for_the_engine_to_reach_stopped(
    application: QApplication,
    tmp_path: Any,
) -> None:
    calls: list[tuple[str, int]] = []

    def factory() -> RuntimeServices:
        services = make_services(str(tmp_path / "stopping-close.db"), calls=calls)
        services.engine.set_simulation_speed(20)
        services.engine.request_production(
            LampVariant.BASIC,
            shipping_information={"source": "stopping-close-test"},
        )
        services.engine.start()
        return services

    window = MainWindow(factory)
    window.show()
    assert wait_until(
        application,
        lambda: window._last_snapshot is not None
        and window._last_snapshot["engine_status"] == "RUNNING",
    )
    window.stop_button.click()
    assert wait_until(
        application,
        lambda: window._last_snapshot["engine_status"] == "STOPPING",
    )

    close_window(application, window)

    assert window._last_snapshot["engine_status"] == "STOPPED"
    assert [action for action, _thread_id in calls].count("stop") == 2
    assert not any(action == "force_stop" for action, _thread_id in calls)


def test_cancelling_running_close_leaves_production_and_worker_active(
    application: QApplication,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int]] = []

    def factory() -> RuntimeServices:
        services = make_services(str(tmp_path / "cancel-close.db"), calls=calls)
        services.engine.start()
        return services

    window = MainWindow(factory)
    window.show()
    assert wait_until(
        application,
        lambda: window._last_snapshot is not None
        and window._last_snapshot["engine_status"] == "RUNNING",
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Cancel,
    )

    window.close()
    application.processEvents()

    assert window.isVisible()
    assert window.worker_thread.isRunning()
    assert window._last_snapshot["engine_status"] == "RUNNING"
    assert not any(action == "stop" for action, _thread_id in calls)

    window.stop_button.click()
    assert wait_until(
        application,
        lambda: window._last_snapshot["engine_status"] == "STOPPED",
    )
    close_window(application, window)


def test_stopped_close_does_not_block_while_worker_closes_database(
    application: QApplication,
    tmp_path: Any,
) -> None:
    close_started = threading.Event()
    allow_database_close = threading.Event()

    class DelayedCloseDatabase(RecordingDatabase):
        def close(self) -> None:
            close_started.set()
            allow_database_close.wait(timeout=5)
            super().close()

    def factory() -> RuntimeServices:
        database = DelayedCloseDatabase(str(tmp_path / "async-close.db"))
        engine = RecordingEngine(database, [])
        return RuntimeServices(database, engine, FakeFaultManager())

    window = MainWindow(factory)
    window.show()
    assert wait_until(application, lambda: window._last_snapshot is not None)
    started_at = time.monotonic()
    window.close()
    assert time.monotonic() - started_at < 0.5
    try:
        assert wait_until(application, close_started.is_set)
        assert window.worker_thread.isRunning()
        assert window.isVisible()
    finally:
        allow_database_close.set()
    assert wait_until(
        application,
        lambda: not window.worker_thread.isRunning() and not window.isVisible(),
        timeout=5.0,
    )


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

    close_window(application, window)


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
    close_window(application, window)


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
    close_window(application, window)
