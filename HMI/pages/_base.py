"""Shared table and page scaffolding."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


class DataPage(QWidget):
    """Base page with a title, factual subtitle, and tabular data area."""

    def __init__(self, title: str, subtitle: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(f"page_{title.lower().replace(' ', '_')}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 20)
        layout.setSpacing(12)
        self.title_label = QLabel(title)
        self.title_label.setObjectName("page_title")
        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setObjectName("page_subtitle")
        self.subtitle_label.setWordWrap(True)
        layout.addWidget(self.title_label)
        layout.addWidget(self.subtitle_label)
        self.content_layout = layout
        self.table: QTableWidget | None = None

    def set_table(
        self,
        headers: Sequence[str],
        rows: Iterable[Sequence[object]],
        *,
        empty_text: str = "No records available.",
    ) -> QTableWidget:
        """Replace the page table with the supplied service snapshot."""

        materialized = [tuple(row) for row in rows]
        if self.table is None or self.table.columnCount() != len(headers):
            table = QTableWidget(0, len(headers), self)
            table.setHorizontalHeaderLabels(list(headers))
            table.setAlternatingRowColors(True)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            table.verticalHeader().setVisible(False)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            self.content_layout.addWidget(table, 1)
            self.table = table
        else:
            table = self.table
            current_headers = [
                table.horizontalHeaderItem(index).text()
                for index in range(table.columnCount())
            ]
            if current_headers != list(headers):
                table.setHorizontalHeaderLabels(list(headers))
            table.clearSpans()
        table.clearContents()
        table.setRowCount(max(1, len(materialized)))
        for row_index, row in enumerate(materialized):
            for column, value in enumerate(row):
                item = QTableWidgetItem("" if value is None else str(value))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                table.setItem(row_index, column, item)
        if not materialized:
            item = QTableWidgetItem(empty_text)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(0, 0, item)
            table.setSpan(0, 0, 1, max(1, len(headers)))
        table.resizeRowsToContents()
        return table
