"""Compact status label styled by operational state."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QWidget


class StatusBadge(QLabel):
    """Display a concise engine, machine, or order state."""

    def __init__(self, value: str = "Unknown", parent: QWidget | None = None) -> None:
        super().__init__(value, parent)
        self.setMinimumWidth(84)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_status(value)

    def set_status(self, value: str) -> None:
        """Set status text and its semantic color."""

        self.setText(value.replace("_", " ").title())
        normalized = value.upper()
        color = (
            "#52d3a2"
            if normalized in {"RUNNING", "PACKAGED", "TESTED_PASS", "PASS"}
            else "#a986e8"
            if normalized == "MAINTENANCE"
            else "#e7bd60"
            if normalized in {
                "BLOCKED/WAITING",
                "STOPPING",
                "HELD",
                "PAUSED",
                "WAITING",
                "WARNING",
                "BLOCKED",
            }
            else "#ef7a83"
            if normalized in {"FAULT", "FAILED", "SCRAPPED", "EMERGENCY"}
            else "#a9b6c2"
        )
        self.setStyleSheet(
            f"QLabel {{ color: {color}; background: #202d38; "
            "border-radius: 4px; padding: 4px 8px; font-weight: 600; }}"
        )