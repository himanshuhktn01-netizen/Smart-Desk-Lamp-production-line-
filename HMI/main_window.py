"""Primary operator window and thread-safe production controls."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from HMI.fault_dashboard import FaultDashboardDialog
from HMI.pages.inventory_bins import InventoryBinsPage
from HMI.pages.machine_monitor import MachineMonitorPage
from HMI.pages.notifications import NotificationsDialog
from HMI.pages.overview import OverviewPage
from HMI.pages.production_history import ProductionHistoryPage
from HMI.pages.production_line import ProductionLinePage
from HMI.pages.qc import QualityControlPage
from HMI.responsive_toolbar import ResponsiveFlowLayout
from HMI.styles import apply_industrial_theme
from HMI.workers import HMIWorker, RuntimeFactory


PAGE_LABELS = (
    "Overview",
    "Production Line",
    "Machine Monitoring",
    "Quality Control",
    "Inventory & BINs",
    "Production History",
)


class MainWindow(QMainWindow):
    """Responsive HMI whose database-backed services remain in a worker thread."""

    action_requested = Signal(str, object)
    refresh_requested = Signal()
    shutdown_requested = Signal()

    def __init__(
        self,
        runtime_factory: RuntimeFactory,
        *,
        admin_authorized: Callable[[], bool] | None = None,
        actor_id: str = "operator",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Smart Lamp Production Line · Operator HMI")
        self.setMinimumSize(900, 600)
        self.resize(1280, 800)
        self._admin_authorized = admin_authorized
        self._actor_id = actor_id
        self._shutdown_requested = False
        self._close_after_graceful_stop = False
        self._allow_close_after_shutdown = False
        self._clear_preflight_pending = False
        self._clear_orders_dialog: QDialog | None = None
        self._last_snapshot: dict[str, object] | None = None
        self._engine_diagnostic_active = False
        self._fault_dialog: FaultDashboardDialog | None = None
        self._notifications_dialog: NotificationsDialog | None = None
        self._nav_buttons: list[QPushButton] = []
        self._pages: list[QWidget] = []

        central = QWidget(self)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        sidebar = QFrame(central)
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(205)
        sidebar.setMaximumWidth(250)
        side_layout = QVBoxLayout(sidebar)
        side_layout.setContentsMargins(14, 18, 12, 16)
        side_layout.setSpacing(7)
        brand = QLabel("SMART LAMP")
        brand.setObjectName("brand")
        side_layout.addWidget(brand)
        subbrand = QLabel("PRODUCTION CONTROL")
        subbrand.setObjectName("subtle")
        side_layout.addWidget(subbrand)
        side_layout.addSpacing(20)

        self.stack = QStackedWidget(central)
        page_constructors: tuple[Callable[[], QWidget], ...] = (
            OverviewPage,
            ProductionLinePage,
            MachineMonitorPage,
            QualityControlPage,
            InventoryBinsPage,
            ProductionHistoryPage,
        )
        for index, (label, constructor) in enumerate(zip(PAGE_LABELS, page_constructors)):
            button = QPushButton(label, sidebar)
            button.setObjectName("nav_button")
            button.setProperty("page_index", index)
            button.setCheckable(True)
            button.clicked.connect(
                lambda checked=False, selected=index: self.navigate_to(selected)
            )
            self._nav_buttons.append(button)
            side_layout.addWidget(button)
            page = constructor()
            self._pages.append(page)
            self.stack.addWidget(page)
            if isinstance(page, MachineMonitorPage):
                page.machine_action_requested.connect(self._machine_action)
        side_layout.addStretch(1)
        self.notifications_button = QPushButton("Notifications", sidebar)
        self.notifications_button.setObjectName("notifications_button")
        self.notifications_button.clicked.connect(self.open_notifications_dialog)
        side_layout.addWidget(self.notifications_button)
        self.fault_button = QPushButton("Fault Dashboard", sidebar)
        self.fault_button.setObjectName("fault_dashboard_button")
        self.fault_button.clicked.connect(self.open_fault_dashboard)
        side_layout.addWidget(self.fault_button)

        content = QWidget(central)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        toolbar = QWidget(content)
        toolbar.setObjectName("operator_toolbar")
        toolbar_layout = QVBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(18, 10, 18, 10)
        toolbar_layout.setSpacing(5)
        status_widget = QWidget(toolbar)
        status_widget.setObjectName("operator_toolbar_status")
        status_row = ResponsiveFlowLayout(
            status_widget, horizontal_spacing=12, vertical_spacing=4
        )
        line_label = QLabel("LINE", status_widget)
        status_row.addWidget(line_label)
        self.engine_status_label = QLabel("Connecting…")
        self.engine_status_label.setObjectName("status_value")
        status_row.addWidget(self.engine_status_label)
        self.production_profile_label = QLabel("NEXT RUN · BASIC ONLY")
        self.production_profile_label.setObjectName("status_value")
        status_row.addWidget(self.production_profile_label)
        self.demo_run_progress_label = QLabel("DEMO RUN · no run yet")
        self.demo_run_progress_label.setObjectName("subtle")
        status_row.addWidget(self.demo_run_progress_label)
        self.current_order_label = QLabel("CURRENT ORDER · —")
        self.current_order_label.setObjectName("subtle")
        status_row.addWidget(self.current_order_label)
        self.auto_demo_checkbox = QCheckBox("Auto Demo", status_widget)
        self.auto_demo_checkbox.setChecked(True)
        self.auto_demo_checkbox.toggled.connect(
            lambda checked: self._dispatch("set_auto_demo_mode", checked)
        )
        status_row.addWidget(self.auto_demo_checkbox)
        for label in (
            line_label,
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
        controls_widget.setObjectName("operator_toolbar_controls")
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
        self.speed_spin = QSpinBox(toolbar)
        self.speed_spin.setRange(1, 20)
        self.speed_spin.setValue(12)
        self.speed_spin.setSuffix("x")
        self.speed_spin.valueChanged.connect(
            lambda value: self._dispatch("set_simulation_speed", value)
        )
        simulation_layout.addWidget(QLabel("Speed"))
        simulation_layout.addWidget(self.speed_spin)
        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("primary")
        self.stop_button = QPushButton("Stop (graceful)")
        self.clear_previous_orders_button = QPushButton("Clear Previous Orders")
        self.clear_previous_orders_button.setObjectName("danger")
        self.force_stop_button = QPushButton("Force Stop")
        self.force_stop_button.setObjectName("danger")
        self.reset_button = QPushButton("Reset")
        self.reset_button.setObjectName("warning")
        self.pause_button = QPushButton("Pause")
        self.resume_button = QPushButton("Resume")
        for button in (
            self.start_button,
            self.stop_button,
            self.force_stop_button,
            self.reset_button,
            self.pause_button,
            self.resume_button,
        ):
            production_layout.addWidget(button)
        order_layout.addWidget(self.clear_previous_orders_button)
        controls_layout.addWidget(production_group)
        controls_layout.addWidget(order_group)
        controls_layout.addWidget(simulation_group)
        toolbar_layout.addWidget(controls_widget)
        self.start_button.clicked.connect(lambda: self._dispatch("start"))
        self.stop_button.clicked.connect(lambda: self._dispatch("stop"))
        self.clear_previous_orders_button.clicked.connect(
            self._request_order_clear_preflight
        )
        self.force_stop_button.clicked.connect(self._confirm_force_stop)
        self.reset_button.clicked.connect(self._confirm_reset)
        self.pause_button.clicked.connect(lambda: self._dispatch("pause"))
        self.resume_button.clicked.connect(lambda: self._dispatch("resume"))

        self.error_banner = QLabel()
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
        self.worker = HMIWorker(runtime_factory)
        self.worker.moveToThread(self.worker_thread)
        self.worker_thread.started.connect(self.worker.initialize)
        self.action_requested.connect(
            self.worker.dispatch, Qt.ConnectionType.QueuedConnection
        )
        self.refresh_requested.connect(self.worker.refresh, Qt.ConnectionType.QueuedConnection)
        self.shutdown_requested.connect(
            self.worker.shutdown, Qt.ConnectionType.QueuedConnection
        )
        self.worker.snapshot_ready.connect(self._on_snapshot)
        self.worker.error_occurred.connect(self._show_error)
        self.worker.operation_completed.connect(self._on_operation_completed)
        self.worker.order_clear_preflight_ready.connect(self._on_order_clear_preflight)
        self.worker.orders_cleared.connect(self._on_orders_cleared)
        self.worker_thread.finished.connect(self.worker.deleteLater)
        self.worker_thread.finished.connect(self._on_worker_thread_finished)
        self.worker_thread.start()
        self.navigate_to(0)
        apply_industrial_theme(self)

    def navigate_to(self, index: int) -> None:
        """Switch between the six primary production views."""

        if not 0 <= index < len(self._pages):
            raise IndexError("unknown HMI page")
        self.stack.setCurrentIndex(index)
        for page_index, button in enumerate(self._nav_buttons):
            button.setChecked(page_index == index)
        page = self._pages[index]
        if page.objectName() == "page_machine_monitoring" and self._last_snapshot:
            page.update_snapshot(self._last_snapshot)  # type: ignore[attr-defined]

    def _dispatch(self, action: str, *arguments: object) -> None:
        """Queue a production or fault action for worker-thread execution."""

        self.action_requested.emit(action, tuple(arguments))

    def _machine_action(self, action: str, machine_id: str) -> None:
        """Route an individual machine control through the production engine."""

        self._dispatch(action, machine_id)

    def _confirm_force_stop(self) -> None:
        answer = QMessageBox.question(
            self,
            "Confirm Force Stop",
            "Interrupt active operations immediately? Work will require inspection.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._dispatch("force_stop", "operator force stop from HMI")

    def _confirm_reset(self) -> None:
        answer = QMessageBox.question(
            self,
            "Confirm Reset",
            "Reset operational state? Persisted production and fault history is preserved.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._dispatch("reset")

    def _request_order_clear_preflight(self) -> None:
        if self._clear_preflight_pending:
            return
        self._clear_preflight_pending = True
        self.clear_previous_orders_button.setEnabled(False)
        self._dispatch("inspect_order_clear")

    def _on_order_clear_preflight(self, result: object) -> None:
        self._clear_preflight_pending = False
        if not isinstance(result, dict):
            self._show_error("Unable to verify whether production orders can be cleared.")
            return
        order_count = result.get("order_count")
        blockers = result.get("blockers", ())
        if not isinstance(order_count, int) or not isinstance(blockers, (tuple, list)):
            self._show_error("The order-clear safety check returned invalid data.")
            return
        if blockers:
            message = QMessageBox(self)
            message.setIcon(QMessageBox.Icon.Warning)
            message.setWindowTitle("Cannot Clear Previous Orders")
            message.setText(
                f"Eligible standalone orders: {order_count}.\n\n"
                "Resolve these conditions first:\n• "
                + "\n• ".join(str(blocker) for blocker in blockers)
            )
            message.setStandardButtons(QMessageBox.StandardButton.Ok)
            message.open()
            return
        self._open_order_clear_confirmation(order_count)

    def _open_order_clear_confirmation(self, order_count: int) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Clear Previous Orders")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        layout = QVBoxLayout(dialog)
        count_label = QLabel(
            f"Standalone production orders that will be cleared: {order_count}",
            dialog,
        )
        count_label.setObjectName("clear_order_count")
        count_label.setWordWrap(True)
        layout.addWidget(count_label)
        explanation = QLabel(
            "MES-linked customer orders and their work-order records are retained. "
            "Quality, inventory, finished-product, fault, scrap, rework, genealogy, "
            "and unrelated audit history is not deleted.",
            dialog,
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        layout.addWidget(QLabel("Type exactly CLEAR ALL ORDERS to continue:", dialog))
        confirmation = QLineEdit(dialog)
        confirmation.setObjectName("clear_orders_confirmation")
        layout.addWidget(confirmation)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, dialog)
        clear_button = buttons.addButton(
            "Clear Orders", QDialogButtonBox.ButtonRole.DestructiveRole
        )
        clear_button.setObjectName("confirm_clear_orders")
        clear_button.setEnabled(False)
        confirmation.textChanged.connect(
            lambda value: clear_button.setEnabled(value == "CLEAR ALL ORDERS")
        )
        clear_button.clicked.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.finished.connect(
            lambda result, current=dialog, field=confirmation:
            self._order_clear_dialog_finished(current, result, field.text())
        )
        self._clear_orders_dialog = dialog
        dialog.open()

    def _order_clear_dialog_finished(
        self, dialog: QDialog, result: int, confirmation_text: str
    ) -> None:
        if self._clear_orders_dialog is dialog:
            self._clear_orders_dialog = None
        dialog.deleteLater()
        if (
            result == int(QDialog.DialogCode.Accepted)
            and confirmation_text == "CLEAR ALL ORDERS"
        ):
            self._dispatch("clear_previous_orders", confirmation_text)

    def _on_orders_cleared(self, order_count: int) -> None:
        self.statusBar().showMessage(
            f"Cleared {order_count} standalone production order(s); MES and quality history retained.",
            8000,
        )

    def _on_snapshot(self, snapshot: object) -> None:
        if not isinstance(snapshot, dict):
            return
        self._last_snapshot = snapshot
        self._update_engine_diagnostic(snapshot)
        engine_status = str(snapshot.get("engine_status", "Unknown"))
        self.engine_status_label.setText(engine_status)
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
            self.production_profile_label.setText("NEXT RUN · BASIC ONLY")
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
        for page in self._pages:
            updater = getattr(page, "update_snapshot", None)
            if callable(updater):
                updater(snapshot)
        self._update_control_availability(engine_status)
        if self._fault_dialog is not None:
            self._fault_dialog.update_faults(
                snapshot.get("faults", ()),
                snapshot.get("fault_history", ()),
            )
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
        if self._close_after_graceful_stop and engine_status == "STOPPED":
            self._begin_worker_shutdown()

    def _update_control_availability(self, status: str) -> None:
        self.speed_spin.blockSignals(True)
        if self._last_snapshot is not None:
            pacing = self._last_snapshot.get("pacing")
            if isinstance(pacing, dict):
                self.speed_spin.setValue(int(pacing.get("simulation_speed", 12)))
        self.speed_spin.blockSignals(False)
        self.speed_spin.setEnabled(status == "STOPPED")
        self.start_button.setEnabled(status == "STOPPED")
        self.stop_button.setEnabled(status in {"RUNNING", "STOPPING", "HELD"})
        self.clear_previous_orders_button.setEnabled(
            status == "STOPPED" and not self._clear_preflight_pending
        )
        self.force_stop_button.setEnabled(status in {"RUNNING", "STOPPING", "HELD"})
        self.reset_button.setEnabled(status == "STOPPED")
        self.pause_button.setEnabled(status == "RUNNING")
        self.resume_button.setEnabled(status == "HELD")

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

    def _show_error(self, message: str) -> None:
        self._clear_preflight_pending = False
        if self._close_after_graceful_stop and message.startswith("Stop failed:"):
            self._close_after_graceful_stop = False
        if self._shutdown_requested and message.startswith("Safe shutdown refused:"):
            self._shutdown_requested = False
        self.error_banner.setText(message)
        self.error_banner.show()
        self.statusBar().showMessage(message)

    def _on_operation_completed(self, action: str) -> None:
        self.error_banner.hide()
        self.statusBar().showMessage(f"{action.replace('_', ' ').title()} completed.", 5000)

    def open_fault_dashboard(self) -> None:
        """Open the independent fault view without affecting primary navigation."""

        if self._fault_dialog is None:
            self._fault_dialog = FaultDashboardDialog(
                self._admin_authorized,
                actor_id=self._actor_id,
                parent=self,
            )
            self._fault_dialog.action_requested.connect(self._forward_fault_action)
            self._fault_dialog.finished.connect(self._fault_dialog_closed)
        if self._last_snapshot is not None:
            self._fault_dialog.update_faults(
                self._last_snapshot.get("faults", ()),
                self._last_snapshot.get("fault_history", ()),
            )
        self._fault_dialog.show()
        self._fault_dialog.raise_()
        self._fault_dialog.activateWindow()

    def _forward_fault_action(self, action: str, arguments: object) -> None:
        if isinstance(arguments, tuple):
            self.action_requested.emit(action, arguments)

    def _fault_dialog_closed(self, result: int) -> None:
        del result
        if self._fault_dialog is not None:
            self._fault_dialog.deleteLater()
            self._fault_dialog = None

    def open_notifications_dialog(self) -> None:
        """Open the shared factory notifications window."""

        if self._notifications_dialog is None:
            self._notifications_dialog = NotificationsDialog(self)
            self._notifications_dialog.acknowledge_all_requested.connect(
                lambda: self._dispatch("acknowledge_notifications")
            )
            self._notifications_dialog.finished.connect(self._notifications_dialog_closed)
        if self._last_snapshot is not None:
            self._notifications_dialog.update_snapshot(self._last_snapshot)
        self._notifications_dialog.show()
        self._notifications_dialog.raise_()
        self._notifications_dialog.activateWindow()

    def _notifications_dialog_closed(self, result: int) -> None:
        del result
        if self._notifications_dialog is not None:
            self._notifications_dialog.deleteLater()
            self._notifications_dialog = None

    @Slot()
    def shutdown(self) -> None:
        """Request safe worker shutdown without blocking the GUI thread."""

        if self._shutdown_requested:
            return
        status = (
            "STOPPED"
            if self._last_snapshot is None
            else str(self._last_snapshot.get("engine_status", "Unknown"))
        )
        if status == "STOPPED":
            self._begin_worker_shutdown()

    def _begin_worker_shutdown(self) -> None:
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        if self.worker_thread.isRunning():
            self.shutdown_requested.emit()
        else:
            self._allow_close_after_shutdown = True
            self.close()

    @Slot()
    def _on_worker_thread_finished(self) -> None:
        self._allow_close_after_shutdown = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Gracefully stop active production before asynchronously closing services."""

        if self._allow_close_after_shutdown:
            event.accept()
            return
        if self._shutdown_requested or self._close_after_graceful_stop:
            event.ignore()
            return

        status = (
            "Unknown"
            if self._last_snapshot is None
            else str(self._last_snapshot.get("engine_status", "Unknown"))
        )
        if status in {"RUNNING", "STOPPING", "HELD"}:
            answer = QMessageBox.question(
                self,
                "Gracefully stop production?",
                "Production is "
                f"{status}. Stop after current operations finish before closing? "
                "Choose Cancel to keep the operator HMI open.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._close_after_graceful_stop = True
            self.action_requested.emit("stop", ())
            event.ignore()
            return

        self._begin_worker_shutdown()
        event.ignore()