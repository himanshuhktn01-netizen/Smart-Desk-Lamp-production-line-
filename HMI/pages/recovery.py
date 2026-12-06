"""Operator inspection and approval for interrupted production jobs."""

from __future__ import annotations

from typing import Mapping

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class ProductionRecoveryPage(QWidget):
    """List unresolved process interruptions and require explicit resume approval."""

    recovery_requested = Signal(str, str, str)

    def __init__(
        self, *, actor_id: str = "operator", parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setObjectName("page_production_recovery")
        self._actor_id = actor_id
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 20)
        layout.setSpacing(12)
        title = QLabel("Production Recovery", self)
        title.setObjectName("page_title")
        self.status_label = QLabel("No unresolved interrupted work.", self)
        self.status_label.setObjectName("page_subtitle")
        self.status_label.setWordWrap(True)
        self.scrap_note = QLabel(
            "Scrap is unavailable for interrupted machine work. The existing scrap "
            "workflow applies only to quality-dispositioned component batches.",
            self,
        )
        self.scrap_note.setObjectName("page_subtitle")
        self.scrap_note.setWordWrap(True)
        self.table = QTableWidget(0, 9, self)
        self.table.setHorizontalHeaderLabels(
            (
                "Machine",
                "Job ID",
                "Product / Order",
                "Job Type",
                "Progress",
                "Completed Operations",
                "Material Consumption",
                "Interrupted",
                "Decision",
            )
        )
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(title)
        layout.addWidget(self.status_label)
        layout.addWidget(self.scrap_note)
        layout.addWidget(self.table, 1)

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Refresh recovery rows without exposing worker-owned services to the UI."""

        raw_items = snapshot.get("recovery_items", ())
        items = (
            [item for item in raw_items if isinstance(item, dict)]
            if isinstance(raw_items, (list, tuple))
            else []
        )
        recovery_required = bool(snapshot.get("recovery_required", False))
        if recovery_required:
            self.status_label.setText(
                f"RECOVERY REQUIRED — {len(items)} interrupted job(s) could not be "
                "recovered automatically. Production remains paused until the blocked "
                "work is reviewed and resolved."
            )
        else:
            self.status_label.setText("No unresolved interrupted work.")
        self.table.setRowCount(len(items))
        for row, item in enumerate(items):
            operation_index = int(item.get("operation_index", 0))
            operation_count = int(item.get("total_operations", 0))
            progress = float(item.get("progress_percent", 0.0))
            completed = item.get("completed_operations", ())
            materials = item.get("material_consumption", ())
            completed_text = ", ".join(str(operation) for operation in completed)
            if not completed_text:
                completed_text = "None"
            material_text = "; ".join(
                f"{material.get('material_name')}: {material.get('quantity')}"
                for material in materials
                if isinstance(material, Mapping)
            )
            if not material_text:
                material_text = "None recorded"
            values = (
                f"{item.get('machine_id')} — {item.get('machine_name')}",
                str(item.get("job_id", "")),
                f"{item.get('subject_id') or '—'} / {item.get('order_id')}",
                str(item.get("job_type", "")),
                f"{progress:.1f}% (operation {operation_index + 1}/{operation_count})",
                completed_text,
                material_text,
                str(item.get("interrupted_at", "")),
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                if column in (1, 2, 5, 6, 7):
                    cell.setToolTip(value)
                self.table.setItem(row, column, cell)
            button = QPushButton("Inspect & Resume", self.table)
            button.clicked.connect(
                lambda checked=False, recovery_item=item: (
                    checked or self._inspect_and_resume(recovery_item)
                )
            )
            self.table.setCellWidget(row, 8, button)
        self.table.resizeRowsToContents()

    def _inspect_and_resume(self, item: dict[str, object]) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle("Inspect Interrupted Job")
        dialog_layout = QVBoxLayout(dialog)
        details = QLabel(self._inspection_summary(item), dialog)
        details.setWordWrap(True)
        dialog_layout.addWidget(details)

        form = QFormLayout()
        operator_id = QLineEdit(self._actor_id, dialog)
        notes = QPlainTextEdit(dialog)
        notes.setPlaceholderText("Record inspection findings before resuming.")
        form.addRow("Operator ID", operator_id)
        form.addRow("Inspection notes", notes)
        dialog_layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel,
            parent=dialog,
        )
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Review Decision")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        dialog_layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        actor = operator_id.text().strip()
        inspection_notes = notes.toPlainText().strip()
        if not actor or not inspection_notes:
            QMessageBox.warning(
                self,
                "Inspection Required",
                "Enter an operator ID and inspection notes before resuming.",
            )
            return
        answer = QMessageBox.question(
            self,
            "Confirm Resume",
            f"Approve resuming existing job {item.get('job_id')} at its recorded "
            "progress? This decision and inspection notes will be recorded.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.recovery_requested.emit(
                str(item.get("interruption_id", "")),
                actor,
                inspection_notes,
            )

    @staticmethod
    def _inspection_summary(item: Mapping[str, object]) -> str:
        operations = item.get("completed_operations", ())
        materials = item.get("material_consumption", ())
        genealogy = item.get("component_genealogy", ())
        operation_text = ", ".join(str(operation) for operation in operations) or "None"
        material_text = "; ".join(
            f"{entry.get('material_name')}: {entry.get('quantity')}"
            for entry in materials
            if isinstance(entry, Mapping)
        ) or "None recorded"
        genealogy_text = "; ".join(
            f"{entry.get('component_type')}: {entry.get('batch_id')}"
            for entry in genealogy
            if isinstance(entry, Mapping)
        ) or "None recorded"
        return "\n".join(
            (
                f"Machine: {item.get('machine_id')} — {item.get('machine_name')}",
                f"Job: {item.get('job_id')} ({item.get('job_type')})",
                f"Product/order: {item.get('subject_id') or '—'} / {item.get('order_id')}",
                f"Progress: {item.get('progress_percent')}%; "
                f"operation {int(item.get('operation_index', 0)) + 1}/"
                f"{item.get('total_operations')} — {item.get('operation_name')}",
                f"Completed operations: {operation_text}",
                f"Material consumption: {material_text}",
                f"Component genealogy: {genealogy_text}",
                f"Original interruption: {item.get('reason')}",
                f"Interrupted at: {item.get('interrupted_at')}",
            )
        )
