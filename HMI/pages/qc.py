"""Quality-control page with explicit component inspection decisions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialogButtonBox,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from HMI.pages._base import DataPage
from lampline.production.quality import InspectionOutcome

_AUTOMATIC_OUTCOME_LABELS = {
    "PASS": "Automatic PASS",
    "REWORK_REQUIRED": "Automatic REWORK",
    "SCRAP_REQUIRED": "Automatic SCRAP",
}


class ComponentInspectionPanel(QWidget):
    """Display pending batches and emit only explicitly confirmed decisions."""

    decision_requested = Signal(str, str, str, str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 8)
        layout.setSpacing(12)
        self.title_label = QLabel("Pending Component Inspections")
        self.title_label.setObjectName("page_title")
        self.subtitle_label = QLabel(
            "Basic Lamp demonstration batches are automatically inspected, reworked, "
            "or scrapped. Operator decisions remain available for other production."
        )
        self.subtitle_label.setObjectName("page_subtitle")
        self.subtitle_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        layout.addWidget(self.subtitle_label)

        self.table = QTableWidget(0, 8, self)
        self.table.setObjectName("pending_component_inspections")
        self.table.setHorizontalHeaderLabels(
            (
                "Batch",
                "Component",
                "Machine",
                "Production Order",
                "Inspection Details",
                "Pass / Approve",
                "Send for Rework",
                "Scrap",
            )
        )
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        for column in range(5):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        for column in range(5, 8):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table, 1)

    def update_items(self, items: object) -> None:
        """Refresh the pending worklist with row-specific decision controls."""

        pending = items if isinstance(items, Sequence) else ()
        valid_items = [
            item for item in pending if isinstance(item, Mapping)
        ]
        self.table.clearContents()
        self.table.setRowCount(max(1, len(valid_items)))
        if not valid_items:
            empty = QTableWidgetItem("No component batches are awaiting inspection.")
            empty.setFlags(empty.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.table.setItem(0, 0, empty)
            self.table.setSpan(0, 0, 1, self.table.columnCount())
            return

        self.table.clearSpans()
        for row, item in enumerate(valid_items):
            batch_id = str(item.get("batch_id", ""))
            details = str(item.get("inspection_details", ""))
            values = (
                batch_id,
                item.get("component", ""),
                item.get("machine_id", ""),
                item.get("order_id", ""),
                details,
            )
            for column, value in enumerate(values):
                cell = QTableWidgetItem(str(value))
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, column, cell)
            for column, (label, outcome) in enumerate(
                (
                    ("Pass / Approve", InspectionOutcome.PASS),
                    ("Send for Rework", InspectionOutcome.REWORK_REQUIRED),
                    ("Scrap", InspectionOutcome.SCRAP_REQUIRED),
                ),
                start=5,
            ):
                button = QPushButton(label, self.table)
                if outcome is InspectionOutcome.SCRAP_REQUIRED:
                    button.setObjectName("danger")
                button.clicked.connect(
                    lambda checked=False, selected_batch=batch_id,
                    selected_outcome=outcome, selected_item=item:
                    self._confirm_decision(
                        selected_batch, selected_outcome, selected_item
                    )
                )
                self.table.setCellWidget(row, column, button)
        self.table.resizeRowsToContents()

    def _confirm_decision(
        self,
        batch_id: str,
        outcome: InspectionOutcome,
        item: Mapping[str, object],
    ) -> None:
        component = str(item.get("component", "component"))
        machine = str(item.get("machine_id", "machine"))
        order_id = str(item.get("order_id", "order"))
        subject = (
            f"Batch: {batch_id}\nComponent: {component}\n"
            f"Machine: {machine}\nProduction order: {order_id}"
        )
        if outcome is InspectionOutcome.PASS:
            answer = QMessageBox.question(
                self,
                "Confirm Quality Approval",
                f"Approve this component batch?\n\n{subject}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            notes = ""
        else:
            title = (
                "Confirm Component Rework"
                if outcome is InspectionOutcome.REWORK_REQUIRED
                else "Confirm Component Scrap"
            )
            notes, accepted = QInputDialog.getMultiLineText(
                self,
                title,
                f"{subject}\n\nEnter the defect description and operator notes:",
            )
            if not accepted:
                return
            notes = notes.strip()
            if not notes:
                QMessageBox.warning(
                    self,
                    "Quality Notes Required",
                    "Enter explanatory notes before recording rework or scrap.",
                )
                return
            answer = QMessageBox.question(
                self,
                title,
                f"Record {outcome.value.replace('_', ' ').lower()}?\n\n"
                f"{subject}\n\nNotes: {notes}",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        repairable = (
            True
            if outcome is InspectionOutcome.REWORK_REQUIRED
            else False
            if outcome is InspectionOutcome.SCRAP_REQUIRED
            else None
        )
        self.decision_requested.emit(
            batch_id,
            outcome.value,
            notes,
            notes,
            repairable,
        )


class QualityControlPage(QWidget):
    """Show pending engine QC handoffs and recorded inspection facts."""

    decision_requested = Signal(str, str, str, str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_quality_control")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.components_page = ComponentInspectionPanel(self)
        self.components_page.decision_requested.connect(self.decision_requested)
        self.final_page = DataPage(
            "Pending Final Tests",
            "The Basic Lamp demonstration evaluates simulated M06 measurements "
            "against configured criteria automatically; other orders remain pending "
            "for an explicit test decision.",
            self,
        )
        self.history_page = DataPage(
            "Recorded Quality History",
            "Persisted component inspections and explicit final-test outcomes.",
            self,
        )
        layout.addWidget(self.components_page, 1)
        layout.addWidget(self.final_page, 1)
        layout.addWidget(self.history_page, 1)

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Refresh pending inspection and final-test worklists."""

        self.components_page.update_items(
            snapshot.get("pending_component_inspections", [])
        )
        final_rows = [
            (item.get("lamp_id"), item.get("variant"), item.get("order_id"))
            for item in snapshot.get("pending_final_tests", [])
        ]
        self.final_page.set_table(
            ("Lamp", "Variant", "Order"),
            final_rows,
            empty_text="No lamps are awaiting final test results.",
        )
        history_rows = [
            (
                "Component",
                item.get("batch_id"),
                item.get("result"),
                item.get("inspected_at"),
                "; ".join(
                    value
                    for value in (
                        item.get("defect_description"),
                        item.get("defect_reason"),
                    )
                    if value
                ),
            )
            for item in snapshot.get("component_inspections", [])
        ] + [
            (
                "Final test",
                item.get("lamp_id"),
                item.get("outcome"),
                item.get("tested_at"),
                item.get("defect_reason"),
            )
            for item in snapshot.get("final_test_records", [])
        ] + [
            (
                "Rework",
                item.get("component_batch_id"),
                item.get("status"),
                item.get("completed_at") or item.get("created_at"),
                f"{item.get('defect_reason', '')}; {item.get('repair_actions', '')}".strip("; "),
            )
            for item in snapshot.get("rework_records", [])
        ] + [
            (
                "Scrap",
                item.get("component_batch_id"),
                item.get("source"),
                item.get("scrapped_at"),
                item.get("reason"),
            )
            for item in snapshot.get("scrap_records", [])
        ] + [
            (
                "Automatic decision",
                item.get("details", {}).get("batch_id")
                or item.get("details", {}).get("lamp_id")
                or item.get("details", {}).get("order_id"),
                (
                    _AUTOMATIC_OUTCOME_LABELS.get(
                        str(item.get("details", {}).get("outcome")),
                        "Automatic " + str(item.get("details", {}).get("outcome")),
                    )
                    if item.get("details", {}).get("outcome")
                    else item.get("event_type", "").replace(".", " ")
                ),
                item.get("timestamp"),
                item.get("details", {}).get("decision_reason")
                or item.get("details", {}).get("repair_actions")
                or item.get("details", {}).get("decision_reason", ""),
            )
            for item in snapshot.get("automatic_demo", {}).get(
                "automatic_quality_decisions", []
            )
        ]
        self.history_page.set_table(
            ("Record", "Subject", "Result", "Timestamp", "Notes"),
            history_rows,
            empty_text="No quality records have been persisted.",
        )
