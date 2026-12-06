"""Line overview page."""

from __future__ import annotations

from collections.abc import Mapping

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QTableWidget, QTableWidgetItem, QWidget

from HMI.demo_production import DEMO_SOURCE_KEY, DEMO_SOURCE_VALUE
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
        pacing = snapshot.get("pacing", {})
        pacing = pacing if isinstance(pacing, dict) else {}
        simulated_hours = simulation_time / 3600
        actual_rate = output_count / simulated_hours if simulated_hours > 0 else 0.0
        orders = [
            order
            for order in snapshot.get("orders", [])
            if isinstance(order, Mapping)
        ]
        demo_orders = [
            order
            for order in orders
            if isinstance(order.get("shipping"), Mapping)
            and order["shipping"].get(DEMO_SOURCE_KEY) == DEMO_SOURCE_VALUE
        ]
        demo_run = snapshot.get("automatic_demo", {})
        demo_run = demo_run.get("run", {}) if isinstance(demo_run, Mapping) else {}
        demo_run = demo_run if isinstance(demo_run, Mapping) else {}
        packaged_demo_orders = int(demo_run.get("packaged_lamps", 0))
        demo_quantity = int(demo_run.get("total_quantity", 0))
        demo_order_count = int(demo_run.get("logical_order_count", 0))
        demo_remaining = int(demo_run.get("remaining_quantity", 0))
        latest_demo = demo_orders[-1] if demo_orders else None
        demo_progress = (
            "Not started"
            if not demo_run.get("run_id")
            else (
                f"{packaged_demo_orders}/{demo_quantity} packaged; "
                f"{demo_remaining} remaining · {demo_order_count} logical orders"
            )
        )
        latest_demo_label = (
            "—"
            if latest_demo is None
            else f"{latest_demo.get('order_id')} · {latest_demo.get('status')}"
        )
        automation = snapshot.get("automatic_demo", {})
        automation = automation if isinstance(automation, Mapping) else {}
        estimate = snapshot.get("runtime_estimate", {})
        estimate = estimate if isinstance(estimate, Mapping) else {}
        real_seconds = float(estimate.get("real_duration_seconds", 0.0))
        machines = [
            machine
            for machine in snapshot.get("machines", [])
            if isinstance(machine, Mapping)
        ]
        stage_progress = {
            machine_id: sum(
                machine.get("state") == "RUNNING"
                for machine in machines
                if machine.get("machine_id") == machine_id
            )
            for machine_id in ("M05", "M06", "M07")
        }
        bin_levels = ", ".join(
            f"{item.get('component')}: {item.get('quantity', 0)}/{item.get('capacity', 0)}"
            for item in snapshot.get("bins", [])
            if isinstance(item, Mapping)
        )
        self.set_table(
            ("Metric", "Current value"),
            (
                ("Production state", snapshot.get("engine_status", "Unavailable")),
                ("Packaged lamps (database)", output_count),
                ("Production orders", len(orders)),
                ("Automatic Demo Mode", "Enabled"),
                ("Basic demo progress", demo_progress),
                ("Basic demo total quantity", demo_quantity),
                ("Basic demo logical order count", demo_order_count),
                ("Packaged lamps this run", packaged_demo_orders),
                ("Remaining lamps this run", demo_remaining),
                ("Latest Basic demo order", latest_demo_label),
                ("Component inspections recorded", automation.get("component_inspections", 0)),
                ("Automatic rework count", automation.get("rework_count", 0)),
                ("Automatic scrap count", automation.get("scrap_count", 0)),
                ("Approved FIFO BIN levels", bin_levels or "No approved BIN stock"),
                ("M05 assembly", "Running" if stage_progress["M05"] else "Idle / waiting"),
                ("M06 final testing", "Running" if stage_progress["M06"] else "Idle / waiting"),
                ("M07 packaging", "Running" if stage_progress["M07"] else "Idle / waiting"),
                ("Completed lamps", output_count),
                ("Machines reporting", len(machines)),
                ("Open faults", snapshot.get("active_fault_count", 0)),
                ("Simulation time (s)", f"{simulation_time:.1f}"),
                ("Target production rate", f"{pacing.get('target_lamps_per_hour', 0)} lamps/hour"),
                ("Actual packaged rate", f"{actual_rate:.2f} lamps/simulated hour"),
                ("M05 release interval", f"{pacing.get('release_interval_seconds', 0)} simulated seconds"),
                ("Simulation speed", f"{pacing.get('simulation_speed', 0)}x"),
                (
                    "Estimated demo runtime",
                    f"{real_seconds / 60:.2f} real minutes at "
                    f"{pacing.get('simulation_speed', 0)}x",
                ),
                (
                    "Startup / component readiness",
                    f"{float(estimate.get('startup_overhead_seconds', 0.0)):.1f} "
                    "simulated seconds",
                ),
                (
                    "Final pipeline overhead",
                    f"{float(estimate.get('pipeline_overhead_seconds', 0.0)):.1f} "
                    "simulated seconds",
                ),
                ("Throughput bottleneck", estimate.get("bottleneck_machine_id", "Unavailable")),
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