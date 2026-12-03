"""Production order and line-flow page."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from HMI.pages._base import DataPage
from HMI.widgets.machine_card import MachineCard


class ProductionLinePage(DataPage):
    """Show actual orders and their engine-reported lifecycle states."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            "Production Line",
            "Start creates or resumes a Basic Lamp demo run; machine execution and production records remain engine-owned.",
            parent,
        )
        run_summary = QHBoxLayout()
        self.demo_run_label = QLabel("Demo run: not started")
        self.demo_progress_label = QLabel("Packaged lamps: 0")
        run_summary.addWidget(self.demo_run_label)
        run_summary.addStretch(1)
        run_summary.addWidget(self.demo_progress_label)
        self.content_layout.addLayout(run_summary)
        self.flow_panel = QFrame(self)
        self.flow_panel.setObjectName("flow_panel")
        flow_layout = QVBoxLayout(self.flow_panel)
        flow_layout.setContentsMargins(0, 0, 0, 0)
        flow_layout.setSpacing(8)

        component_heading = QLabel(
            "M01–M04 · Independent component routes to their matching approved BINs"
        )
        component_heading.setObjectName("section_heading")
        flow_layout.addWidget(component_heading)
        component_scroll, component_container, component_layout = self._scrollable_row()
        self.component_cards: dict[str, MachineCard] = {}
        for machine_id in ("M01", "M02", "M03", "M04"):
            card = MachineCard(
                {"machine_id": machine_id, "name": "", "state": "Idle"},
                component_container,
            )
            card.setMinimumWidth(205)
            self.component_cards[machine_id] = card
            route = QWidget(component_container)
            route_layout = QVBoxLayout(route)
            route_layout.setContentsMargins(0, 0, 0, 0)
            route_layout.setSpacing(2)
            route_layout.addWidget(card)
            bin_label = QLabel("↓ matching approved BIN")
            route_layout.addWidget(bin_label)
            component_layout.addWidget(route)
        component_scroll.setMinimumHeight(165)
        flow_layout.addWidget(component_scroll)

        flow_heading = QLabel("Approved BINs → final production flow")
        flow_heading.setObjectName("section_heading")
        flow_layout.addWidget(flow_heading)
        downstream_scroll, downstream_container, downstream_layout = self._scrollable_row(
            minimum_width=850
        )
        self.bin_node, self.bin_detail = self._make_bin_node(downstream_container)
        downstream_layout.addWidget(self.bin_node)
        downstream_layout.addWidget(self._arrow(downstream_container))
        self.downstream_cards: dict[str, MachineCard] = {}
        for machine_id in ("M05", "M06", "M07"):
            card = MachineCard(
                {"machine_id": machine_id, "name": "", "state": "Idle"},
                downstream_container,
            )
            card.setMinimumWidth(195)
            self.downstream_cards[machine_id] = card
            downstream_layout.addWidget(card)
            if machine_id != "M07":
                downstream_layout.addWidget(self._arrow(downstream_container))
        downstream_scroll.setMinimumHeight(150)
        flow_layout.addWidget(downstream_scroll)
        self.content_layout.addWidget(self.flow_panel)

    @staticmethod
    def _scrollable_row(
        *, minimum_width: int = 0
    ) -> tuple[QScrollArea, QWidget, QHBoxLayout]:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        if minimum_width:
            container.setMinimumWidth(minimum_width)
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        scroll.setWidget(container)
        return scroll, container, layout

    @staticmethod
    def _arrow(parent: QWidget) -> QLabel:
        arrow = QLabel("→", parent)
        arrow.setObjectName("flow_arrow")
        return arrow

    @staticmethod
    def _make_bin_node(parent: QWidget) -> tuple[QFrame, QLabel]:
        node = QFrame(parent)
        node.setObjectName("bin_node")
        node.setMinimumWidth(180)
        layout = QVBoxLayout(node)
        heading = QLabel("4 Approved BINs", node)
        heading.setObjectName("node_heading")
        layout.addWidget(heading)
        detail = QLabel("FIFO · one per component route", node)
        detail.setObjectName("node_detail")
        layout.addWidget(detail)
        return node, detail

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Render machine flow and persisted production orders."""

        machines = {
            machine.get("machine_id"): machine
            for machine in snapshot.get("machines", [])
            if isinstance(machine, dict)
        }
        for machine_id, card in self.component_cards.items():
            machine = machines.get(machine_id)
            if machine is not None:
                card.update_machine(machine)
        for machine_id, card in self.downstream_cards.items():
            machine = machines.get(machine_id)
            if machine is not None:
                card.update_machine(machine)
        bin_levels = {
            item.get("component"): f"{item.get('quantity', 0)}/{item.get('capacity', 0)}"
            for item in snapshot.get("bins", [])
            if isinstance(item, dict)
        }
        self.bin_detail.setText(
            " · ".join(f"{component}: {level}" for component, level in bin_levels.items())
            or "No approved BIN stock"
        )
        rows = [
            (
                order.get("order_id"),
                order.get("variant"),
                order.get("status"),
                order.get("requested_at"),
                order.get("shipping"),
            )
            for order in snapshot.get("orders", [])
        ]
        demo_run = snapshot.get("demo_run")
        if isinstance(demo_run, dict) and demo_run.get("run_id"):
            self.demo_run_label.setText(
                f"Demo run {demo_run['run_id']} · {demo_run.get('status', 'UNKNOWN')}"
            )
            self.demo_progress_label.setText(
                f"Demo orders completed: {demo_run.get('completed_order_count', 0)}/"
                f"{demo_run.get('order_count', 0)} · Packaged lamps: "
                f"{demo_run.get('completed_lamp_count', 0)}/"
                f"{demo_run.get('lamp_quantity', 0)}"
            )
            demo_orders = demo_run.get("orders", [])
            if isinstance(demo_orders, list):
                demo_rows = [
                    (
                        item.get("order_id"),
                        item.get("variant"),
                        f"{item.get('completed_quantity', 0)}/"
                        f"{item.get('quantity', 0)}",
                        item.get("status"),
                    )
                    for item in demo_orders
                    if isinstance(item, dict)
                ]
                self.set_table(
                    ("Demo order", "Variant", "Packaged / quantity", "Stage"),
                    demo_rows,
                    empty_text="No demo orders have been created.",
                )
                return
        else:
            self.demo_run_label.setText("Demo run: not started")
            self.demo_progress_label.setText("Packaged lamps: 0")
        self.set_table(
            ("Order", "Variant", "Stage", "Requested", "Shipping"),
            rows,
            empty_text="No production orders have been requested.",
        )