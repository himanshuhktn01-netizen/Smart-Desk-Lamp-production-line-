"""Primary operator window and thread-safe production controls."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (  
    QFrame,
    QHBoxLayout,
    QLabel,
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
        self._close_after_graceful_stop = False
        self._allow_close_after_shutdown = False
        self._last_snapshot: dict[str, object] | None = None
        self._fault_dialog: FaultDashboardDialog | None = None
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
            toolbar_layout.addWidget(button)
        self.start_button.clicked.connect(lambda: self._dispatch("start"))
        self.stop_button.clicked.connect(lambda: self._dispatch("stop"))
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

    def _on_snapshot(self, snapshot: object) -> None:
        if not isinstance(snapshot, dict):
            return
        self._last_snapshot = snapshot
        engine_status = str(snapshot.get("engine_status", "Unknown"))
        self.engine_status_label.setText(engine_status)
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
        self.force_stop_button.setEnabled(status in {"RUNNING", "STOPPING", "HELD"})
        self.reset_button.setEnabled(status == "STOPPED")
        self.pause_button.setEnabled(status == "RUNNING")
        self.resume_button.setEnabled(status == "HELD")

    def _show_error(self, message: str) -> None:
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