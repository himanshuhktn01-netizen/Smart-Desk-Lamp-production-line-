"""MES dashboard, order, queue, tracking, genealogy, and reporting pages."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any

from PySide6.QtCore import QDateTime, QTimeZone, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from HMI.pages._base import DataPage
from HMI.widgets.status_badge import StatusBadge
from lampline.core.models import LampVariant
from lampline.mes import CustomerOrder, CustomerPriority
from lampline.reporting import ReportFormat, ReportType


def _when(value: object) -> str:
    return "" if value is None else str(value)


def _table_row_id(table: QTableWidget | None) -> str | None:
    if table is None or table.currentRow() < 0:
        return None
    item = table.item(table.currentRow(), 0)
    if item is None:
        return None
    value = item.data(Qt.ItemDataRole.UserRole)
    return None if value is None else str(value)


def _restore_row(table: QTableWidget, identifier: str | None) -> None:
    if identifier is None:
        return
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == identifier:
            table.selectRow(row)
            return


def _action_button(text: str, action: str, parent: QWidget) -> QPushButton:
    button = QPushButton(text, parent)
    button.setProperty("mes_action", action)
    return button


class DashboardPage(DataPage):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "MES Dashboard",
            "Active demand excludes cancelled or aborted work; packaged and quality figures use persisted history.",
            parent,
        )
        self.metric_labels: dict[str, QLabel] = {}
        self.status_badge = StatusBadge("Connecting")
        self.content_layout.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignLeft)
        cards = QHBoxLayout()
        for key, title in (
            ("customer_orders", "Customer orders"),
            ("active_work_orders", "Active work orders"),
            ("completed_work_orders", "Completed work orders"),
            ("pending_work_orders", "Pending work orders"),
            ("completed", "Packaged lamps"),
        ):
            frame = QFrame(self)
            frame.setObjectName("bin_node")
            box = QVBoxLayout(frame)
            heading = QLabel(title, frame)
            heading.setObjectName("node_detail")
            value = QLabel("0", frame)
            value.setObjectName("node_heading")
            value.setStyleSheet("font-size: 22px; font-weight: 700;")
            box.addWidget(heading)
            box.addWidget(value)
            cards.addWidget(frame, 1)
            self.metric_labels[key] = value
        self.content_layout.addLayout(cards)
        self.quality_label = QLabel("Rejected: 0 · Reworked: 0 · Scrapped: 0", self)
        self.quality_label.setObjectName("section_heading")
        self.content_layout.addWidget(self.quality_label)
        self.content_layout.addWidget(QLabel("Variant production totals", self))
        self.variant_table = self.set_table(
            ("Variant", "Ordered", "Planned", "Packaged", "Rejected", "Reworked", "Scrapped"),
            (),
        )
        self.content_layout.addWidget(QLabel("Production queue", self))
        self.queue_table = QTableWidget(0, 6, self)
        self.queue_table.setHorizontalHeaderLabels(
            ("Position", "Work order", "Variant", "Quantity", "Priority", "Planned start")
        )
        self.queue_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.queue_table.setAlternatingRowColors(True)
        self.queue_table.horizontalHeader().setStretchLastSection(True)
        self.content_layout.addWidget(self.queue_table, 1)

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        totals = snapshot.get("totals", {})
        for key, label in self.metric_labels.items():
            label.setText(str(totals.get(key, 0)))
        self.status_badge.set_status(str(snapshot.get("engine_status", "Unknown")))
        self.quality_label.setText(
            "Rejected: {rejected} · Reworked: {reworked} · Scrapped: {scrapped}".format(
                **{name: totals.get(name, 0) for name in ("rejected", "reworked", "scrapped")}
            )
        )
        summary = snapshot.get("variant_summary", {})
        self.set_table(
            ("Variant", "Ordered", "Planned", "Packaged", "Rejected", "Reworked", "Scrapped"),
            (
                (
                    name,
                    values["ordered"],
                    values["planned"],
                    values["completed"],
                    values["rejected"],
                    values["reworked"],
                    values["scrapped"],
                )
                for name, values in summary.items()
            ),
        )
        queue = snapshot.get("queue", ())
        work_orders = {
            order.work_order_id: order for order in snapshot.get("work_orders", ())
        }
        self.queue_table.setRowCount(len(queue))
        for row, entry in enumerate(queue):
            work_order = work_orders.get(entry.work_order_id)
            values = (
                entry.queue_position,
                entry.work_order_id,
                "—" if work_order is None else work_order.variant.value,
                0 if work_order is None else work_order.planned_quantity,
                entry.priority.value,
                _when(entry.planned_start_at),
            )
            for column, value in enumerate(values):
                self.queue_table.setItem(row, column, QTableWidgetItem(str(value)))
        last_update = snapshot.get("last_tracking_update")
        self.subtitle_label.setText(
            "Persisted MES summary · tracking updated "
            + ("not yet" if last_update is None else last_update.isoformat())
        )


class CustomerOrdersPage(DataPage):
    action_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Customer Orders",
            "Customer-requested quantities are retained as entered; only draft order details may be edited.",
            parent,
        )
        bar = QHBoxLayout()
        self.create_button = _action_button("New customer order", "open_order_form", self)
        self.details_button = _action_button("View details", "order_details", self)
        self.copy_id_button = QPushButton("Copy ID", self)
        self.copy_confirmation = QLabel("", self)
        self.copy_confirmation.setObjectName("node_detail")
        self.edit_button = _action_button("Edit draft details", "edit_order_form", self)
        self.confirm_button = _action_button("Confirm order", "confirm_customer_order", self)
        self.queue_button = _action_button("Generate work orders & queue", "queue_confirmed_order", self)
        self.cancel_button = _action_button("Cancel order", "cancel_customer_order", self)
        self.sample_button = _action_button("Generate demo orders", "create_sample_orders", self)
        self.delete_demo_button = _action_button(
            "Delete selected demo order", "delete_demo_order", self
        )
        self.clear_cancelled_demos_button = _action_button(
            "Clear cancelled demo orders", "clear_cancelled_demo_orders", self
        )
        for button in (
            self.create_button,
            self.details_button,
            self.copy_id_button,
            self.edit_button,
            self.confirm_button,
            self.queue_button,
            self.cancel_button,
            self.sample_button,
            self.delete_demo_button,
            self.clear_cancelled_demos_button,
        ):
            bar.addWidget(button)
        bar.addWidget(self.copy_confirmation)
        bar.addStretch(1)
        self.content_layout.addLayout(bar)
        self.table = self.set_table(
            (
                "Customer order",
                "Customer",
                "Variants / quantities",
                "Delivery",
                "Status",
                "Type",
            ),
            (),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self._selected = False
        for button in (
            self.create_button,
            self.details_button,
            self.edit_button,
            self.confirm_button,
            self.queue_button,
            self.cancel_button,
            self.sample_button,
            self.delete_demo_button,
            self.clear_cancelled_demos_button,
        ):
            button.clicked.connect(self._activate_from_sender)
        self.copy_id_button.clicked.connect(self._copy_selected_id)
        self._selection_changed()

    def _copy_selected_id(self) -> None:
        order_id = _table_row_id(self.table)
        if order_id is None:
            return
        QGuiApplication.clipboard().setText(order_id)
        self.copy_confirmation.setText("ID copied")
        QTimer.singleShot(1500, lambda: self.copy_confirmation.clear())

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        previous = _table_row_id(self.table)
        customers = snapshot.get("customer_by_id", {})
        orders = snapshot.get("customer_orders", ())
        self.set_table(
            ("Customer order", "Customer", "Variants / quantities", "Delivery", "Status", "Type"),
            (
                (
                    order.customer_order_id,
                    customers.get(order.customer_id, {}).get("name", order.customer_id),
                    ", ".join(
                        f"{line.variant.value}: {line.ordered_quantity}"
                        for line in order.lines
                    ),
                    order.requested_delivery_at.isoformat(),
                    order.status.value,
                    "Sample/demo" if order.is_sample else "Customer",
                )
                for order in orders
            ),
        )
        assert self.table is not None
        for row, order in enumerate(orders):
            self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, order.customer_order_id)
        _restore_row(self.table, previous)
        self._selection_changed()
        self.clear_cancelled_demos_button.setEnabled(
            any(order.is_sample and order.status.value == "Cancelled" for order in orders)
        )

    def _activate(self, button: QPushButton) -> None:
        order_id = _table_row_id(self.table)
        action = str(button.property("mes_action"))
        if action in {
            "open_order_form",
            "create_sample_orders",
            "clear_cancelled_demo_orders",
        }:
            self.action_requested.emit(action, {})
        elif order_id is not None:
            self.action_requested.emit(action, {"customer_order_id": order_id})

    @Slot(bool)
    def _activate_from_sender(self, checked: bool) -> None:
        del checked
        button = self.sender()
        if isinstance(button, QPushButton):
            self._activate(button)

    def _selection_changed(self) -> None:
        order_id = _table_row_id(self.table)
        self._selected = order_id is not None
        row_status = (
            ""
            if order_id is None or self.table is None
            else self.table.item(self.table.currentRow(), 4).text()
        )
        draft = row_status == "Draft"
        confirmed = row_status == "Confirmed"
        self.details_button.setEnabled(self._selected)
        self.copy_id_button.setEnabled(self._selected)
        self.edit_button.setEnabled(draft)
        self.confirm_button.setEnabled(draft)
        self.queue_button.setEnabled(confirmed)
        self.cancel_button.setEnabled(row_status in {"Draft", "Confirmed"})
        sample = (
            self.table.item(self.table.currentRow(), 5).text() == "Sample/demo"
            if order_id is not None and self.table is not None
            else False
        )
        self.delete_demo_button.setEnabled(sample and row_status in {"Draft", "Cancelled"})


class WorkOrdersPage(DataPage):
    action_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Work Orders",
            "Production plans may be adjusted within customer-ordered quantity; customer demand is not edited here.",
            parent,
        )
        controls = QHBoxLayout()
        self.plan_spin = QSpinBox(self)
        self.plan_spin.setRange(0, 1_000_000_000)
        self.plan_button = QPushButton("Set planned quantity", self)
        controls.addWidget(QLabel("New plan:", self))
        controls.addWidget(self.plan_spin)
        controls.addWidget(self.plan_button)
        controls.addStretch(1)
        self.content_layout.addLayout(controls)
        self.table = self.set_table(
            (
                "Work order",
                "Customer order",
                "Variant",
                "Ordered",
                "Planned",
                "Completed",
                "Remaining",
                "Status",
                "Created",
                "Planned start",
                "Completion",
            ),
            (),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.plan_button.clicked.connect(self._set_plan)

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        previous = _table_row_id(self.table)
        tracking = {
            item.work_order_id: item for item in snapshot.get("tracking", ())
        }
        queue = snapshot.get("queue_by_id", {})
        work_orders = snapshot.get("work_orders", ())
        self.set_table(
            (
                "Work order",
                "Customer order",
                "Variant",
                "Ordered",
                "Planned",
                "Completed",
                "Remaining",
                "Status",
                "Created",
                "Planned start",
                "Completion",
            ),
            (
                (
                    order.work_order_id,
                    order.customer_order_id,
                    order.variant.value,
                    order.ordered_quantity,
                    order.planned_quantity,
                    order.actual_completed_quantity,
                    tracking[order.work_order_id].remaining_quantity,
                    order.status.value,
                    order.created_at.isoformat(),
                    _when(getattr(queue.get(order.work_order_id), "planned_start_at", None)),
                    _when(order.completion_at),
                )
                for order in work_orders
            ),
        )
        assert self.table is not None
        for row, order in enumerate(work_orders):
            self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, order.work_order_id)
        _restore_row(self.table, previous)
        self._selection_changed()

    def _selection_changed(self) -> None:
        work_order_id = _table_row_id(self.table)
        enabled = work_order_id is not None
        self.plan_spin.setEnabled(enabled)
        self.plan_button.setEnabled(enabled)
        if enabled and self.table is not None:
            row = self.table.currentRow()
            self.plan_spin.setValue(int(self.table.item(row, 4).text()))
            self.plan_spin.setMaximum(int(self.table.item(row, 3).text()))

    def _set_plan(self) -> None:
        work_order_id = _table_row_id(self.table)
        if work_order_id is not None:
            self.action_requested.emit(
                "set_planned_quantity",
                {"work_order_id": work_order_id, "planned_quantity": self.plan_spin.value()},
            )


class ProductionQueuePage(DataPage):
    action_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Production Queue",
            "Scheduling, holds, and release are explicit operator actions. Queueing alone never starts production.",
            parent,
        )
        row = QHBoxLayout()
        self.planned_start = QDateTimeEdit(self)
        self.planned_start.setCalendarPopup(True)
        self.planned_start.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.planned_start.setTimeZone(QTimeZone.utc())
        self.planned_start.setDateTime(QDateTime.currentDateTimeUtc().addDays(1))
        self.schedule_button = QPushButton("Schedule selected", self)
        self.hold_button = QPushButton("Hold queued work", self)
        self.unhold_button = QPushButton("Release hold", self)
        self.release_button = QPushButton("Authorize production release", self)
        self.release_button.setObjectName("primary")
        for widget in (
            QLabel("Planned start (UTC):", self),
            self.planned_start,
            self.schedule_button,
            self.hold_button,
            self.unhold_button,
            self.release_button,
        ):
            row.addWidget(widget)
        row.addStretch(1)
        self.content_layout.addLayout(row)
        self.table = self.set_table(
            (
                "Position",
                "Work order",
                "Variant",
                "Quantity",
                "Priority",
                "Planned start",
                "Queue status",
            ),
            (),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.schedule_button.clicked.connect(
            lambda: self._emit_selected("schedule_queue", planned_start_at=self._selected_date())
        )
        self.hold_button.clicked.connect(lambda: self._emit_selected("hold_queue"))
        self.unhold_button.clicked.connect(lambda: self._emit_selected("release_queue_hold"))
        self.release_button.clicked.connect(lambda: self._emit_selected("release_work_order"))

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        previous = _table_row_id(self.table)
        work_orders = {
            order.work_order_id: order for order in snapshot.get("work_orders", ())
        }
        queue = snapshot.get("queue", ())
        self.set_table(
            ("Position", "Work order", "Variant", "Quantity", "Priority", "Planned start", "Queue status"),
            (
                (
                    entry.queue_position,
                    entry.work_order_id,
                    "—" if entry.work_order_id not in work_orders else work_orders[entry.work_order_id].variant.value,
                    0 if entry.work_order_id not in work_orders else work_orders[entry.work_order_id].planned_quantity,
                    entry.priority.value,
                    _when(entry.planned_start_at),
                    entry.status.value,
                )
                for entry in queue
            ),
        )
        assert self.table is not None
        for row, entry in enumerate(queue):
            self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, entry.work_order_id)
        _restore_row(self.table, previous)
        self._selection_changed()

    def _selected_date(self) -> datetime:
        value = self.planned_start.dateTime().toPython()
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

    def _emit_selected(self, action: str, **extra: object) -> None:
        work_order_id = _table_row_id(self.table)
        if work_order_id is not None:
            self.action_requested.emit(
                action, {"work_order_id": work_order_id, **extra}
            )

    def _selection_changed(self) -> None:
        row = -1 if self.table is None else self.table.currentRow()
        status = "" if row < 0 else self.table.item(row, 6).text()
        self.schedule_button.setEnabled(row >= 0 and status != "In Progress")
        self.hold_button.setEnabled(row >= 0 and status == "Queued")
        self.unhold_button.setEnabled(row >= 0 and status == "On Hold")
        self.release_button.setEnabled(row >= 0 and status in {"Queued", "In Progress"})


class LiveTrackingPage(DataPage):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Live Tracking",
            "Tracking is refreshed from persisted factory events and packaging records; counts are not estimated.",
            parent,
        )
        self.last_update_label = QLabel("Last tracking update: waiting for data", self)
        self.content_layout.addWidget(self.last_update_label)
        self.progress = QProgressBar(self)
        self.progress.setRange(0, 100)
        self.progress.setFormat("Selected order progress: %p%")
        self.content_layout.addWidget(self.progress)
        self.table = self.set_table(
            (
                "Work order",
                "Customer order",
                "Variant",
                "Stage",
                "Completed",
                "Remaining",
                "Rejected",
                "Reworked",
                "Scrapped",
                "Status",
                "Production start",
                "Last update",
            ),
            (),
        )
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.content_layout.addWidget(QLabel("Production interruptions", self))
        self.interruption_table = QTableWidget(0, 7, self)
        self.interruption_table.setHorizontalHeaderLabels(
            ("Work order", "Machine", "Operation", "Interrupted", "Reason", "Resolved", "Disposition")
        )
        self.interruption_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.interruption_table.setAlternatingRowColors(True)
        self.interruption_table.horizontalHeader().setStretchLastSection(True)
        self.content_layout.addWidget(self.interruption_table, 1)

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        previous = _table_row_id(self.table)
        tracking = snapshot.get("tracking", ())
        self.set_table(
            (
                "Work order",
                "Customer order",
                "Variant",
                "Stage",
                "Completed",
                "Remaining",
                "Rejected",
                "Reworked",
                "Scrapped",
                "Status",
                "Production start",
                "Last update",
            ),
            (
                (
                    item.work_order_id,
                    item.customer_order_id,
                    item.variant.value,
                    item.current_stage,
                    item.actual_completed_quantity,
                    item.remaining_quantity,
                    item.rejected_quantity,
                    item.reworked_quantity,
                    item.scrapped_quantity,
                    item.status.value,
                    _when(item.production_start_at),
                    item.last_update_at.isoformat(),
                )
                for item in tracking
            ),
        )
        assert self.table is not None
        for row, item in enumerate(tracking):
            self.table.item(row, 0).setData(Qt.ItemDataRole.UserRole, item.work_order_id)
        _restore_row(self.table, previous)
        self.last_update_label.setText(
            "Last tracking update: "
            + (
                "no work orders"
                if snapshot.get("last_tracking_update") is None
                else snapshot["last_tracking_update"].isoformat()
            )
        )
        interruptions = snapshot.get("interruptions", ())
        self.interruption_table.setRowCount(len(interruptions))
        for row, item in enumerate(interruptions):
            values = (
                item["work_order_id"],
                item["machine_id"],
                item["operation_name"],
                item["interrupted_at"],
                item["reason"],
                item["resolved_at"],
                item["disposition"],
            )
            for column, value in enumerate(values):
                self.interruption_table.setItem(
                    row, column, QTableWidgetItem("" if value is None else str(value))
                )
        self._selection_changed()

    def _selection_changed(self) -> None:
        if self.table is None or self.table.currentRow() < 0:
            self.progress.setValue(0)
            return
        row = self.table.currentRow()
        completed = int(self.table.item(row, 4).text())
        remaining = int(self.table.item(row, 5).text())
        total = completed + remaining
        self.progress.setValue(0 if total == 0 else round(100 * completed / total))


class GenealogyPage(DataPage):
    action_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Product Genealogy",
            "Search persisted genealogy by packaged lamp, work order, or customer order.",
            parent,
        )
        controls = QHBoxLayout()
        self.mode = QComboBox(self)
        self.mode.addItems(("Finished Lamp ID", "Work Order ID", "Customer Order ID"))
        self.reference = QLineEdit(self)
        self.reference.setPlaceholderText("Enter an exact persisted identifier")
        self.search_button = QPushButton("Search genealogy", self)
        controls.addWidget(self.mode)
        controls.addWidget(self.reference, 1)
        controls.addWidget(self.search_button)
        self.content_layout.addLayout(controls)
        self.result_table = QTableWidget(0, 3, self)
        self.result_table.setHorizontalHeaderLabels(
            ("Finished lamp", "Traceability record", "Persisted value")
        )
        self.result_table.setAlternatingRowColors(True)
        self.result_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.result_table.horizontalHeader().setStretchLastSection(True)
        self.content_layout.addWidget(self.result_table, 1)
        self.history_table = QTableWidget(0, 3, self)
        self.history_table.setHorizontalHeaderLabels(
            ("Finished lamp", "History type", "Record")
        )
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.history_table.horizontalHeader().setStretchLastSection(True)
        self.content_layout.addWidget(QLabel("QC, rework, scrap, and final-test history", self))
        self.content_layout.addWidget(self.history_table, 1)
        self.search_button.clicked.connect(self._search)
        self.reference.returnPressed.connect(self._search)

    def _search(self) -> None:
        reference = self.reference.text().strip()
        if not reference:
            QMessageBox.warning(self, "Genealogy search", "Enter an identifier to search.")
            return
        self.action_requested.emit(
            "search_genealogy",
            {"mode": self.mode.currentText(), "reference": reference},
        )

    def show_results(self, records: object) -> None:
        genealogies = tuple(records) if isinstance(records, (tuple, list)) else (records,)
        rows: list[tuple[str, str, str]] = []
        history: list[tuple[str, str, str]] = []
        component_names = {
            "ALUMINIUM_BASE": "Aluminium base batch",
            "ADJUSTABLE_ARM": "Adjustable arm batch",
            "PLASTIC_HOUSING": "Plastic housing batch",
            "LED_MODULE": "LED module batch",
        }
        for item in genealogies:
            if item is None:
                continue
            lamp_id = item.lamp_id
            values = (
                ("Product variant", item.variant.value),
                ("Customer order", item.customer_order_id),
                ("Work order", item.work_order_id),
                ("Engine production order", item.engine_order_id),
                ("Assembly record", item.assembly_record_id),
                ("Final testing record", item.final_test_record_id),
                ("Packaging record", item.packaging_record_id),
                ("Recorded at", item.recorded_at.isoformat()),
            )
            rows.extend((lamp_id, name, value) for name, value in values)
            for component, batch_id in item.component_batch_ids.items():
                rows.append(
                    (
                        lamp_id,
                        component_names.get(component.name, component.value),
                        batch_id,
                    )
                )
            history_records = (
                ("Final test", item.final_test_history),
            )
            for label, entries in history_records:
                for record in entries:
                    detail = asdict(record) if is_dataclass(record) else {"record": record}
                    history.append(
                        (
                            lamp_id,
                            label,
                            "; ".join(f"{key}: {value}" for key, value in detail.items()),
                        )
                    )
            for component in item.component_history:
                for label, entries in (
                    ("Component QC", component.quality_history),
                    ("Component rework", component.rework_history),
                    ("Component scrap", () if component.scrap_record is None else (component.scrap_record,)),
                ):
                    for record in entries:
                        detail = asdict(record) if is_dataclass(record) else {"record": record}
                        history.append(
                            (
                                lamp_id,
                                label,
                                f"{component.component_type.value} / {component.component_batch_id}: "
                                + "; ".join(f"{key}: {value}" for key, value in detail.items()),
                            )
                        )
        self.result_table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for column, value in enumerate(values):
                self.result_table.setItem(row, column, QTableWidgetItem(str(value)))
        self.history_table.setRowCount(len(history))
        for row, values in enumerate(history):
            for column, value in enumerate(values):
                self.history_table.setItem(row, column, QTableWidgetItem(str(value)))
        if not rows:
            self.result_table.setRowCount(1)
            self.result_table.setItem(
                0, 0, QTableWidgetItem("No packaged genealogy records found.")
            )
            self.result_table.setSpan(0, 0, 1, 3)


class ReportsPage(DataPage):
    action_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "MES Reporting",
            "Exports are rendered from persisted MES and production records in the worker thread.",
            parent,
        )
        form = QFormLayout()
        self.report_type = QComboBox(self)
        self.report_type.addItems([item.value for item in ReportType])
        self.file_format = QComboBox(self)
        self.file_format.addItems([item.value.upper() for item in ReportFormat])
        self.filter_mode = QComboBox(self)
        self.filter_mode.addItems(
            ("Work Order ID", "Customer Order ID", "Finished Lamp ID", "No reference")
        )
        self.reference = QLineEdit(self)
        self.reference.setPlaceholderText("Exact ID; required for customer order report")
        self.save_location = QLineEdit("reports", self)
        self.save_location.setPlaceholderText(
            r"Folder path, e.g. C:\Users\Username\Documents\Reports"
        )
        self.report_date = QDateTimeEdit(self)
        self.report_date.setCalendarPopup(True)
        self.report_date.setDisplayFormat("yyyy-MM-dd")
        self.report_date.setTimeZone(QTimeZone.utc())
        self.report_date.setDateTime(QDateTime.currentDateTimeUtc())
        form.addRow("Report", self.report_type)
        form.addRow("Export format", self.file_format)
        form.addRow("Reference type", self.filter_mode)
        form.addRow("Reference", self.reference)
        form.addRow("Save Location", self.save_location)
        form.addRow("Day / week of", self.report_date)
        self.content_layout.addLayout(form)
        self.export_button = QPushButton("Export report", self)
        self.export_button.setObjectName("primary")
        self.export_button.clicked.connect(self._export)
        self.report_type.currentTextChanged.connect(self._update_filter_modes)
        self._update_filter_modes()
        self.content_layout.addWidget(self.export_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.feedback = QLabel("Select a report and export format.", self)
        self.feedback.setWordWrap(True)
        self.feedback.setObjectName("notice")
        self.content_layout.addWidget(self.feedback)
        self.content_layout.addStretch(1)

    def _update_filter_modes(self) -> None:
        report_type = self.report_type.currentText()
        options = {
            ReportType.CUSTOMER_ORDER.value: ("Customer Order ID",),
            ReportType.PRODUCTION.value: (
                "Work Order ID",
                "Customer Order ID",
                "No reference",
            ),
            ReportType.QUALITY.value: (
                "Work Order ID",
                "Customer Order ID",
                "No reference",
            ),
            ReportType.GENEALOGY.value: (
                "Finished Lamp ID",
                "Work Order ID",
                "Customer Order ID",
                "No reference",
            ),
        }.get(report_type, ("No reference",))
        current = self.filter_mode.currentText()
        self.filter_mode.clear()
        self.filter_mode.addItems(options)
        self.filter_mode.setCurrentText(current if current in options else options[0])

    def _export(self) -> None:
        report_type = self.report_type.currentText()
        mode = self.filter_mode.currentText()
        reference = self.reference.text().strip()
        save_location = self.save_location.text().strip()
        if not save_location:
            self.feedback.setText("Enter a folder path in Save Location.")
            return
        filters: dict[str, object] = {}
        if report_type == ReportType.CUSTOMER_ORDER.value:
            if not reference:
                QMessageBox.warning(
                    self, "Report filter", "Enter a customer order ID for this report."
                )
                return
            filters["customer_order_id"] = reference
        elif report_type == ReportType.GENEALOGY.value and reference:
            key = {
                "Work Order ID": "work_order_id",
                "Customer Order ID": "customer_order_id",
                "Finished Lamp ID": "lamp_id",
            }.get(mode)
            if key is not None:
                filters[key] = reference
        elif report_type in {
            ReportType.PRODUCTION.value,
            ReportType.QUALITY.value,
        } and reference and mode != "No reference":
            key = "customer_order_id" if mode == "Customer Order ID" else "work_order_id"
            filters[key] = reference
        elif report_type == ReportType.DAILY_PRODUCTION.value:
            filters["day"] = self.report_date.date().toPython()
        elif report_type == ReportType.WEEKLY_PRODUCTION.value:
            filters["week_of"] = self.report_date.date().toPython()
        self.feedback.setText("Exporting…")
        self.export_button.setEnabled(False)
        self.action_requested.emit(
            "export_report",
            {
                "report_type": report_type,
                "file_format": self.file_format.currentText().lower(),
                "filters": filters,
                "output_directory": save_location,
            },
        )

    def export_finished(self, path: object) -> None:
        self.export_button.setEnabled(True)
        self.feedback.setText(f"Report exported: {path}")

    def export_failed(self, message: str) -> None:
        self.export_button.setEnabled(True)
        self.feedback.setText(message)


class CustomerOrderDialog(QDialog):
    """Create an order or edit permitted draft details without changing its quantities."""

    def __init__(
        self,
        customers: tuple[dict[str, Any], ...],
        *,
        existing_order: CustomerOrder | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(
            "Edit draft order details" if existing_order is not None else "New customer order"
        )
        self.setMinimumWidth(440)
        self.existing_order = existing_order
        form = QFormLayout(self)
        self.customer = QComboBox(self)
        self.customer.addItem("Create new customer…", "__new__")
        for item in customers:
            self.customer.addItem(item["name"], item["customer_id"])
        self.customer_name = QLineEdit(self)
        self.customer_email = QLineEdit(self)
        self.customer_phone = QLineEdit(self)
        self.customer_fields = QWidget(self)
        customer_form = QFormLayout(self.customer_fields)
        customer_form.setContentsMargins(0, 0, 0, 0)
        customer_form.addRow("Name", self.customer_name)
        customer_form.addRow("Email", self.customer_email)
        customer_form.addRow("Phone", self.customer_phone)
        self.delivery = QDateTimeEdit(self)
        self.delivery.setCalendarPopup(True)
        self.delivery.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.delivery.setTimeZone(QTimeZone.utc())
        self.delivery.setDateTime(QDateTime.currentDateTimeUtc().addDays(7))
        self.priority = QComboBox(self)
        for priority in CustomerPriority:
            self.priority.addItem(priority.value.title(), priority.value)
        self.notes = QTextEdit(self)
        self.notes.setMaximumHeight(80)
        form.addRow("Customer", self.customer)
        form.addRow(self.customer_fields)
        form.addRow("Requested delivery (UTC)", self.delivery)
        form.addRow("Priority", self.priority)
        if existing_order is None:
            self.variant_inputs: dict[LampVariant, QSpinBox] = {}
            for variant in LampVariant:
                quantity = QSpinBox(self)
                quantity.setRange(0, 1_000_000_000)
                quantity.setSpecialValueText("Not ordered")
                self.variant_inputs[variant] = quantity
                form.addRow(f"{variant.value} ordered quantity", quantity)
        else:
            self.variant_inputs = {}
            order_lines = ", ".join(
                f"{line.variant.value}: {line.ordered_quantity}"
                for line in existing_order.lines
            )
            self.quantities_label = QLabel(order_lines, self)
            form.addRow("Customer-requested quantities", self.quantities_label)
            self.customer.setCurrentIndex(
                self.customer.findData(existing_order.customer_id)
            )
            self.customer.setEnabled(False)
            self.delivery.setDateTime(
                QDateTime.fromString(
                    existing_order.requested_delivery_at.isoformat(), Qt.DateFormat.ISODateWithMs
                )
            )
            self.priority.setCurrentIndex(
                self.priority.findData(existing_order.priority.value)
            )
            self.notes.setPlainText(existing_order.notes)
        form.addRow("Notes", self.notes)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.customer.currentIndexChanged.connect(self._customer_changed)
        self._customer_changed()

    def _customer_changed(self) -> None:
        self.customer_fields.setVisible(
            self.existing_order is None and self.customer.currentData() == "__new__"
        )

    def order_payload(self) -> dict[str, Any]:
        value = self.delivery.dateTime().toPython()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        payload: dict[str, Any] = {
            "requested_delivery_at": value,
            "priority": self.priority.currentData(),
            "notes": self.notes.toPlainText().strip(),
        }
        if self.existing_order is not None:
            payload["customer_order_id"] = self.existing_order.customer_order_id
            return payload
        payload.update(
            {
                "customer_id": self.customer.currentData(),
                "customer_name": self.customer_name.text().strip(),
                "email": self.customer_email.text().strip(),
                "phone": self.customer_phone.text().strip(),
                "lines": [
                    {"variant": variant.value, "quantity": quantity.value()}
                    for variant, quantity in self.variant_inputs.items()
                    if quantity.value() > 0
                ],
            }
        )
        return payload

    def accept(self) -> None:
        payload = self.order_payload()
        if self.existing_order is None:
            if payload["customer_id"] == "__new__" and not payload["customer_name"]:
                QMessageBox.warning(self, "Customer required", "Enter a customer name.")
                return
            if not payload["lines"]:
                QMessageBox.warning(
                    self, "Order quantity required", "Enter a positive quantity for at least one variant."
                )
                return
        super().accept()

