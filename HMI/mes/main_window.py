"""Dedicated worker-backed MES application window."""

from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from HMI.mes.pages import (
    CustomerOrderDialog,
    CustomerOrdersPage,
    DashboardPage,
    GenealogyPage,
    LiveTrackingPage,
    ProductionQueuePage,
    ReportsPage,
    WorkOrdersPage,
)
from HMI.styles import apply_industrial_theme
from HMI.mes.workers import (
    MESRuntimeFactory,
    MESWorker,
    create_mes_runtime_services,
)


PAGE_LABELS = (
    "Dashboard",
    "Customer Orders",
    "Work Orders",
    "Production Queue",
    "Live Tracking",
    "Product Genealogy",
    "Reporting",
)


class MESMainWindow(QMainWindow):
    """Keep MES data operations in a worker and production execution in the engine."""

    action_requested = Signal(str, str, object)
    refresh_requested = Signal()
    shutdown_requested = Signal()

    def __init__(
        self,
        runtime_factory: MESRuntimeFactory = create_mes_runtime_services,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Smart Lamp Production Line · MES")
        self.setMinimumSize(1080, 680)
        self.resize(1440, 900)
        self._shutdown_requested = False
        self._snapshot: dict[str, object] | None = None
        self._announced_completion_ids: set[str] = set()
        self._pending_actions: dict[str, str] = {}
        self._pages: list[QWidget] = []
        self._nav_buttons: list[QPushButton] = []

        central = QWidget(self)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        sidebar = QFrame(central)
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(210)
        sidebar.setMaximumWidth(255)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(14, 18, 12, 16)
        side_layout.setSpacing(7)
        brand = QLabel("SMART LAMP")
        brand.setObjectName("brand")
        side_layout.addWidget(brand)
        subbrand = QLabel("MANUFACTURING EXECUTION")
        subbrand.setObjectName("subtle")
        side_layout.addWidget(subbrand)
        side_layout.addSpacing(20)

        self.stack = QStackedWidget(central)
        constructors: tuple[Callable[[], QWidget], ...] = (
            DashboardPage,
            CustomerOrdersPage,
            WorkOrdersPage,
            ProductionQueuePage,
            LiveTrackingPage,
            GenealogyPage,
            ReportsPage,
        )
        for index, (label, constructor) in enumerate(zip(PAGE_LABELS, constructors)):
            button = QPushButton(label, sidebar)
            button.setObjectName("nav_button")
            button.setCheckable(True)
            button.clicked.connect(
                lambda checked=False, selected=index: self.navigate_to(selected)
            )
            self._nav_buttons.append(button)
            side_layout.addWidget(button)
            page = constructor()
            self._pages.append(page)
            self.stack.addWidget(page)
            action_signal = getattr(page, "action_requested", None)
            if action_signal is not None:
                action_signal.connect(self._on_page_action)
        side_layout.addStretch(1)

        content = QWidget(central)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        toolbar = QWidget(content)
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(18, 12, 18, 12)
        toolbar_layout.addWidget(QLabel("PRODUCTION ENGINE"))
        self.engine_status_label = QLabel("Connecting…")
        self.engine_status_label.setObjectName("status_value")
        toolbar_layout.addWidget(self.engine_status_label)
        toolbar_layout.addStretch(1)
        self.refresh_button = QPushButton("Refresh MES data", toolbar)
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        toolbar_layout.addWidget(self.refresh_button)
        self.error_banner = QLabel(content)
        self.error_banner.setObjectName("error_banner")
        self.error_banner.setWordWrap(True)
        self.error_banner.hide()
        content_layout.addWidget(toolbar)
        content_layout.addWidget(self.error_banner)
        content_layout.addWidget(self.stack, 1)
        root.addWidget(sidebar)
        root.addWidget(content, 1)
        self.setCentralWidget(central)

        self.worker_thread = QThread(self)
        self.worker = MESWorker(runtime_factory)
        self.worker.moveToThread(self.worker_thread)
        self.worker_thread.started.connect(self.worker.initialize)
        self.action_requested.connect(
            self.worker.dispatch, Qt.ConnectionType.QueuedConnection
        )
        self.refresh_requested.connect(
            self.worker.refresh, Qt.ConnectionType.QueuedConnection
        )
        self.shutdown_requested.connect(
            self.worker.shutdown, Qt.ConnectionType.QueuedConnection
        )
        self.worker.snapshot_ready.connect(self._on_snapshot)
        self.worker.action_completed.connect(self._on_action_completed)
        self.worker.error_occurred.connect(self._on_error)
        self.worker_thread.finished.connect(self.worker.deleteLater)
        self.worker_thread.start()
        self.navigate_to(0)
        apply_industrial_theme(self)

    def navigate_to(self, index: int) -> None:
        if not 0 <= index < len(self._pages):
            raise IndexError("unknown MES page")
        self.stack.setCurrentIndex(index)
        for page_index, button in enumerate(self._nav_buttons):
            button.setChecked(page_index == index)

    def _on_page_action(self, action: str, payload: object) -> None:
        values = payload if isinstance(payload, dict) else {}
        if action == "open_order_form":
            self._open_order_form()
            return
        if action == "edit_order_form":
            self._open_order_form(str(values.get("customer_order_id", "")))
            return
        if action == "cancel_customer_order":
            if not self._confirm(
                "Cancel customer order",
                "Cancel this order and its unreleased work orders? Persisted history will be retained.",
            ):
                return
        if action == "confirm_customer_order":
            if not self._confirm(
                "Confirm customer order",
                "Confirm this customer-requested order? Ordered quantities will become fixed.",
            ):
                return
        if action in {
            "queue_confirmed_order",
            "set_planned_quantity",
            "hold_queue",
            "release_queue_hold",
            "schedule_queue",
            "release_work_order",
        }:
            prompts = {
                "queue_confirmed_order": (
                    "Authorize queueing",
                    "Generate the confirmed work orders and add eligible work to the MES queue?",
                ),
                "set_planned_quantity": (
                    "Authorize production plan",
                    "Set the production plan within the customer's ordered quantity?",
                ),
                "hold_queue": (
                    "Authorize queue hold",
                    "Hold this unreleased queued work order?",
                ),
                "release_queue_hold": (
                    "Authorize queue release",
                    "Release this held work order back to the queue?",
                ),
                "schedule_queue": (
                    "Authorize schedule change",
                    "Update the planned start time for this queue entry?",
                ),
                "release_work_order": (
                    "Authorize production release",
                    "Release this work order through the existing production engine? "
                    "This does not start the production line.",
                ),
            }
            title, text = prompts[action]
            if not self._confirm(title, text):
                return
        self._request(action, values)

    def _open_order_form(self, customer_order_id: str | None = None) -> None:
        snapshot = self._snapshot or {}
        customers = tuple(snapshot.get("customers", ()))
        existing = None
        if customer_order_id:
            existing = next(
                (
                    order
                    for order in snapshot.get("customer_orders", ())
                    if order.customer_order_id == customer_order_id
                ),
                None,
            )
            if existing is None:
                self._show_error("The selected order is no longer available.")
                return
        dialog = CustomerOrderDialog(customers, existing_order=existing, parent=self)
        if dialog.exec() != CustomerOrderDialog.DialogCode.Accepted:
            return
        payload = dialog.order_payload()
        if existing is None:
            self._request("create_customer_order", payload)
        else:
            self._request("edit_draft_order", payload)

    def _request(self, action: str, payload: object) -> None:
        request_id = str(uuid4())
        self._pending_actions[request_id] = action
        self.action_requested.emit(request_id, action, payload)

    def _on_snapshot(self, snapshot: object) -> None:
        if not isinstance(snapshot, dict):
            return
        self._snapshot = snapshot
        if snapshot.get("engine_connection") == "Connected":
            self.engine_status_label.setText(
                str(snapshot.get("engine_status", "Unknown"))
            )
            self.engine_status_label.setToolTip("Connected to the operator production engine.")
        else:
            pending_count = len(snapshot.get("pending_release_requests", ()))
            self.engine_status_label.setText(
                f"UNAVAILABLE · {pending_count} release request(s) pending"
            )
            self.engine_status_label.setToolTip(
                str(snapshot.get("engine_error", "The operator production engine is unavailable."))
            )
        for page in self._pages:
            updater = getattr(page, "update_snapshot", None)
            if callable(updater):
                updater(snapshot)
        for prompt in snapshot.get("prompts", ()):
            customer_order_id = prompt.customer_order_id
            if customer_order_id in self._announced_completion_ids:
                continue
            self._announced_completion_ids.add(customer_order_id)
            self._ask_next_order(prompt)

    def _ask_next_order(self, prompt: object) -> None:
        customer_order_id = str(prompt.customer_order_id)
        answer = QMessageBox.question(
            self,
            "Customer order completed",
            prompt.message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        create_another = answer == QMessageBox.StandardButton.Yes
        self._request(
            "confirm_next_order",
            {
                "customer_order_id": customer_order_id,
                "create_another": create_another,
            },
        )

    def _on_action_completed(self, request_id: str, action: str, result: object) -> None:
        self._pending_actions.pop(request_id, None)
        self.error_banner.hide()
        self.statusBar().showMessage(
            f"{action.replace('_', ' ').title()} completed.", 5000
        )
        if action == "order_details":
            self._show_order_details(result)
        elif action == "search_genealogy":
            self._page(GenealogyPage).show_results(result)
        elif action == "export_report":
            self._page(ReportsPage).export_finished(result)
        elif action == "confirm_next_order":
            if getattr(result, "decision", "") == "YES":
                self._choose_next_order_creation(result.customer_order_id)
            else:
                QMessageBox.information(self, "Order complete", result.message)
        elif action == "create_manual_next_order":
            QMessageBox.information(
                self,
                "Next order queued",
                "Customer order "
                f"{result.customer_order.customer_order_id} was confirmed. "
                f"Queued work orders: {', '.join(result.queued_work_order_ids) or 'none'}. "
                "Production still requires an authorized release.",
            )
        elif action == "create_sample_next_order":
            QMessageBox.information(
                self,
                "Sample order queued",
                "Sample customer order "
                f"{result.customer_order.customer_order_id} is ready. "
                "Production still requires an authorized release.",
            )
        elif action == "create_sample_orders":
            QMessageBox.information(
                self,
                "Demo orders generated",
                f"Created or retrieved {len(result)} built-in sample customer orders. "
                "They remain drafts until confirmed.",
            )
        elif action == "queue_confirmed_order":
            queued = result["queued_work_order_ids"]
            QMessageBox.information(
                self,
                "Work orders queued",
                f"Work orders queued: {', '.join(queued) or 'all eligible work was already queued'}.",
            )
        elif action == "create_customer_order":
            QMessageBox.information(
                self,
                "Customer order saved",
                f"Draft customer order {result.customer_order_id} saved. "
                "Confirm it before generating work orders.",
            )
        elif action == "confirm_customer_order":
            QMessageBox.information(
                self,
                "Customer order confirmed",
                f"Order {result.customer_order_id} is confirmed. "
                "Authorize queueing from the Customer Orders page when ready.",
            )
        self.refresh_requested.emit()

    def _on_error(self, request_id: str, message: str) -> None:
        action = self._pending_actions.pop(request_id, "")
        self._show_error(message)
        if action == "export_report":
            self._page(ReportsPage).export_failed(message)

    def _show_order_details(self, details: object) -> None:
        if not isinstance(details, dict):
            return
        order = details["order"]
        customer = details["customer"]
        lines = "\n".join(
            f"  {line.variant.value}: {line.ordered_quantity}"
            for line in order.lines
        )
        history = "\n".join(
            f"  {entry['to_status']} at {entry['changed_at'].isoformat()}"
            for entry in details["history"]
        )
        contact = "\n".join(
            f"  {name.title()}: {value}"
            for name, value in customer.contact_information.items()
            if value
        ) or "  Not provided"
        work_orders = "\n".join(
            f"  {item.work_order_id} · {item.variant.value} · {item.status.value}"
            for item in details["work_orders"]
        ) or "  Not generated"
        QMessageBox.information(
            self,
            "Customer order details",
            f"Customer: {customer.name}\nContact:\n{contact}\n"
            f"Customer order: {order.customer_order_id}\n"
            f"Type: {'Sample/demo' if order.is_sample else 'Customer'}\n"
            f"Status: {order.status.value}\n"
            f"Requested delivery: {order.requested_delivery_at.isoformat()}\n"
            f"Lines:\n{lines}\nWork orders:\n{work_orders}\nHistory:\n{history}",
        )

    def _choose_next_order_creation(self, completed_order_id: str) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Create next customer order")
        dialog.setText(
            "The completed order PDF has been generated. Choose how to enter the next order."
        )
        manual = dialog.addButton(
            "Manual customer order", QMessageBox.ButtonRole.AcceptRole
        )
        sample = dialog.addButton(
            "Generate sample/demo order", QMessageBox.ButtonRole.ActionRole
        )
        dialog.addButton("Not now", QMessageBox.ButtonRole.RejectRole)
        dialog.exec()
        if dialog.clickedButton() is manual:
            self._open_next_order_form(completed_order_id)
        elif dialog.clickedButton() is sample:
            if self._confirm(
                "Generate sample order",
                "Generate a built-in demonstration order and queue its work? "
                "No production will be released automatically.",
            ):
                self._request(
                    "create_sample_next_order",
                    {"completed_customer_order_id": completed_order_id},
                )

    def _open_next_order_form(self, completed_order_id: str) -> None:
        customers = tuple((self._snapshot or {}).get("customers", ()))
        dialog = CustomerOrderDialog(customers, parent=self)
        if dialog.exec() != CustomerOrderDialog.DialogCode.Accepted:
            return
        payload = dialog.order_payload()
        payload["completed_customer_order_id"] = completed_order_id
        self._request("create_manual_next_order", payload)

    def _confirm(self, title: str, text: str) -> bool:
        return (
            QMessageBox.question(
                self,
                title,
                text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _show_error(self, message: str) -> None:
        self.error_banner.setText(message)
        self.error_banner.show()
        self.statusBar().showMessage(message)

    def _page(self, page_type: type[QWidget]):
        return next(page for page in self._pages if isinstance(page, page_type))

    def shutdown(self) -> None:
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        if self.worker_thread.isRunning():
            self.shutdown_requested.emit()
            self.worker_thread.wait()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.shutdown()
        event.accept()

