"""Primary operator window and thread-safe production controls."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (  
    QDialog,
    QDialogButtonBox,
    QFrame,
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
from HMI.pages.overview import OverviewPage
from HMI.pages.production_history import ProductionHistoryPage
from HMI.pages.production_line import ProductionLinePage
from HMI.pages.qc import QualityControlPage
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
        self._last_snapshot: dict[str, object] | None = None
        self._fault_dialog: FaultDashboardDialog | None = None
        self._clear_orders_dialog: QDialog | None = None
        self._clear_preflight_pending = False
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
            elif isinstance(page, QualityControlPage):
                page.decision_requested.connect(self._quality_decision)
        side_layout.addStretch(1)
        self.fault_button = QPushButton("Fault Dashboard", sidebar)
        self.fault_button.setObjectName("fault_dashboard_button")
        self.fault_button.clicked.connect(self.open_fault_dashboard)
        side_layout.addWidget(self.fault_button)

        content = QWidget(central)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        toolbar = QWidget(content)
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(18, 14, 18, 14)
        toolbar_layout.setSpacing(8)
        toolbar_layout.addWidget(QLabel("LINE"))
        self.engine_status_label = QLabel("Connecting…")
        self.engine_status_label.setObjectName("status_value")
        toolbar_layout.addWidget(self.engine_status_label)
        toolbar_layout.addStretch(1)
        toolbar_layout.addWidget(QLabel("Speed"))
        self.speed_spin = QSpinBox(toolbar)
        self.speed_spin.setRange(1, 20)
        self.speed_spin.setValue(12)
        self.speed_spin.setSuffix("x")
        self.speed_spin.valueChanged.connect(
            lambda value: self._dispatch("set_simulation_speed", value)
        )
        toolbar_layout.addWidget(self.speed_spin)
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
            self.clear_previous_orders_button,
            self.force_stop_button,
            self.reset_button,
            self.pause_button,
            self.resume_button,
        ):
            toolbar_layout.addWidget(button)
        self.start_button.clicked.connect(lambda: self._dispatch("start"))
        self.stop_button.clicked.connect(lambda: self._dispatch("stop"))
        self.clear_previous_orders_button.clicked.connect(self._request_order_clear_preflight)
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
        self.worker.order_clear_preflight_ready.connect(
            self._on_order_clear_preflight
        )
        self.worker.orders_cleared.connect(self._on_orders_cleared)
        self.worker.error_occurred.connect(self._show_error)
        self.worker.operation_completed.connect(self._on_operation_completed)
        self.worker_thread.finished.connect(self.worker.deleteLater)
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

    def _quality_decision(
        self,
        batch_id: str,
        outcome: str,
        defect_description: str,
        defect_reason: str,
        repairable: object,
    ) -> None:
        """Route an explicitly confirmed QC decision to the worker-owned engine."""

        self._dispatch(
            "quality_decision",
            batch_id,
            outcome,
            defect_description,
            defect_reason,
            repairable,
        )

    def _request_order_clear_preflight(self) -> None:
        """Request a worker-thread safety check before showing the typed dialog."""

        if self._clear_preflight_pending:
            return
        self._clear_preflight_pending = True
        self._dispatch("inspect_order_clear")

    def _on_order_clear_preflight(self, result: object) -> None:
        self._clear_preflight_pending = False
        if not isinstance(result, dict):
            self._show_error("Unable to verify whether production orders can be cleared.")
            return
        order_count = int(result.get("order_count", 0))
        blockers = result.get("blockers", ())
        if not isinstance(blockers, (tuple, list)):
            self._show_error("The order-clear safety check returned invalid data.")
            return
        if blockers:
            message = QMessageBox(self)
            message.setIcon(QMessageBox.Icon.Warning)
            message.setWindowTitle("Cannot Clear Previous Orders")
            message.setText(
                f"Orders currently recorded: {order_count}.\n\n"
                "Resolve these conditions first:\n• "
                + "\n• ".join(str(blocker) for blocker in blockers)
            )
            message.setStandardButtons(QMessageBox.StandardButton.Ok)
            message.open()
            return
        self._open_order_clear_confirmation(order_count)

    def _open_order_clear_confirmation(self, order_count: int) -> None:
        """Open a non-blocking typed confirmation dialog for the destructive action."""

        dialog = QDialog(self)
        dialog.setWindowTitle("Clear Previous Orders")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        layout = QVBoxLayout(dialog)
        count_label = QLabel(
            f"Production orders that will be cleared: {order_count}",
            dialog,
        )
        count_label.setObjectName("clear_order_count")
        count_label.setWordWrap(True)
        layout.addWidget(count_label)
        explanation = QLabel(
            "This removes the production orders and their direct job/interruption "
            "records. Quality, inventory, finished-product, machine, and factory "
            "audit history is retained.",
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
            f"Cleared {order_count} production order(s); production history and configuration retained.",
            8000,
        )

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

    def _on_snapshot(self, snapshot: object) -> None:
        if not isinstance(snapshot, dict):
            return
        self._last_snapshot = snapshot
        self.engine_status_label.setText(str(snapshot.get("engine_status", "Unknown")))
        for page in self._pages:
            updater = getattr(page, "update_snapshot", None)
            if callable(updater):
                updater(snapshot)
        self._update_control_availability(str(snapshot.get("engine_status", "")))
        if self._fault_dialog is not None:
            self._fault_dialog.update_faults(
                snapshot.get("faults", ()),
                snapshot.get("fault_history", ()),
            )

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
        self.force_stop_button.setEnabled(status in {"RUNNING", "STOPPING", "HELD"})
        self.reset_button.setEnabled(status == "STOPPED")
        self.pause_button.setEnabled(status == "RUNNING")
        self.resume_button.setEnabled(status == "HELD")

    def _show_error(self, message: str) -> None:
        self._clear_preflight_pending = False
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

    def shutdown(self) -> None:
        """Close the worker-owned database without issuing a production stop."""

        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        if self.worker_thread.isRunning():
            self.shutdown_requested.emit()
            self.worker_thread.wait()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Wait for the worker to close its database before the window exits."""

        self.shutdown()
        event.accept()