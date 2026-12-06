"""Offscreen integration tests for the dedicated MES HMI."""

from __future__ import annotations

from functools import partial
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QMessageBox

from HMI.mes.main_window import MESMainWindow, PAGE_LABELS
from HMI.mes.pages import (
    CustomerOrderDialog,
    CustomerOrdersPage,
    GenealogyPage,
    LiveTrackingPage,
    ProductionQueuePage,
    ReportsPage,
    WorkOrdersPage,
)
from HMI.mes.workers import MESRuntimeServices, create_mes_runtime_services
from lampline.core.engine_ipc import MESProductionGateway, ProductionEngineClient
from lampline.core.engine import ProductionEngine
from lampline.core.models import ComponentType, LampVariant
from lampline.mes import MESService
from lampline.storage.database import Database


class ThreadRecordingDatabase(Database):
    def __init__(self, path: Path, observations: dict[str, Any]) -> None:
        self.created_thread = threading.get_ident()
        self.closed_thread: int | None = None
        self.observations = observations
        super().__init__(path)
        observations["database"] = self

    def close(self) -> None:
        self.closed_thread = threading.get_ident()
        super().close()


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def wait_until(application: QApplication, predicate: Any, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        application.processEvents()
        if predicate():
            return True
        application.thread().msleep(10)
    application.processEvents()
    return bool(predicate())


def runtime_factory(path: Path, reports: Path, observations: dict[str, Any]):
    def create() -> MESRuntimeServices:
        database = ThreadRecordingDatabase(path, observations)
        try:
            client = ProductionEngineClient(database)
            gateway = MESProductionGateway(database, client)
            mes = MESService(database, gateway, reports_directory=reports)
        except Exception:
            database.close()
            raise
        observations["engine_constructions"] = 0
        return MESRuntimeServices(database, client, mes)

    return create


def test_mes_window_starts_navigates_and_closes_worker_services(
    application: QApplication, tmp_path: Path
) -> None:
    observations: dict[str, Any] = {}
    window = MESMainWindow(
        runtime_factory(
            tmp_path / "mes-hmi.db", tmp_path / "reports", observations
        )
    )
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)
    assert len(window._pages) == len(PAGE_LABELS) == 8
    assert tuple(button.text() for button in window._nav_buttons) == PAGE_LABELS
    for index, button in enumerate(window._nav_buttons):
        button.click()
        assert window.stack.currentIndex() == index

    worker_thread_id = observations["database"].created_thread
    assert worker_thread_id != threading.get_ident()
    window.close()
    assert not window.worker_thread.isRunning()
    assert observations["database"].closed_thread == worker_thread_id
    assert observations["engine_constructions"] == 0


def test_default_mes_runtime_opens_the_shared_database_engine_and_services(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "shared-runtime.db"
    window = MESMainWindow(partial(create_mes_runtime_services, database_path))
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)
    assert window._snapshot["engine_status"] == "UNAVAILABLE"
    assert window._snapshot["engine_connection"] == "Unavailable"
    window.close()
    assert database_path.exists()
    assert not window.worker_thread.isRunning()


