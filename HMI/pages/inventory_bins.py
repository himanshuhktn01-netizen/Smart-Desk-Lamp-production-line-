"""Approved-component BIN and raw-material inventory page."""

from __future__ import annotations

from PySide6.QtWidgets import QVBoxLayout, QWidget

from HMI.pages._base import DataPage


class InventoryBinsPage(QWidget):
    """Display current approved BIN contents and persisted material stock."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_inventory_bins")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.bins_page = DataPage(
            "Approved Component BINs",
            "Current FIFO component stock reported by InventoryManager.",
            self,
        )
        self.materials_page = DataPage(
            "Raw and Purchased Materials",
            "Persisted material stock; no quantities are estimated.",
            self,
        )
        layout.addWidget(self.bins_page, 1)
        layout.addWidget(self.materials_page, 1)

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Refresh BIN and material tables."""

        self.bins_page.set_table(
            ("Component", "Machine", "Quantity", "Capacity", "Available"),
            (
                (
                    item.get("component"),
                    item.get("machine_id"),
                    item.get("quantity"),
                    item.get("capacity"),
                    item.get("available_capacity"),
                )
                for item in snapshot.get("bins", [])
            ),
            empty_text="No approved-component BINs are configured.",
        )
        self.materials_page.set_table(
            ("Material", "Quantity", "Unit"),
            (
                (item.get("material_name"), item.get("quantity"), item.get("unit"))
                for item in snapshot.get("materials", [])
            ),
            empty_text="No material stock records are available.",
        )