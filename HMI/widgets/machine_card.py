"""Machine summary card used by the monitoring view."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from HMI.widgets.status_badge import StatusBadge


class MachineCard(QFrame):
    """Show one machine's live state and active operation."""

    pause_requested = Signal(str)
    resume_requested = Signal(str)

    def __init__(
        self,
        machine: dict[str, object],
        parent: QWidget | None = None,
        *,
        show_controls: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("machine_card")
        self.setStyleSheet(
            "QFrame#machine_card { background: #17212b; border: 1px solid #2d3b47; "
            "border-radius: 6px; }"
        )
        layout = QVBoxLayout(self)
        heading = QHBoxLayout()
        self.name_label = QLabel()
        self.name_label.setStyleSheet("font-weight: 700; font-size: 15px;")
        self.name_label.setWordWrap(True)
        self.name_label.setMinimumWidth(0)
        self.name_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.badge = StatusBadge(str(machine.get("state", "Unknown")))
        heading.addWidget(self.name_label)
        heading.addStretch(1)
        heading.addWidget(self.badge)
        layout.addLayout(heading)
        self.operation = QLabel()
        self.operation.setStyleSheet("color: #9eacb9;")
        self.operation.setWordWrap(True)
        self.operation.setMinimumWidth(0)
        self.operation.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.operation)
        self.progress_label = QLabel()
        self.progress_label.setWordWrap(True)
        self.progress_label.setMinimumWidth(0)
        self.progress_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.progress_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setMaximumHeight(7)
        layout.addWidget(self.progress_bar)
        self.capacity_label = QLabel()
        self.capacity_label.setStyleSheet("color: #9eacb9;")
        self.capacity_label.setWordWrap(True)
        self.capacity_label.setMinimumWidth(0)
        self.capacity_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.capacity_label)
        self.pause_button: QPushButton | None = None
        self.resume_button: QPushButton | None = None
        if show_controls:
            controls = QHBoxLayout()
            self.pause_button = QPushButton("Pause after operation")
            self.resume_button = QPushButton("Resume machine")
            controls.addWidget(self.pause_button)
            controls.addWidget(self.resume_button)
            layout.addLayout(controls)
            self.pause_button.clicked.connect(
                lambda: self.pause_requested.emit(str(machine.get("machine_id", "")))
            )
            self.resume_button.clicked.connect(
                lambda: self.resume_requested.emit(str(machine.get("machine_id", "")))
            )
        self.update_machine(machine)

    def update_machine(self, machine: dict[str, object]) -> None:
        """Refresh this card using the latest engine snapshot."""

        self.name_label.setText(
            f"{machine.get('machine_id', '')}  {machine.get('name', '')}"
        )
        self.name_label.setToolTip(self.name_label.text())
        self.badge.set_status(str(machine.get("state", "Unknown")))
        self.operation.setText(
            str(machine.get("operation") or "No active operation")
        )
        job = machine.get("job")
        elapsed = machine.get("operation_elapsed_seconds")
        duration = machine.get("operation_duration_seconds")
        if isinstance(job, dict):
            operation_text = (
                "Operation progress unavailable"
                if not isinstance(elapsed, (int, float))
                or not isinstance(duration, (int, float))
                or duration <= 0
                else f"Operation {elapsed:.1f} / {duration:.1f}s"
            )
            self.progress_label.setText(
                f"Order {job.get('order_id', '—')} · {job.get('status', '—')} · "
                f"{job.get('elapsed_seconds', 0):.1f}s total · {operation_text}"
            )
            progress = (
                0
                if not isinstance(elapsed, (int, float))
                or not isinstance(duration, (int, float))
                or duration <= 0
                else min(100, max(0, round(elapsed / duration * 100)))
            )
            self.progress_bar.setValue(progress)
            self.progress_bar.setVisible(isinstance(duration, (int, float)) and duration > 0)
        else:
            self.progress_label.setText("No active job")
            self.progress_bar.setValue(0)
            self.progress_bar.hide()
        self.capacity_label.setText(
            f"Cycle {machine.get('cycle_time_seconds', '—')}s · "
            f"Capacity {machine.get('capacity', '—')} · "
            f"Available {machine.get('available_capacity', '—')}"
        )
        state = str(machine.get("state", "")).upper()
        engine_status = str(machine.get("engine_status", "")).upper()
        fault_hold = bool(machine.get("fault_recovery_required", False))
        if self.pause_button is not None:
            self.pause_button.setEnabled(
                state == "RUNNING" and engine_status == "RUNNING"
            )
        if self.resume_button is not None:
            self.resume_button.setEnabled(
                state == "PAUSED"
                and engine_status == "RUNNING"
                and not fault_hold
            )