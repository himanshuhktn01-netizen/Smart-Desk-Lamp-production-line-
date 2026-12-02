"""Read-only E10 delivery and machine telemetry status page."""

from __future__ import annotations

import os
from collections.abc import Mapping

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

from HMI.pages._base import DataPage


class E10MonitoringPage(DataPage):
    """Show local delivery health and the latest authoritative machine snapshot."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "E10 Monitoring",
            "Read-only telemetry delivery and machine status. Production controls remain on the operator pages.",
            parent,
        )
        self._grafana_url = os.environ.get(
            "GRAFANA_URL", "http://localhost:3000"
        ).strip()

        status_grid = QGridLayout()
        self.enabled_label = QLabel("Disabled")
        self.influx_status_label = QLabel("Disabled")
        self.delivery_status_label = QLabel("Disabled")
        self.pending_count_label = QLabel("0")
        self.last_success_label = QLabel("Never")
        for row, (title, value) in enumerate(
            (
                ("Telemetry enabled", self.enabled_label),
                ("InfluxDB connection", self.influx_status_label),
                ("Delivery status", self.delivery_status_label),
                ("Pending buffer records", self.pending_count_label),
                ("Last successful delivery", self.last_success_label),
            )
        ):
            status_grid.addWidget(QLabel(title), row, 0)
            status_grid.addWidget(value, row, 1)
        self.content_layout.addLayout(status_grid)

        link_row = QHBoxLayout()
        self.grafana_button = QPushButton("Open Grafana")
        self.grafana_button.clicked.connect(self._open_grafana)
        self.grafana_status_label = QLabel()
        link_row.addWidget(self.grafana_button)
        link_row.addWidget(self.grafana_status_label, 1)
        self.content_layout.addLayout(link_row)

        machine_heading = QLabel("Machine telemetry")
        machine_heading.setObjectName("section_heading")
        self.content_layout.addWidget(machine_heading)
        self.set_table(
            ("Machine", "State", "Operation", "Order", "Progress", "Cycle (s)"),
            (),
        )
        errors_heading = QLabel("Recent telemetry errors")
        errors_heading.setObjectName("section_heading")
        self.content_layout.addWidget(errors_heading)
        self.recent_errors = QPlainTextEdit()
        self.recent_errors.setReadOnly(True)
        self.recent_errors.setMaximumBlockCount(10)
        self.content_layout.addWidget(self.recent_errors)

    def update_snapshot(self, snapshot: object) -> None:
        """Refresh from the worker's value-only production and health snapshot."""

        if not isinstance(snapshot, dict):
            return
        health = snapshot.get("e10_health", {})
        if not isinstance(health, dict):
            health = {}
        self.enabled_label.setText(
            "Enabled" if health.get("enabled", False) else "Disabled"
        )
        self.influx_status_label.setText(str(health.get("influx_status", "Unknown")))
        self.delivery_status_label.setText(
            str(health.get("delivery_status", "Unknown"))
        )
        self.pending_count_label.setText(
            str(health.get("pending_buffer_count", 0))
        )
        self.last_success_label.setText(
            str(health.get("last_successful_at") or "Never")
        )

        machine_rows: list[tuple[object, ...]] = []
        machines = snapshot.get("machines", ())
        if isinstance(machines, (list, tuple)):
            for machine in machines:
                if not isinstance(machine, Mapping):
                    continue
                job = machine.get("job")
                if not isinstance(job, Mapping):
                    job = {}
                cycle_time = machine.get("cycle_time_seconds", 0)
                elapsed = job.get("elapsed_seconds", 0)
                try:
                    progress = (
                        f"{min(100.0, float(elapsed) / float(cycle_time) * 100):.1f}%"
                        if float(cycle_time) > 0
                        else "—"
                    )
                except (TypeError, ValueError):
                    progress = "—"
                machine_rows.append(
                    (
                        machine.get("machine_id", ""),
                        machine.get("state", "Unknown"),
                        machine.get("operation") or "—",
                        job.get("order_id") or "—",
                        progress,
                        cycle_time,
                    )
                )
        self.set_table(
            ("Machine", "State", "Operation", "Order", "Progress", "Cycle (s)"),
            machine_rows,
            empty_text="No machine snapshot available.",
        )

        errors = health.get("recent_errors", ())
        if isinstance(errors, (list, tuple)):
            messages = [
                f"{item.get('occurred_at', '')}: {item.get('message', '')}"
                for item in errors
                if isinstance(item, Mapping)
            ]
        else:
            messages = []
        self.recent_errors.setPlainText(
            "\n".join(messages) if messages else "No recent telemetry errors."
        )

    def _open_grafana(self) -> None:
        url = QUrl(self._grafana_url)
        if (
            not url.isValid()
            or url.scheme() not in {"http", "https"}
            or not url.host()
        ):
            self.grafana_status_label.setText("GRAFANA_URL must be an http(s) URL.")
            return
        if not QDesktopServices.openUrl(url):
            self.grafana_status_label.setText("Unable to open Grafana.")
        else:
            self.grafana_status_label.setText("")
