"""Shared notifications page for both Normal HMI and MES HMI."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from HMI.pages._base import DataPage


class NotificationsPage(QWidget):
    """Display deduplicated factory notifications persisted in SQLite."""

    acknowledge_all_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_notifications")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.data_page = DataPage(
            "Factory Notifications",
            "Live persisted production, inventory, quality, and order notifications.",
            self,
        )
        controls = QHBoxLayout()
        controls.addStretch(1)
        self.ack_button = QPushButton("Acknowledge all", self.data_page)
        self.ack_button.clicked.connect(self.acknowledge_all_requested.emit)
        controls.addWidget(self.ack_button)
        self.data_page.content_layout.addLayout(controls)
        layout.addWidget(self.data_page, 1)

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        notifications = snapshot.get("notifications", ())
        rows = []
        for item in notifications:
            if isinstance(item, dict):
                related = ", ".join(
                    part
                    for part in (
                        f"M:{item['machine_id']}" if item.get("machine_id") else "",
                        f"O:{item['order_id']}" if item.get("order_id") else "",
                        f"C:{item['component_id']}" if item.get("component_id") else "",
                    )
                    if part
                )
                rows.append(
                    (
                        item.get("timestamp", ""),
                        item.get("severity", "INFO"),
                        item.get("event_type", ""),
                        item.get("message", ""),
                        related or "-",
                        "Yes" if item.get("acknowledged") else "No",
                    )
                )
        self.data_page.set_table(
            ("Timestamp", "Severity", "Event Type", "Message", "Related ID", "Ack"),
            rows,
            empty_text="No factory notifications recorded yet.",
        )


class NotificationsDialog(QDialog):
    """Non-blocking notifications window shared by Normal HMI and MES HMI."""

    acknowledge_all_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Factory Notifications")
        self.resize(900, 500)
        layout = QVBoxLayout(self)
        self.page = NotificationsPage(self)
        self.page.acknowledge_all_requested.connect(self.acknowledge_all_requested.emit)
        layout.addWidget(self.page, 1)

    def update_snapshot(self, snapshot: dict[str, Any]) -> None:
        self.page.update_snapshot(snapshot)