def test_customer_order_queue_and_report_actions_run_in_worker(
    application: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: dict[str, Any] = {}
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    window = MESMainWindow(
        runtime_factory(
            tmp_path / "orders.db", tmp_path / "reports", observations
        )
    )
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)

    window._request(
        "create_customer_order",
        {
            "customer_id": "__new__",
            "customer_name": "HMI Test Customer",
            "email": "hmi@example.test",
            "phone": "555-0123",
            "requested_delivery_at": datetime.now(timezone.utc) + timedelta(days=8),
            "priority": "HIGH",
            "notes": "Entered through the MES worker",
            "lines": [
                {"variant": "Basic", "quantity": 2},
                {"variant": "Smart", "quantity": 1},
            ],
        },
    )
    assert wait_until(
        application,
        lambda: len(window._snapshot["customer_orders"]) == 1,
    )
    assert window._page(CustomerOrdersPage).table.rowCount() == 1
    order = window._snapshot["customer_orders"][0]
    dialog = CustomerOrderDialog(
        tuple(window._snapshot["customers"]), existing_order=order
    )
    assert dialog.variant_inputs == {}
    assert "Basic: 2" in dialog.quantities_label.text()
    assert dialog.delivery.dateTime().isValid()
    dialog.reject()

    window._on_page_action(
        "confirm_customer_order", {"customer_order_id": order.customer_order_id}
    )
    assert wait_until(
        application,
        lambda: window._snapshot["customer_orders"][0].status.value == "Confirmed",
    )
    window._on_page_action(
        "queue_confirmed_order", {"customer_order_id": order.customer_order_id}
    )
    assert wait_until(application, lambda: len(window._snapshot["queue"]) == 2)
    work_orders = window._snapshot["work_orders"]
    basic_work_order = next(
        item for item in work_orders if item.variant.value == "Basic"
    )
    assert basic_work_order.ordered_quantity == 2
    assert all(not item.engine_order_ids for item in work_orders)
    assert window._snapshot["engine_status"] == "UNAVAILABLE"
    assert window._page(WorkOrdersPage).table.rowCount() == 2
    assert window._page(LiveTrackingPage).table.rowCount() == 2
    work_orders_page = window._page(WorkOrdersPage)
    basic_row = next(
        row
        for row in range(work_orders_page.table.rowCount())
        if work_orders_page.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        == basic_work_order.work_order_id
    )
    work_orders_page.table.selectRow(basic_row)
    work_orders_page.plan_spin.setValue(1)
    work_orders_page.plan_button.click()
    assert wait_until(
        application,
        lambda: next(
            item
            for item in window._snapshot["work_orders"]
            if item.work_order_id == basic_work_order.work_order_id
        ).planned_quantity
        == 1,
    )
    assert next(
        item
        for item in window._snapshot["work_orders"]
        if item.work_order_id == basic_work_order.work_order_id
    ).ordered_quantity == 2

    queue_page = window._page(ProductionQueuePage)
    queue_page.table.selectRow(0)
    queue_page.schedule_button.click()
    assert wait_until(
        application,
        lambda: any(entry.planned_start_at is not None for entry in window._snapshot["queue"]),
    )
    queue_page.hold_button.click()
    assert wait_until(
        application,
        lambda: any(entry.status.value == "On Hold" for entry in window._snapshot["queue"]),
    )
    queue_page.unhold_button.click()
    assert wait_until(
        application,
        lambda: all(entry.status.value == "Queued" for entry in window._snapshot["queue"]),
    )

    window._request("create_sample_orders", {"count": 1})
    assert wait_until(
        application,
        lambda: any(item.is_sample for item in window._snapshot["customer_orders"]),
    )
    assert len(window._snapshot["queue"]) == 2

    reports = next(page for page in window._pages if isinstance(page, ReportsPage))
    assert reports.save_location.text() == "reports"
    reports.save_location.setText(str(tmp_path / "reports"))
    reports.save_location.clear()
    reports._export()
    assert "Enter a folder path" in reports.feedback.text()
    reports.save_location.setText(str(tmp_path / "reports"))
    reports.report_type.setCurrentText("product-variant")
    reports.file_format.setCurrentText("CSV")
    reports.export_button.click()
    assert wait_until(application, lambda: "Report exported:" in reports.feedback.text())
    report_path = Path(reports.feedback.text().split("Report exported: ", 1)[1])
    assert report_path.is_file()
    assert report_path.parent == tmp_path / "reports"

    invalid_location = tmp_path / "not-a-folder"
    invalid_location.write_text("not a folder", encoding="utf-8")
    reports.save_location.setText(str(invalid_location))
    reports.export_button.click()
    assert wait_until(
        application,
        lambda: "invalid report save location" in reports.feedback.text(),
    )
    assert reports.export_button.isEnabled()
    window.close()


def test_customer_order_copy_id_button(application: QApplication) -> None:
    page = CustomerOrdersPage()
    page.set_table(
        (
            "Customer order",
            "Customer",
            "Variants / quantities",
            "Delivery",
            "Status",
            "Type",
        ),
        (
            (
                "21a30e63-b8fe-48a7-8c18-6129b7101111",
                "Example customer",
                "Basic: 1",
                "2026-12-07",
                "Confirmed",
                "Customer",
            ),
        ),
    )
    page.table.item(0, 0).setData(
        Qt.ItemDataRole.UserRole,
        "21a30e63-b8fe-48a7-8c18-6129b7101111",
    )
    page.table.selectRow(0)
    page._selection_changed()

    assert page.copy_id_button.isEnabled()
    page.copy_id_button.click()

    assert QGuiApplication.clipboard().text() == "21a30e63-b8fe-48a7-8c18-6129b7101111"
    assert page.copy_confirmation.text() == "ID copied"
    page.deleteLater()


