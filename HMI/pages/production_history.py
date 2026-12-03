"""Persisted product, genealogy, fault, and interruption history."""

from __future__ import annotations

from PySide6.QtWidgets import QLabel, QTabWidget, QVBoxLayout, QWidget

from HMI.pages._base import DataPage


class ProductionHistoryPage(QWidget):
    """Display historical production facts and traceability records."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_production_history")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 20)
        layout.setSpacing(12)
        title = QLabel("Production History", self)
        title.setObjectName("page_title")
        subtitle = QLabel(
            "Completed goods, component genealogy, production records, faults, "
            "and interruptions from persistent database records.",
            self,
        )
        subtitle.setObjectName("page_subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(title)
        layout.addWidget(subtitle)

        self.tabs = QTabWidget(self)
        self.completed_page = DataPage(
            "Completed Lamps",
            "Packaged finished products and recorded shipping information.",
            self.tabs,
        )
        self.genealogy_page = DataPage(
            "Product Genealogy",
            "The four component batches assigned to each assembled lamp.",
            self.tabs,
        )
        self.orders_page = DataPage(
            "Production Records",
            "Persisted production orders and their last engine-reported stage.",
            self.tabs,
        )
        self.faults_page = DataPage(
            "Fault History",
            "All recorded faults, including acknowledgement and resolution state.",
            self.tabs,
        )
        self.interruptions_page = DataPage(
            "Interruption History",
            "Interrupted operations and their inspection or recovery disposition.",
            self.tabs,
        )
        self.tabs.addTab(self.completed_page, "Completed Lamps")
        self.tabs.addTab(self.genealogy_page, "Genealogy")
        self.tabs.addTab(self.orders_page, "Production Records")
        self.tabs.addTab(self.faults_page, "Faults")
        self.tabs.addTab(self.interruptions_page, "Interruptions")
        layout.addWidget(self.tabs, 1)

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Refresh all history views from the worker snapshot."""

        completed_rows = [
            (
                item.get("lamp_id"),
                item.get("variant"),
                item.get("assembled_at"),
                item.get("package_id"),
                item.get("packaged_at"),
                item.get("shipping_information"),
            )
            for item in snapshot.get("completed_lamps", [])
        ]
        self.completed_page.set_table(
            ("Lamp ID", "Variant", "Assembled", "Package ID", "Packaged", "Shipping"),
            completed_rows,
            empty_text="No packaged lamps have been recorded.",
        )
        genealogy_rows = [
            (
                item.get("lamp_id"),
                item.get("variant"),
                item.get("component_type"),
                item.get("component_batch_id"),
                item.get("assembled_at"),
            )
            for item in snapshot.get("genealogy", [])
        ]
        self.genealogy_page.set_table(
            ("Lamp ID", "Variant", "Component", "Component Batch", "Assembled"),
            genealogy_rows,
            empty_text="No product genealogy has been recorded.",
        )
        order_rows = [
            (
                order.get("order_id"),
                order.get("variant"),
                order.get("status"),
                order.get("requested_at"),
                order.get("updated_at"),
                "Yes" if order.get("packaged") else "No",
            )
            for order in snapshot.get("orders", [])
        ]
        self.orders_page.set_table(
            ("Order", "Variant", "Last stage", "Requested", "Updated", "Packaged"),
            order_rows,
            empty_text="No production history has been recorded.",
        )
        fault_rows = []
        for fault in snapshot.get("faults", []):
            severity = getattr(fault, "severity", "")
            fault_rows.append(
                (
                    getattr(fault, "fault_id", ""),
                    getattr(severity, "value", severity),
                    getattr(fault, "machine_id", None) or "—",
                    getattr(fault, "description", ""),
                    getattr(fault, "timestamp", ""),
                    getattr(fault, "acknowledged_by", None) or "—",
                    getattr(fault, "resolved_by", None) or "—",
                )
            )
        self.faults_page.set_table(
            (
                "Fault ID",
                "Severity",
                "Machine",
                "Description",
                "Reported",
                "Acknowledged by",
                "Resolved by",
            ),
            fault_rows,
            empty_text="No faults have been recorded.",
        )
        interruption_rows = [
            (
                item.get("interruption_id"),
                item.get("fault_id") or "—",
                item.get("order_id"),
                item.get("machine_id"),
                item.get("operation_name"),
                item.get("operation_elapsed_seconds"),
                item.get("interrupted_at"),
                item.get("disposition") or "Awaiting inspection",
                item.get("recovery_operator_id") or "—",
                item.get("inspection_notes") or "—",
            )
            for item in snapshot.get("interruptions", [])
        ]
        self.interruptions_page.set_table(
            (
                "Interruption ID",
                "Fault ID",
                "Order",
                "Machine",
                "Operation",
                "Elapsed (s)",
                "Interrupted",
                "Disposition",
                "Operator",
                "Inspection Notes",
            ),
            interruption_rows,
            empty_text="No interrupted operations have been recorded.",
        )
