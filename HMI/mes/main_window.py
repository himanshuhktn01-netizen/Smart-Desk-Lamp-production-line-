"""Dedicated worker-backed MES application window."""

from __future__ import annotations

from collections.abc import Callable
from uuid import uuid4

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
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
from HMI.pages.notifications import NotificationsDialog
from HMI.pages.production_line import ProductionLinePage
from HMI.responsive_toolbar import ResponsiveFlowLayout
from HMI.styles import apply_industrial_theme
from HMI.mes.workers import (
    MESRuntimeFactory,
    MESWorker,
    create_mes_runtime_services,
)


PAGE_LABELS = (
    "Dashboard",
    "Production Line",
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
        self._engine_diagnostic_active = False
        self._announced_completion_ids: set[str] = set()
        self._pending_actions: dict[str, str] = {}
        self._notifications_dialog: NotificationsDialog | None = None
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
            ProductionLinePage,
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
        self.notifications_button = QPushButton("Notifications", sidebar)
        self.notifications_button.setObjectName("notifications_button")
        self.notifications_button.clicked.connect(self.open_notifications_dialog)
        side_layout.addWidget(self.notifications_button)

        content = QWidget(central)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        toolbar = QWidget(content)
        toolbar.setObjectName("mes_toolbar")
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(18, 10, 18, 10)
        toolbar_layout.setSpacing(5)
        status_widget = QWidget(toolbar)
        status_widget.setObjectName("mes_toolbar_status")
        status_row = ResponsiveFlowLayout(
            status_widget, horizontal_spacing=12, vertical_spacing=4
        )
        engine_heading = QLabel("PRODUCTION ENGINE", status_widget)
        status_row.addWidget(engine_heading)
        self.engine_status_label = QLabel("Connecting…")
        self.engine_status_label.setObjectName("status_value")
        status_row.addWidget(self.engine_status_label)
        self.production_profile_label = QLabel("NEXT RUN · MULTI VARIANT")
        self.production_profile_label.setObjectName("status_value")
        status_row.addWidget(self.production_profile_label)
        self.demo_run_progress_label = QLabel("DEMO RUN · no run yet")
        self.demo_run_progress_label.setObjectName("subtle")
        status_row.addWidget(self.demo_run_progress_label)
        self.current_order_label = QLabel("CURRENT ORDER · —")
        self.current_order_label.setObjectName("subtle")
        status_row.addWidget(self.current_order_label)
        self.auto_demo_checkbox = QCheckBox("Auto Demo Mode", status_widget)
        self.auto_demo_checkbox.setChecked(True)
        self.auto_demo_checkbox.toggled.connect(
            lambda checked: self._request("set_auto_demo_mode", {"enabled": checked})
        )
        status_row.addWidget(self.auto_demo_checkbox)
        for label in (
            engine_heading,
            self.engine_status_label,
            self.production_profile_label,
            self.demo_run_progress_label,
            self.current_order_label,
        ):
            label.setWordWrap(True)
            label.setMinimumWidth(120)
            label.setMaximumWidth(360)
        toolbar_layout.addWidget(status_widget)

        controls_widget = QWidget(toolbar)
        controls_widget.setObjectName("mes_toolbar_controls")
        controls_layout = ResponsiveFlowLayout(controls_widget)
        production_group = QGroupBox("Production", controls_widget)
        production_layout = QHBoxLayout(production_group)
        production_layout.setContentsMargins(8, 6, 8, 6)
        production_layout.setSpacing(6)
        order_group = QGroupBox("Orders", controls_widget)
        order_layout = QHBoxLayout(order_group)
        order_layout.setContentsMargins(8, 6, 8, 6)
        order_layout.setSpacing(6)
        simulation_group = QGroupBox("Simulation", controls_widget)
        simulation_layout = QHBoxLayout(simulation_group)
        simulation_layout.setContentsMargins(8, 6, 8, 6)
        simulation_layout.setSpacing(6)
        self.start_production_button = QPushButton("Start Production", toolbar)
        self.start_production_button.setObjectName("primary")
        self.start_production_button.clicked.connect(
            lambda: self._request("start_production", {})
        )
        self.stop_button = QPushButton("Stop (graceful)", toolbar)
        self.force_stop_button = QPushButton("Force Stop", toolbar)
        self.force_stop_button.setObjectName("danger")
        self.reset_button = QPushButton("Reset", toolbar)
        self.reset_button.setObjectName("warning")
        self.pause_button = QPushButton("Pause", toolbar)
        self.resume_button = QPushButton("Resume", toolbar)
        for button in (
            self.start_production_button,
            self.stop_button,
            self.force_stop_button,
            self.reset_button,
            self.pause_button,
            self.resume_button,
        ):
            production_layout.addWidget(button)
        self.discard_current_order_button = QPushButton("Discard Current Order", toolbar)
        self.discard_current_order_button.setObjectName("danger")
        self.discard_current_order_button.setEnabled(False)
        self.discard_current_order_button.clicked.connect(
            lambda: self._request("preview_discard_current_order", {})
        )
        order_layout.addWidget(self.discard_current_order_button)
        self.refresh_button = QPushButton("Refresh MES data", toolbar)
        self.refresh_button.clicked.connect(self.refresh_requested.emit)
        self.speed_spin = QSpinBox(toolbar)
        self.speed_spin.setRange(1, 20)
        self.speed_spin.setValue(12)
        self.speed_spin.setSuffix("x")
        self.speed_spin.valueChanged.connect(
            lambda value: self._request(
                "set_simulation_speed", {"speed": value}
            )
        )
        simulation_layout.addWidget(QLabel("Speed"))
        simulation_layout.addWidget(self.speed_spin)
        simulation_layout.addWidget(self.refresh_button)
        controls_layout.addWidget(production_group)
        controls_layout.addWidget(order_group)
        controls_layout.addWidget(simulation_group)
        toolbar_layout.addWidget(controls_widget)
        self.stop_button.clicked.connect(lambda: self._request("stop", {}))
        self.force_stop_button.clicked.connect(self._confirm_force_stop)
        self.reset_button.clicked.connect(self._confirm_reset)
        self.pause_button.clicked.connect(
            lambda: self._request("pause", {})
        )
        self.resume_button.clicked.connect(
            lambda: self._request("resume", {})
        )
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
        if action == "delete_demo_order":
            if not self._confirm(
                "Delete demo order",
                "Permanently delete this unlinked draft or cancelled demo order? "
                "Orders with production history cannot be deleted.",
            ):
                return
        if action == "clear_cancelled_demo_orders":
            if not self._confirm(
                "Clear cancelled demo orders",
                "Delete all cancelled demo orders that have no linked work or production history?",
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

    def open_notifications_dialog(self) -> None:
        """Open the shared factory notifications window."""

        if self._notifications_dialog is None:
            self._notifications_dialog = NotificationsDialog(self)
            self._notifications_dialog.acknowledge_all_requested.connect(
                lambda: self._request("acknowledge_notifications", {})
            )
            self._notifications_dialog.finished.connect(self._notifications_dialog_closed)
        if self._snapshot is not None:
            self._notifications_dialog.update_snapshot(self._snapshot)
        self._notifications_dialog.show()
        self._notifications_dialog.raise_()
        self._notifications_dialog.activateWindow()

    def _notifications_dialog_closed(self, result: int) -> None:
        del result
        if self._notifications_dialog is not None:
            self._notifications_dialog.deleteLater()
            self._notifications_dialog = None

    def _on_snapshot(self, snapshot: object) -> None:
        if not isinstance(snapshot, dict):
            return
        self._snapshot = snapshot
        self._update_engine_diagnostic(snapshot)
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
        demo_run = snapshot.get("demo_run")
        if isinstance(demo_run, dict):
            profile = str(demo_run.get("profile", "")).replace("_", " ")
            prefix = "RUN PROFILE" if demo_run.get("status") == "ACTIVE" else "LAST PROFILE"
            self.production_profile_label.setText(f"{prefix} · {profile}")
            self.demo_run_progress_label.setText(
                f"RUN {demo_run.get('status', 'UNKNOWN')} · "
                f"{demo_run.get('completed_order_count', 0)}/10 done · "
                f"{demo_run.get('generated_order_count', 0)}/10 orders · "
                f"{demo_run.get('packaged_quantity', 0)} packed"
            )
            self.demo_run_progress_label.setToolTip(
                f"Run {demo_run.get('run_id', '')}: "
                f"{demo_run.get('completed_order_count', 0)} of 10 orders complete; "
                f"{demo_run.get('generated_order_count', 0)} generated; "
                f"{demo_run.get('packaged_quantity', 0)} lamps packaged."
            )
        else:
            self.production_profile_label.setText("NEXT RUN · MULTI VARIANT")
            self.demo_run_progress_label.setText("DEMO RUN · no run yet")
        current_order = snapshot.get("current_order")
        if isinstance(current_order, dict):
            customer_order_id = str(current_order.get("customer_order_id", "—"))
            self.current_order_label.setText(
                f"ORDER {customer_order_id[:8]} · "
                f"{current_order.get('actual_completed_quantity', 0)}/"
                f"{current_order.get('planned_quantity', 0)}"
            )
            self.current_order_label.setToolTip(
                f"Customer order {customer_order_id}; work order "
                f"{current_order.get('work_order_id', '')}; "
                f"{current_order.get('actual_completed_quantity', 0)} of "
                f"{current_order.get('planned_quantity', 0)} planned lamps completed."
            )
        else:
            self.current_order_label.setText("ORDER · —")
            self.current_order_label.setToolTip("")
        self.discard_current_order_button.setEnabled(
            isinstance(current_order, dict)
            and bool(current_order.get("customer_order_id"))
            and snapshot.get("engine_status") == "RUNNING"
        )
        for page in self._pages:
            updater = getattr(page, "update_snapshot", None)
            if callable(updater):
                updater(snapshot)
        notifications = snapshot.get("notifications", ())
        if isinstance(notifications, (list, tuple)):
            unread = sum(
                1 for item in notifications if isinstance(item, dict) and not item.get("acknowledged")
            )
            self.notifications_button.setText(
                f"Notifications ({unread})" if unread else "Notifications"
            )
        if self._notifications_dialog is not None:
            self._notifications_dialog.update_snapshot(snapshot)
        if "auto_demo_mode" in snapshot:
            self.auto_demo_checkbox.blockSignals(True)
            self.auto_demo_checkbox.setChecked(bool(snapshot["auto_demo_mode"]))
            self.auto_demo_checkbox.blockSignals(False)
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
        elif action == "preview_discard_current_order":
            self._confirm_discard_preview(result)
        elif action == "discard_current_order":
            QMessageBox.information(
                self,
                "Current order discarded",
                "The unfinished quantity was aborted and its production history "
                "was retained. A replacement demo order will be created when "
                "production is explicitly started again.",
            )
        elif action == "delete_demo_order":
            QMessageBox.information(
                self,
                "Demo order deleted",
                f"Demo order {result} was deleted. Production history was not modified.",
            )
        elif action == "clear_cancelled_demo_orders":
            QMessageBox.information(
                self,
                "Cancelled demo orders cleared",
                f"Deleted {len(result)} eligible cancelled demo order(s).",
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

    def _update_engine_diagnostic(self, snapshot: dict[str, object]) -> None:
        diagnostic = snapshot.get("engine_diagnostic")
        if isinstance(diagnostic, dict):
            source = str(diagnostic.get("source", ""))
            message = str(
                diagnostic.get("message", "Unknown Engine Host error")
            ).rstrip(".")
            if source == "system.coordinator_failed":
                retry = diagnostic.get("retry_in_seconds")
                suffix = (
                    ""
                    if retry is None
                    else f" Retrying in {float(retry):g} seconds."
                )
                text = f"Production coordination is retrying: {message}.{suffix}"
            else:
                text = (
                    "Engine execution requires Engine Host restart and recovery: "
                    f"{message}."
                )
            self.statusBar().showMessage(text)
            self._engine_diagnostic_active = True
        elif self._engine_diagnostic_active:
            self.statusBar().clearMessage()
            self._engine_diagnostic_active = False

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

    def _confirm_force_stop(self) -> None:
        if self._confirm(
            "Confirm Force Stop",
            "Immediately abort active machine operations? Affected unfinished "
            "work will be marked aborted and will not resume automatically.",
        ):
            self._request(
                "force_stop",
                {"reason": "operator force stop from MES HMI"},
            )

    def _confirm_reset(self) -> None:
        if self._confirm(
            "Confirm operational reset",
            "Reset operational machine state? Production, QC, fault, scrap, "
            "rework and audit history will be preserved.",
        ):
            self._request("reset", {})

    def _confirm_discard_preview(self, result: object) -> None:
        if result is None:
            self._show_error(
                "There is no single unambiguous active MES order to discard."
            )
            return
        if not isinstance(result, dict):
            self._show_error("The engine returned an invalid discard preview.")
            return
        preview = result
        lines = preview.get("remaining_lines", ())
        quantity_text = ", ".join(
            f"{item['variant']}: {item['quantity']}"
            for item in lines
            if isinstance(item, dict)
        )
        text = (
            f"Discard customer order {preview.get('customer_order_id')} "
            f"({preview.get('customer_name')})?\n\n"
            f"Unfinished quantity: {quantity_text or 'none'} "
            f"({preview.get('remaining_quantity', 0)} lamps)\n"
            f"Already packaged and retained: {preview.get('packaged_quantity', 0)} lamps.\n\n"
            "Active operations for this order will be aborted, its work orders "
            "cancelled, and all history retained. Force-stopped work will not "
            "resume automatically."
        )
        if not self._confirm("Confirm Discard Current Order", text):
            return
        reason, accepted = QInputDialog.getText(
            self,
            "Discard reason",
            "Enter the operator reason for the audit history:",
        )
        if not accepted or not reason.strip():
            return
        self._request(
            "discard_current_order",
            {
                "customer_order_id": str(preview["customer_order_id"]),
                "reason": reason.strip(),
            },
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