def test_demo_order_delete_controls_confirm_and_refresh(
    application: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observations: dict[str, Any] = {}
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: None)
    window = MESMainWindow(
        runtime_factory(
            tmp_path / "demo-delete.db", tmp_path / "reports", observations
        )
    )
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)

    window._request("create_sample_orders", {"count": 1})
    assert wait_until(
        application,
        lambda: len(window._snapshot["customer_orders"]) == 1,
    )
    page = window._page(CustomerOrdersPage)
    assert page.delete_demo_button.isEnabled() is False
    page.table.selectRow(0)
    assert page.delete_demo_button.isEnabled()
    page.delete_demo_button.click()
    assert wait_until(application, lambda: not window._snapshot["customer_orders"])

    window._request("create_sample_orders", {"count": 1})
    assert wait_until(
        application,
        lambda: len(window._snapshot["customer_orders"]) == 1,
    )
    order_id = window._snapshot["customer_orders"][0].customer_order_id
    window._request("cancel_customer_order", {"customer_order_id": order_id})
    assert wait_until(
        application,
        lambda: window._snapshot["customer_orders"][0].status.value == "Cancelled",
    )
    assert page.clear_cancelled_demos_button.isEnabled()
    page.clear_cancelled_demos_button.click()
    assert wait_until(application, lambda: not window._snapshot["customer_orders"])
    window.close()


def test_mes_dashboard_excludes_cancelled_demand_and_refresh_creates_no_orders(
    application: QApplication, tmp_path: Path
) -> None:
    database_path = tmp_path / "dashboard-cancelled.db"
    with Database(database_path) as database:
        engine = ProductionEngine(database)
        mes = MESService(database, engine)
        customer = mes.create_customer(
            "Dashboard Test Customer", {"email": "dashboard@example.test"}
        )
        cancelled = mes.create_customer_order(
            customer.customer_id,
            datetime.now(timezone.utc) + timedelta(days=5),
            [{"variant": LampVariant.BASIC, "quantity": 3}],
        )
        mes.confirm_customer_order(cancelled.customer_order_id)
        mes.generate_work_orders(cancelled.customer_order_id)
        mes.cancel_customer_order(cancelled.customer_order_id)

        active = mes.create_customer_order(
            customer.customer_id,
            datetime.now(timezone.utc) + timedelta(days=6),
            [{"variant": LampVariant.SMART, "quantity": 2}],
        )
        mes.confirm_customer_order(active.customer_order_id)
        mes.generate_work_orders(active.customer_order_id)

    observations: dict[str, Any] = {}
    window = MESMainWindow(
        runtime_factory(
            database_path, tmp_path / "dashboard-reports", observations
        )
    )
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)
    assert window._snapshot["totals"]["customer_orders"] == 2
    assert window._snapshot["totals"]["ordered"] == 2
    assert window._snapshot["totals"]["pending_work_orders"] == 1
    assert window._snapshot["variant_summary"]["Basic"]["ordered"] == 0
    assert window._snapshot["variant_summary"]["Smart"]["ordered"] == 2

    window.refresh_requested.emit()
    assert wait_until(
        application,
        lambda: len(window._snapshot["customer_orders"]) == 2,
    )
    assert len(window._snapshot["customer_orders"]) == 2
    window.close()


def test_release_action_requires_operator_confirmation(
    application: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = MESMainWindow(lambda: None)  # type: ignore[arg-type]
    requested: list[tuple[str, object]] = []
    monkeypatch.setattr(
        window, "_request", lambda action, payload: requested.append((action, payload))
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.No,
    )
    window._on_page_action(
        "release_work_order", {"work_order_id": "work-order-auth-test"}
    )
    assert requested == []
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )
    window._on_page_action(
        "release_work_order", {"work_order_id": "work-order-auth-test"}
    )
    assert requested == [
        ("release_work_order", {"work_order_id": "work-order-auth-test"})
    ]
    window.shutdown()


