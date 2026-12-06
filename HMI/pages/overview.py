"""Line overview page."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QTableWidget, QTableWidgetItem, QWidget

from HMI.pages._base import DataPage


class OverviewPage(DataPage):
    """Summarize live engine state, machine status, and persisted output."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Overview",
            "Live production-engine state and persisted line output.",
            parent,
        )
        self.active_faults_table: QTableWidget | None = None

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Render the most recent worker-produced snapshot."""

        output_count = int(snapshot.get("output_count", 0))
        simulation_time = float(snapshot.get("simulation_time", 0.0))
        demo = snapshot.get("demo_production", {})
        demo = demo if isinstance(demo, dict) else {}
        machines = [
            machine
            for machine in snapshot.get("machines", [])
            if isinstance(machine, dict)
        ]
        actively_processing = sum(
            isinstance(machine.get("job"), dict)
            and machine["job"].get("status") == "RUNNING"
            for machine in machines
        )
        machine_states = " · ".join(
            f"{machine.get('machine_id')}: {machine.get('state')}"
            for machine in machines
        )
        pacing = snapshot.get("pacing", {})
        pacing = pacing if isinstance(pacing, dict) else {}
        simulated_hours = simulation_time / 3600
        actual_rate = output_count / simulated_hours if simulated_hours > 0 else 0.0
        self.set_table(
            ("Metric", "Current value"),
            (
                (
                    "Production state",
                    snapshot.get(
                        "production_state", snapshot.get("engine_status", "Unavailable")
                    ),
                ),
                ("Current run ID", demo.get("run_id") or "—"),
                ("Current production order", demo.get("order_id") or "—"),
                ("Current target quantity", demo.get("target_quantity", 0)),
                ("Packaged in current run", demo.get("packaged_quantity", 0)),
                ("Packaged lamps (database)", output_count),
                ("Production orders", len(snapshot.get("orders", []))),
                ("Machines reporting", len(machines)),
                ("Machines actively processing", actively_processing),
                ("Machine execution status", machine_states or "Unavailable"),
                ("Open faults", snapshot.get("active_fault_count", 0)),
                ("Simulation time (s)", f"{simulation_time:.1f}"),
                ("Target production rate", f"{pacing.get('target_lamps_per_hour', 0)} lamps/hour"),
                ("Actual packaged rate", f"{actual_rate:.2f} lamps/simulated hour"),
                ("M05 release interval", f"{pacing.get('release_interval_seconds', 0)} simulated seconds"),
                ("Simulation speed", f"{pacing.get('simulation_speed', 0)}x"),
            ),
        )
        if self.active_faults_table is None:
            heading = QLabel("Active faults and alerts", self)
            heading.setObjectName("section_heading")
            self.content_layout.addWidget(heading)
            self.active_faults_table = QTableWidget(0, 5, self)
            self.active_faults_table.setHorizontalHeaderLabels(
                ("Severity", "Machine", "Description", "Reported", "Acknowledgement")
            )
            self.active_faults_table.setAlternatingRowColors(True)
            self.active_faults_table.setEditTriggers(
                QTableWidget.EditTrigger.NoEditTriggers
            )
            self.active_faults_table.verticalHeader().setVisible(False)
            self.active_faults_table.horizontalHeader().setStretchLastSection(True)
            self.content_layout.addWidget(self.active_faults_table, 1)
        faults = [
            fault
            for fault in snapshot.get("faults", [])
            if bool(getattr(fault, "active", False))
        ]
        self.active_faults_table.setRowCount(len(faults))
        for row, fault in enumerate(faults):
            severity = getattr(fault, "severity", "")
            values = (
                getattr(severity, "value", severity),
                getattr(fault, "machine_id", None) or "—",
                getattr(fault, "description", ""),
                getattr(fault, "timestamp", ""),
                "Acknowledged" if getattr(fault, "acknowledged_at", None) else "Unacknowledged",
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(str(value))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.active_faults_table.setItem(row, column, item)
        self.active_faults_table.resizeRowsToContents()