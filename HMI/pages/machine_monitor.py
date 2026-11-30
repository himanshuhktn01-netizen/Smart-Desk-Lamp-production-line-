"""Machine monitoring page."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QGridLayout, QLabel, QWidget

from HMI.widgets.machine_card import MachineCard


class MachineMonitorPage(QWidget):
    """Display live engine states and work-in-progress for all stations."""

    machine_action_requested = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_machine_monitoring")
        self.layout = QGridLayout(self)
        self.layout.setContentsMargins(20, 18, 20, 20)
        self.cards: list[MachineCard] = []
        title = QLabel("Machine Monitoring", self)
        title.setObjectName("page_title")
        subtitle = QLabel(
            "Live machine states and work-in-progress from ProductionEngine.", self
        )
        subtitle.setObjectName("page_subtitle")
        self.layout.addWidget(title, 0, 0, 1, 2)
        self.layout.addWidget(subtitle, 1, 0, 1, 2)

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Refresh cards from machine state and job snapshots."""

        machines = [
            machine
            for machine in snapshot.get("machines", [])
            if isinstance(machine, dict)
        ]
        if len(self.cards) != len(machines):
            for card in self.cards:
                self.layout.removeWidget(card)
                card.deleteLater()
            self.cards = []
            for index, machine in enumerate(machines):
                card = MachineCard(machine, self, show_controls=True)
                card.pause_requested.connect(
                    lambda machine_id: self.machine_action_requested.emit(
                        "pause_machine", machine_id
                    )
                )
                card.resume_requested.connect(
                    lambda machine_id: self.machine_action_requested.emit(
                        "resume_machine", machine_id
                    )
                )
                self.cards.append(card)
                self.layout.addWidget(card, index // 2 + 2, index % 2)
            return
        for card, machine in zip(self.cards, machines):
            card.update_machine(machine)