def test_completion_notification_is_deduplicated_in_the_window(
    application: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = MESMainWindow(lambda: None)  # type: ignore[arg-type]
    requested: list[tuple[str, object]] = []
    monkeypatch.setattr(
        window, "_request", lambda action, payload: requested.append((action, payload))
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.No,
    )
    prompt = SimpleNamespace(
        customer_order_id="completed-order-1",
        message="Order complete. Create another?",
    )
    summary = {
        key: {
            "ordered": 0,
            "planned": 0,
            "completed": 0,
            "rejected": 0,
            "reworked": 0,
            "scrapped": 0,
        }
        for key in ("Basic", "Smart", "Premium")
    }
    snapshot = {
        "engine_status": "STOPPED",
        "customer_orders": (),
        "customers": (),
        "customer_by_id": {},
        "work_orders": (),
        "tracking": (),
        "queue": (),
        "queue_by_id": {},
        "prompts": (prompt,),
        "interruptions": (),
        "variant_summary": summary,
        "totals": {},
        "last_tracking_update": None,
    }
    window._on_snapshot(snapshot)
    window._on_snapshot(snapshot)
    assert requested == [
        (
            "confirm_next_order",
            {
                "customer_order_id": "completed-order-1",
                "create_another": False,
            },
        )
    ]
    window.shutdown()


def test_manual_order_form_and_genealogy_search_controls(
    application: QApplication,
) -> None:
    dialog = CustomerOrderDialog(())
    dialog.customer_name.setText("Manual Customer")
    dialog.customer_email.setText("manual@example.test")
    dialog.variant_inputs[next(iter(dialog.variant_inputs))].setValue(3)
    payload = dialog.order_payload()
    assert payload["customer_id"] == "__new__"
    assert payload["lines"] == [{"variant": "Basic", "quantity": 3}]
    dialog.reject()

    window = MESMainWindow(lambda: None)  # type: ignore[arg-type]
    page = next(page for page in window._pages if isinstance(page, GenealogyPage))
    actions: list[tuple[str, object]] = []
    page.action_requested.connect(
        lambda action, values: actions.append((action, values))
    )
    page.mode.setCurrentText("Work Order ID")
    page.reference.setText("work-order-search")
    page.search_button.click()
    assert actions == [
        (
            "search_genealogy",
            {"mode": "Work Order ID", "reference": "work-order-search"},
        )
    ]
    record = SimpleNamespace(
        lamp_id="lamp-genealogy",
        variant=LampVariant.SMART,
        customer_order_id="customer-order",
        work_order_id="work-order",
        engine_order_id="engine-order",
        assembly_record_id="assembly-record",
        final_test_record_id="test-record",
        packaging_record_id="package-record",
        recorded_at=datetime.now(timezone.utc),
        component_batch_ids={
            component: f"batch-{component.name.lower()}"
            for component in ComponentType
        },
        final_test_history=(),
        component_history=(),
    )
    page.show_results((record,))
    displayed = {
        page.result_table.item(row, 2).text()
        for row in range(page.result_table.rowCount())
    }
    assert {f"batch-{component.name.lower()}" for component in ComponentType} <= displayed
    assert "engine-order" in displayed
    window.shutdown()


def test_yes_completion_routes_to_order_creation_choice(
    application: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = MESMainWindow(lambda: None)  # type: ignore[arg-type]
    selected: list[str] = []
    monkeypatch.setattr(
        window,
        "_choose_next_order_creation",
        lambda customer_order_id: selected.append(customer_order_id),
    )
    window._on_action_completed(
        "request-yes",
        "confirm_next_order",
        SimpleNamespace(decision="YES", customer_order_id="completed-order-yes"),
    )
    assert selected == ["completed-order-yes"]
    window.shutdown()


def test_next_order_workflow_accepts_a_new_customer_from_the_hmi(
    application: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = tmp_path / "next-order.db"
    reports = tmp_path / "next-reports"
    database = Database(database_path)
    engine = ProductionEngine(database)
    mes = MESService(database, engine, reports_directory=reports)
    customer = mes.create_customer("Completed Customer", {"email": "done@test"})
    completed = mes.create_customer_order(
        customer.customer_id,
        datetime.now(timezone.utc) + timedelta(days=10),
        [{"variant": "Basic", "quantity": 1}],
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE mes_customer_orders SET status = 'COMPLETED', completion_at = ? "
            "WHERE customer_order_id = ?",
            (datetime.now(timezone.utc).isoformat(), completed.customer_order_id),
        )
    mes.next_order_workflow.confirm_next_order(
        completed.customer_order_id, True, authorized=True
    )
    database.close()

    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: None)
    window = MESMainWindow(
        runtime_factory(
            database_path,
            reports,
            {},
        )
    )
    window.show()
    assert wait_until(application, lambda: window._snapshot is not None)
    window._request(
        "create_manual_next_order",
        {
            "completed_customer_order_id": completed.customer_order_id,
            "customer_id": "__new__",
            "customer_name": "Next Customer",
            "email": "next@example.test",
            "phone": "555-0199",
            "requested_delivery_at": datetime.now(timezone.utc) + timedelta(days=14),
            "priority": "NORMAL",
            "notes": "Genuine customer-requested next order",
            "lines": [{"variant": "Smart", "quantity": 2}],
        },
    )
    assert wait_until(
        application,
        lambda: any(
            order.customer_id != customer.customer_id
            and order.status.value == "Confirmed"
            for order in window._snapshot["customer_orders"]
        ),
    )
    next_order = next(
        order
        for order in window._snapshot["customer_orders"]
        if order.customer_id != customer.customer_id
    )
    next_customer = next(
        item
        for item in window._snapshot["customers"]
        if item["customer_id"] == next_order.customer_id
    )
    assert next_customer["name"] == "Next Customer"
    assert len(window._snapshot["queue"]) == 1
    assert all(not item.engine_order_ids for item in window._snapshot["work_orders"])
    window.close()

