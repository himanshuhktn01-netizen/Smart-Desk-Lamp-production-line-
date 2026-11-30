"""Separate fault dashboard for viewing and administering fault records."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)


class FaultDashboardDialog(QDialog):
    """Present fault history without displacing the six primary HMI pages."""

    action_requested = Signal(str, object)

    def __init__(
        self,
        admin_authorized: Callable[[], bool] | None = None,
        *,
        actor_id: str = "operator",
        parent: object = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Fault Dashboard")
        self.resize(900, 600)
        self._admin_authorized = admin_authorized
        self._actor_id = actor_id
        self._faults: list[Any] = []
        self._history: dict[str, list[dict[str, object]]] = {}
        layout = QVBoxLayout(self)
        self.authorization_notice = QLabel()
        self.authorization_notice.setObjectName("notice")
        self.authorization_notice.setWordWrap(True)
        layout.addWidget(self.authorization_notice)
        self.table = QTableWidget(0, 7, self)
        self.table.setObjectName("fault_table")
        self.table.setHorizontalHeaderLabels(
            ("Time", "Severity", "Code", "Machine", "Description", "Status", "Fault ID")
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        self.detail = QTextEdit(self)
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(100)
        layout.addWidget(self.detail)
        buttons = QHBoxLayout()
        self.acknowledge_button = QPushButton("Acknowledge")
        self.resolve_button = QPushButton("Resolve...")
        self.close_notification_button = QPushButton("Close Notification")
        self.resume_button = QPushButton("Resume After Resolution")
        self.close_button = QPushButton("Close")
        self.resolve_button.setObjectName("primary")
        buttons.addWidget(self.acknowledge_button)
        buttons.addWidget(self.resolve_button)
        buttons.addWidget(self.close_notification_button)
        buttons.addWidget(self.resume_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)
        self.acknowledge_button.clicked.connect(self._acknowledge)
        self.resolve_button.clicked.connect(self._resolve)
        self.close_notification_button.clicked.connect(self._close_notification)
        self.resume_button.clicked.connect(self._resume)
        self.close_button.clicked.connect(self.accept)
        self.table.itemSelectionChanged.connect(self._show_selected_details)
        self._refresh_authorization()
        self.update_faults(())

    def update_faults(self, faults: object, history: object = ()) -> None:
        """Refresh fault rows from FaultManager records supplied by the worker."""

        self._faults = list(faults) if faults is not None else []
        self._history = {}
        for entry in history or ():
            if not isinstance(entry, dict):
                continue
            fault_id = str(entry.get("fault_id", ""))
            self._history.setdefault(fault_id, []).append(entry)
        self.table.setRowCount(len(self._faults))
        for row, fault in enumerate(self._faults):
            values = (
                self._value(fault, "timestamp"),
                self._value(fault, "severity"),
                self._value(fault, "code"),
                self._value(fault, "machine_id") or "—",
                self._value(fault, "description"),
                "Active" if bool(getattr(fault, "active", False)) else "Closed / resolved",
                self._value(fault, "fault_id"),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, column, item)
        self.table.resizeRowsToContents()
        self._show_selected_details()

    def _value(self, fault: Any, name: str) -> str:
        value = getattr(fault, name, "")
        return str(getattr(value, "value", value))

    def _selected_fault(self) -> Any | None:
        row = self.table.currentRow()
        return self._faults[row] if 0 <= row < len(self._faults) else None

    def _show_selected_details(self) -> None:
        fault = self._selected_fault()
        if fault is None:
            self.detail.clear()
            self.acknowledge_button.setEnabled(False)
            self.resolve_button.setEnabled(False)
            self.close_notification_button.setEnabled(False)
            self.resume_button.setEnabled(False)
            return
        affected = getattr(fault, "affected_work", ())
        fault_id = self._value(fault, "fault_id")
        history_lines = [
            f"{entry.get('occurred_at', '')} · {entry.get('action', '')} · "
            f"{entry.get('actor_id', '')} · {entry.get('details', {})}"
            for entry in self._history.get(fault_id, [])
        ]
        self.detail.setPlainText(
            f"Condition: {getattr(fault, 'condition_key', '') or '—'}\n"
            f"Acknowledged by: {getattr(fault, 'acknowledged_by', None) or '—'}  "
            f"at {getattr(fault, 'acknowledged_at', None) or '—'}\n"
            f"Resolved by: {getattr(fault, 'resolved_by', None) or '—'}  "
            f"at {getattr(fault, 'resolved_at', None) or '—'}\n"
            f"Resolution: {getattr(fault, 'resolution_notes', '') or '—'}\n"
            f"Disposition: {getattr(fault, 'resolution_disposition', '') or '—'}\n"
            f"Notification closed: {getattr(fault, 'notification_closed_at', None) or '—'}\n"
            f"Affected work: {affected}\n"
            f"Action history:\n" + ("\n".join(history_lines) or "No additional actions.")
        )
        self.acknowledge_button.setEnabled(
            bool(getattr(fault, "active", False))
            and not bool(getattr(fault, "acknowledged_at", None))
            and not bool(getattr(fault, "resolved_at", None))
        )
        authorized = self._authorized()
        active = bool(getattr(fault, "active", False))
        self.resolve_button.setEnabled(
            authorized and active and not bool(getattr(fault, "resolved_at", None))
        )
        self.close_notification_button.setEnabled(
            authorized and self._notification_can_close(fault)
        )
        self.resume_button.setEnabled(
            bool(getattr(fault, "requires_operator_recovery", False))
        )

    @staticmethod
    def _notification_can_close(fault: Any) -> bool:
        if getattr(fault, "notification_closed_at", None) is not None:
            return False
        severity_value = getattr(fault, "severity", "")
        severity = str(getattr(severity_value, "value", severity_value))
        if severity == "INFORMATION":
            return True
        if getattr(fault, "resolved_at", None) is None:
            return False
        if severity in {"CRITICAL", "EMERGENCY"}:
            return getattr(fault, "recovery_completed_at", None) is not None
        return severity == "WARNING"

    def _authorized(self) -> bool:
        return self._admin_authorized is not None and self._authorization_value()

    def _authorization_value(self) -> bool:
        try:
            return bool(self._admin_authorized and self._admin_authorized())
        except Exception:
            return False

    def _refresh_authorization(self) -> None:
        if self._admin_authorized is None:
            self.authorization_notice.setText(
                "Administrator access is not authenticated or configured. "
                "Administrator-only fault actions are disabled. Eligible operator recovery "
                "remains available."
            )
        elif not self._authorization_value():
            self.authorization_notice.setText(
                "Administrator access is not authorized for this session. "
                "Administrator-only fault actions are disabled. Eligible operator recovery "
                "remains available."
            )
        else:
            self.authorization_notice.setText(
                "Administrator authorization is supplied by the configured provider."
            )
        self._show_selected_details()

    def _acknowledge(self) -> None:
        fault = self._selected_fault()
        if fault is not None:
            self.action_requested.emit(
                "acknowledge_fault",
                (self._value(fault, "fault_id"), self._actor_id),
            )

    def _resolve(self) -> None:
        fault = self._selected_fault()
        if fault is None or not self._authorized():
            return
        from PySide6.QtWidgets import QInputDialog

        notes, accepted = QInputDialog.getMultiLineText(
            self, "Resolve Fault", "Inspection notes:"
        )
        if not accepted:
            return
        if (
            self._value(fault, "severity") in {"CRITICAL", "EMERGENCY"}
            and not notes.strip()
        ):
            QMessageBox.warning(
                self,
                "Inspection Notes Required",
                "Administrator resolution of critical or emergency faults "
                "requires inspection notes.",
            )
            return
        disposition = ""
        if self._value(fault, "severity") == "EMERGENCY":
            disposition, accepted = QInputDialog.getItem(
                self,
                "Resolve Emergency Fault",
                "Inspected work disposition:",
                ("resume", "quarantine"),
                0,
                False,
            )
            if not accepted:
                return
        self.action_requested.emit(
            "resolve_fault",
            (
                self._value(fault, "fault_id"),
                self._actor_id,
                notes,
                disposition,
            ),
        )

    def _close_notification(self) -> None:
        fault = self._selected_fault()
        if fault is not None and self._authorized():
            self.action_requested.emit(
                "close_notification",
                (self._value(fault, "fault_id"), self._actor_id),
            )

    def _resume(self) -> None:
        fault = self._selected_fault()
        if fault is not None and bool(getattr(fault, "requires_operator_recovery", False)):
            self.action_requested.emit(
                "resume_after_resolution",
                (self._value(fault, "fault_id"), self._actor_id),
            )
