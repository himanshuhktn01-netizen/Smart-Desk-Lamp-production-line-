"""Quality-control page."""

from __future__ import annotations

import json

from PySide6.QtWidgets import QVBoxLayout, QWidget

from HMI.pages._base import DataPage


class QualityControlPage(QWidget):
    """Show pending engine QC handoffs and recorded inspection facts."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_quality_control")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.components_page = DataPage(
            "Pending Component Inspections",
            "Automatic demo mode records criteria-based measurements and outcomes; "
            "manual inspection is available when it is disabled.",
            self,
        )
        self.final_page = DataPage(
            "Pending Final Tests",
            "Automatic demo mode evaluates measured results against variant criteria; "
            "manual test results remain available when it is disabled.",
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

        component_rows = [
            (
                item.get("batch_id"),
                item.get("component"),
                item.get("machine_id"),
                item.get("order_id"),
            )
            for item in snapshot.get("pending_component_inspections", [])
        ]
        self.components_page.set_table(
            ("Batch", "Component", "Machine", "Order"),
            component_rows,
            empty_text="No component batches are awaiting inspection.",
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
                        (
                            "Measurements: "
                            + json.dumps(item.get("measured_values"), sort_keys=True)
                            if item.get("measured_values") is not None
                            else None
                        ),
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
                "; ".join(
                    value
                    for value in (
                        item.get("defect_reason"),
                        (
                            "Measurements: "
                            + json.dumps(
                                [
                                    {
                                        "operation": operation["operation_name"],
                                        "passed": operation["passed"],
                                        "values": operation["measured_values"],
                                    }
                                    for operation in item.get("operations", [])
                                ],
                                sort_keys=True,
                            )
                            if item.get("operations")
                            else None
                        ),
                    )
                    if value
                ),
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
        ]
        self.history_page.set_table(
            ("Record", "Subject", "Result", "Timestamp", "Notes"),
            history_rows,
            empty_text="No quality records have been persisted.",
        )