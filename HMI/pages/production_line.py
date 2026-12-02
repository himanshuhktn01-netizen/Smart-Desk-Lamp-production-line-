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
            "Orders are sourced from the production engine; this view does not create demand.",
            parent,
        )
        self.production_summary_label = QLabel("No active production order.")
        self.production_summary_label.setObjectName("section_heading")
        self.content_layout.addWidget(self.production_summary_label)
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
        current_order = snapshot.get("current_order")
        if isinstance(current_order, dict):
            active_stage = next(
                (
                    f"{machine.get('machine_id')} · {machine.get('operation')}"
                    for machine in machines.values()
                    if str(machine.get("state", "")).upper() in {"RUNNING", "PAUSED"}
                    and machine.get("operation")
                ),
                "Waiting for the next operation",
            )
            self.production_summary_label.setText(
                f"CURRENT · {current_order.get('variant', 'Unknown')} · "
                f"Customer order {current_order.get('customer_order_id', '—')} · "
                f"Work order {current_order.get('work_order_id', '—')} · "
                f"{current_order.get('actual_completed_quantity', 0)}/"
                f"{current_order.get('planned_quantity', 0)} packaged · {active_stage}"
            )
        else:
            self.production_summary_label.setText(
                f"CURRENT · {snapshot.get('engine_status', 'Unknown')} · "
                "No active production order"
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
        self.set_table(
            ("Order", "Variant", "Stage", "Requested", "Shipping"),
            rows,
            empty_text="No production orders have been requested.",
        )