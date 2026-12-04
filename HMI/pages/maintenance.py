"""Integrated CMMS summary and simulated preventive schedule views."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QProgressBar,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from CMMS.scheduling import Weekday
from HMI.pages._base import DataPage


_WEEKDAY_NAMES = tuple(day.name.title() for day in Weekday)


class MaintenancePage(QWidget):
    """Render maintenance data received from the worker-owned CMMS service."""

    action_requested = Signal(str, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("page_maintenance")
        self._plans: list[dict[str, object]] = []
        self._work_orders: dict[str, dict[str, object]] = {}
        self._visible_work_order_ids: list[str] = []
        self._machines_by_id: dict[str, dict[str, object]] = {}
        self._machine_history: list[dict[str, object]] = []
        self._history_request_id = 0
        self._assignment_records: list[dict[str, object]] = []
        self._checklist_records: list[dict[str, object]] = []
        self._part_movement_records: list[dict[str, object]] = []
        self._spare_part_names: dict[str, str] = {}
        self._active_technicians_by_order: dict[str, set[str]] = {}
        self._selected_plan_id: str | None = None
        self._selected_work_order_id: str | None = None
        self._selected_checklist_item_id: str | None = None
        self._selected_part_id: str | None = None
        self._selected_reservation_id: str | None = None
        self._selected_technician_id: str | None = None
        self._selected_assignment: dict[str, object] | None = None
        self._assignments_by_id: dict[str, dict[str, object]] = {}
        self._technicians_by_id: dict[str, dict[str, object]] = {}
        self._checklist_signal_connected = False
        self._parts_signal_connected = False
        self._reservation_signal_connected = False
        self._technician_signal_connected = False
        self._assignment_signal_connected = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 20)
        layout.setSpacing(12)
        title = QLabel("Maintenance / CMMS", self)
        title.setObjectName("page_title")
        subtitle = QLabel(
            "Preventive schedules use persisted production simulation time. "
            "A machine interlock is requested explicitly; its current operation "
            "finishes before only that machine enters Maintenance.",
            self,
        )
        subtitle.setObjectName("page_subtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(title)

        self.summary_page = DataPage(
            "Maintenance Summary",
            "Upcoming, due, and overdue are derived from the simulated factory calendar.",
            self,
        )
        self.summary_page.set_table(
            ("Upcoming", "Due", "Overdue", "In progress", "Completed"),
            ((0, 0, 0, 0, 0),),
        )
        layout.addWidget(self.summary_page)
        layout.addWidget(subtitle)

        self.tabs = QTabWidget(self)
        self.dashboard_page = self._build_dashboard_page()
        self.tabs.addTab(self.dashboard_page, "Dashboard")
        self.machines_page = DataPage(
            "Machine-wise Maintenance Summary",
            "Live machine state is read from the existing production engine.",
            self.tabs,
        )
        self.tabs.addTab(self.machines_page, "Overview")

        self.schedule_page = QWidget(self.tabs)
        schedule_layout = QVBoxLayout(self.schedule_page)
        self.schedule_controls = self._build_plan_editor()
        schedule_layout.addWidget(self.schedule_controls)
        self.schedules_page = DataPage(
            "Weekly Preventive Schedule",
            "Default maintenance time is 00:00 UTC on the configured factory weekday.",
            self.schedule_page,
        )
        self.schedules_page.set_table(
            ("Machine", "Weekday", "Duration", "Repeat", "Priority", "Enabled"),
            (),
        )
        if self.schedules_page.table is not None:
            self.schedules_page.table.currentCellChanged.connect(self._plan_selected)
        schedule_layout.addWidget(self.schedules_page, 1)
        self.tabs.addTab(self.schedule_page, "Weekly Schedule")

        self.upcoming_page = self._new_order_page(
            "Upcoming Preventive Maintenance",
            "Orders are generated when their simulated scheduled time arrives.",
        )
        self.due_page = self._new_order_page(
            "Due Preventive Maintenance",
            "A work order is due through its planned maintenance window.",
        )
        self.overdue_page = self._new_order_page(
            "Overdue Preventive Maintenance",
            "Open orders past their planned simulated maintenance window.",
        )
        self.in_progress_page = self._new_order_page(
            "Preventive Maintenance In Progress",
            "Work is marked in progress only by an explicit operator action.",
        )
        self.completed_page = self._new_order_page(
            "Completed Preventive Maintenance",
            "Completed work orders remain in the maintenance record history.",
        )
        self.tabs.addTab(self.upcoming_page, "Upcoming")
        self.tabs.addTab(self.due_page, "Due")
        self.tabs.addTab(self.overdue_page, "Overdue")
        self.tabs.addTab(self.in_progress_page, "In Progress")
        self.tabs.addTab(self.completed_page, "Completed")

        self.execution_page = DataPage(
            "Production Maintenance Interlocks",
            "A pending request blocks new dispatches and waits for active operations to finish.",
            self.tabs,
        )
        self.execution_page.set_table(
            (
                "Machine",
                "Production state",
                "Active operation",
                "Work order",
                "Assigned technician",
                "Request status",
                "Maintenance progress",
                "Outstanding fault or restriction",
            ),
            (),
        )
        self.tabs.addTab(self.execution_page, "Execution")

        self.work_orders_page = DataPage(
            "All Maintenance Work Orders",
            "Assign an active technician, then request the machine interlock before starting work.",
            self.tabs,
        )
        self.work_orders_page.set_table(
            (
                "Work order",
                "Machine",
                "Scheduled factory / corrective due UTC",
                "Duration",
                "Priority",
                "Status",
            ),
            (),
        )
        if self.work_orders_page.table is not None:
            self.work_orders_page.table.currentCellChanged.connect(
                self._work_order_selected
            )
        self._add_work_order_filters()
        self._add_work_order_actions(self.work_orders_page)
        self.tabs.addTab(self.work_orders_page, "Work Orders")

        self.breakdowns_page = DataPage(
            "Corrective Maintenance Requests",
            "Corrective request intake is displayed separately from preventive work.",
            self.tabs,
        )
        self.active_breakdowns_page = DataPage(
            "Active Breakdowns",
            "Only faults explicitly classified as maintenance-required create work.",
            self.tabs,
        )
        self.corrective_orders_page = DataPage(
            "Corrective Work Orders",
            "Maintenance work orders linked to classified source faults or manual requests.",
            self.tabs,
        )
        self.technicians_page = DataPage(
            "Technicians",
            "Maintain technician records and assign active technicians to open work orders.",
            self.tabs,
        )
        self.assignments_page = DataPage(
            "Technician Assignments",
            "Current and historical assignments with auditable reassignment records.",
            self.tabs,
        )
        self.reservations_page = DataPage(
            "Spare-Part Reservations",
            "Reserved parts reduce available CMMS stock until consumed or released.",
            self.tabs,
        )
        self.parts_history_page = DataPage(
            "Spare-Part Stock History",
            "All CMMS inventory adjustments and work-order consumption movements.",
            self.tabs,
        )
        self.checklists_page = DataPage(
            "Maintenance Checklists",
            "Required checklist items must be completed before a work order can close.",
            self.tabs,
        )
        self.parts_page = DataPage(
            "CMMS Spare Parts",
            "Independent maintenance stock, reservations and consumption history.",
            self.tabs,
        )
        self.history_page = DataPage(
            "Machine Maintenance History",
            "Machine-wise work orders, requests, execution, checklist, parts and append-only audit history.",
            self.tabs,
        )
        self._add_corrective_order_form()
        self._add_technician_controls()
        self._add_checklist_controls()
        self._add_parts_controls()
        self._add_history_filters()
        self.reports_page = self._build_reports_page()
        self.tabs.addTab(self.active_breakdowns_page, "Active Breakdowns")
        self.tabs.addTab(self.breakdowns_page, "Breakdowns")
        self.tabs.addTab(self.corrective_orders_page, "Corrective Work")
        self.tabs.addTab(self.technicians_page, "Technicians")
        self.tabs.addTab(self.assignments_page, "Assignments")
        self.tabs.addTab(self.checklists_page, "Checklists")
        self.tabs.addTab(self.parts_page, "Spare Parts")
        self.tabs.addTab(self.reservations_page, "Part Reservations")
        self.tabs.addTab(self.parts_history_page, "Part History")
        self.tabs.addTab(self.history_page, "History")
        self.tabs.addTab(self.reports_page, "Reports")
        layout.addWidget(self.tabs, 1)

    def _build_dashboard_page(self) -> QWidget:
        page = QWidget(self.tabs)
        layout = QVBoxLayout(page)
        heading = QLabel("Maintenance Dashboard", page)
        heading.setObjectName("page_title")
        layout.addWidget(heading)
        self.dashboard_subtitle = QLabel(
            "KPIs and analytics are derived from persisted CMMS records.",
            page,
        )
        self.dashboard_subtitle.setObjectName("page_subtitle")
        self.dashboard_subtitle.setWordWrap(True)
        layout.addWidget(self.dashboard_subtitle)

        cards = QGridLayout()
        cards.setHorizontalSpacing(10)
        cards.setVerticalSpacing(10)
        self._kpi_values: dict[str, QLabel] = {}
        self._kpi_titles = (
            ("registered_machines", "Registered machines"),
            ("upcoming_preventive", "Upcoming preventive"),
            ("due_maintenance", "Due maintenance"),
            ("overdue_maintenance", "Overdue maintenance"),
            ("active_corrective_maintenance", "Active corrective"),
            ("active_breakdowns", "Active breakdowns"),
            ("machines_under_maintenance", "Under maintenance"),
            ("work_orders_awaiting_machine_release", "Awaiting release"),
            ("completed_maintenance_work_orders", "Completed work orders"),
            ("open_maintenance_work_orders", "Open work orders"),
            ("low_stock_spare_parts", "Low-stock spare parts"),
        )
        for index, (key, title) in enumerate(self._kpi_titles):
            card = QFrame(page)
            card.setObjectName("maintenance_kpi")
            card.setStyleSheet(
                "QFrame#maintenance_kpi { background: #17212b; "
                "border: 1px solid #2d3b47; border-radius: 6px; }"
            )
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(12, 8, 12, 8)
            value = QLabel("—", card)
            value.setStyleSheet(
                "font-size: 22px; font-weight: 700; color: #52d3a2;"
            )
            label = QLabel(title, card)
            label.setObjectName("page_subtitle")
            card_layout.addWidget(value)
            card_layout.addWidget(label)
            cards.addWidget(card, index // 4, index % 4)
            self._kpi_values[key] = value
        layout.addLayout(cards)

        chart_row = QHBoxLayout()
        self.preventive_chart = _MaintenanceBarChart("Preventive workload", page)
        self.breakdown_chart = _MaintenanceBarChart("Breakdowns by machine", page)
        chart_row.addWidget(self.preventive_chart)
        chart_row.addWidget(self.breakdown_chart)
        layout.addLayout(chart_row)

        self.analytics_tabs = QTabWidget(page)
        self.preventive_analytics_page = DataPage(
            "Preventive Maintenance Analytics",
            "Compliance = completed scheduled orders / non-cancelled preventive orders scheduled through current simulated time. Future schedules and cancelled orders are excluded.",
            self.analytics_tabs,
        )
        self.corrective_analytics_page = DataPage(
            "Corrective Maintenance Analytics",
            "MTTR is the mean actual duration for completed corrective work orders with a recorded duration, measured from real UTC timestamps.",
            self.analytics_tabs,
        )
        self.parts_analytics_page = DataPage(
            "Spare Parts Analytics",
            "Consumption is grouped from persisted CONSUMPTION movements; current available stock is on-hand less reserved stock.",
            self.analytics_tabs,
        )
        self.technician_analytics_page = DataPage(
            "Technician Performance",
            "A shared work-order duration is attributed in full to each assigned technician; technician totals can overlap.",
            self.analytics_tabs,
        )
        self.analytics_tabs.addTab(self.preventive_analytics_page, "Preventive")
        self.analytics_tabs.addTab(self.corrective_analytics_page, "Corrective")
        self.analytics_tabs.addTab(self.parts_analytics_page, "Spare Parts")
        self.analytics_tabs.addTab(self.technician_analytics_page, "Technicians")
        layout.addWidget(self.analytics_tabs, 1)

        self.notifications_page = DataPage(
            "Maintenance Notifications",
            "Notifications are a stable, read-only view of persisted maintenance state; refreshes do not create duplicate events.",
            page,
        )
        layout.addWidget(self.notifications_page, 1)
        return page

    def _add_work_order_filters(self) -> None:
        controls = QWidget(self.work_orders_page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.work_order_search = QLineEdit(controls)
        self.work_order_search.setPlaceholderText("Search work-order ID or machine")
        self.work_order_type_filter = QComboBox(controls)
        self.work_order_type_filter.addItems(("All types", "PREVENTIVE", "CORRECTIVE"))
        self.work_order_priority_filter = QComboBox(controls)
        self.work_order_priority_filter.addItems(
            ("All priorities", "LOW", "NORMAL", "HIGH", "URGENT")
        )
        self.work_order_status_filter = QComboBox(controls)
        self.work_order_status_filter.addItems(
            ("All statuses", "OPEN", "IN_PROGRESS", "ON_HOLD", "COMPLETED", "CANCELLED")
        )
        self.work_order_sort = QComboBox(controls)
        self.work_order_sort.addItems(
            ("Scheduled date", "Creation date", "Priority")
        )
        apply_button = QPushButton("Apply filters", controls)
        apply_button.clicked.connect(self._apply_work_order_filters)
        row.addWidget(self.work_order_search, 2)
        row.addWidget(self.work_order_type_filter)
        row.addWidget(self.work_order_priority_filter)
        row.addWidget(self.work_order_status_filter)
        row.addWidget(self.work_order_sort)
        row.addWidget(apply_button)
        self.work_orders_page.content_layout.insertWidget(2, controls)

    def _add_history_filters(self) -> None:
        controls = QWidget(self.history_page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.history_machine_filter = QComboBox(controls)
        self.history_machine_filter.addItem("All machines", "")
        self.history_type_filter = QComboBox(controls)
        self.history_type_filter.addItems(("All types", "PREVENTIVE", "CORRECTIVE"))
        self.history_status_filter = QComboBox(controls)
        self.history_status_filter.addItems(
            (
                "All statuses",
                "OPEN",
                "IN_PROGRESS",
                "ON_HOLD",
                "COMPLETED",
                "CANCELLED",
                "UNDER_REVIEW",
                "REQUESTED",
                "WAITING_FOR_OPERATION",
                "READY_FOR_MAINTENANCE",
                "BLOCKED_BY_FAULT",
                "IN_MAINTENANCE",
                "COMPLETED_AWAITING_RELEASE",
                "RELEASED",
            )
        )
        self.history_start_date = QLineEdit(controls)
        self.history_start_date.setPlaceholderText("From date (YYYY-MM-DD)")
        self.history_end_date = QLineEdit(controls)
        self.history_end_date.setPlaceholderText("To date (YYYY-MM-DD)")
        load_button = QPushButton("Load history", controls)
        load_button.clicked.connect(self._request_machine_history)
        for widget in (
            self.history_machine_filter,
            self.history_type_filter,
            self.history_status_filter,
            self.history_start_date,
            self.history_end_date,
            load_button,
        ):
            row.addWidget(widget)
        self.history_page.content_layout.insertWidget(2, controls)

    def _build_reports_page(self) -> DataPage:
        page = DataPage(
            "Maintenance Reports",
            "Reports use persisted CMMS records. CSV and PDF generation run in a background worker; no credentials or production-database records are included.",
            self.tabs,
        )
        controls = QWidget(page)
        grid = QGridLayout(controls)
        grid.setContentsMargins(0, 0, 0, 0)
        self.report_type_filter = QComboBox(controls)
        self.report_type_filter.addItem("Maintenance Summary Report", "summary")
        self.report_type_filter.addItem("Preventive Maintenance Report", "preventive")
        self.report_type_filter.addItem(
            "Corrective Maintenance and Breakdown Report", "corrective"
        )
        self.report_type_filter.addItem(
            "Machine Maintenance History Report", "machine_history"
        )
        self.report_type_filter.addItem(
            "Technician Workload and Activity Report", "technicians"
        )
        self.report_type_filter.addItem(
            "Spare Parts Consumption and Low-Stock Report", "spare_parts"
        )
        self.report_type_filter.addItem(
            "Maintenance Work Order Detail Report", "work_order_detail"
        )
        self.report_machine_filter = QComboBox(controls)
        self.report_machine_filter.addItem("All machines", "")
        self.report_work_order_filter = QLineEdit(controls)
        self.report_work_order_filter.setPlaceholderText("Optional work-order ID")
        self.report_start_date = QLineEdit(controls)
        self.report_start_date.setPlaceholderText("From date (YYYY-MM-DD)")
        self.report_end_date = QLineEdit(controls)
        self.report_end_date.setPlaceholderText("To date (YYYY-MM-DD)")
        csv_button = QPushButton("Export CSV", controls)
        pdf_button = QPushButton("Export PDF", controls)
        csv_button.clicked.connect(lambda: self._choose_report_destination("csv"))
        pdf_button.clicked.connect(lambda: self._choose_report_destination("pdf"))
        for column, widget in enumerate(
            (
                self.report_type_filter,
                self.report_machine_filter,
                self.report_work_order_filter,
                self.report_start_date,
                self.report_end_date,
                csv_button,
                pdf_button,
            )
        ):
            grid.addWidget(widget, 0, column)
        page.content_layout.addWidget(controls)
        page.content_layout.addWidget(
            QLabel(
                "Date-range interpretation is shown in each report. Preventive scheduled dates use simulated factory time; maintenance activity and corrective records use UTC. Current spare stock is an as-of-generation value.",
                page,
            )
        )
        return page

    def _choose_report_destination(self, extension: str) -> None:
        report_type = str(self.report_type_filter.currentData())
        file_filter = "CSV files (*.csv)" if extension == "csv" else "PDF files (*.pdf)"
        destination, _ = QFileDialog.getSaveFileName(
            self,
            "Export maintenance report",
            f"{report_type}.{extension}",
            file_filter,
        )
        if not destination:
            return
        if not destination.lower().endswith(f".{extension}"):
            destination = f"{destination}.{extension}"
        self.action_requested.emit(
            "export_maintenance_report",
            (
                report_type,
                destination,
                self.report_start_date.text().strip(),
                self.report_end_date.text().strip(),
                str(self.report_machine_filter.currentData() or ""),
                self.report_work_order_filter.text().strip(),
            ),
        )

    def _request_machine_history(self) -> None:
        self._history_request_id += 1
        self.action_requested.emit(
            "load_machine_history",
            (
                {
                    "request_id": self._history_request_id,
                    "machine_id": str(self.history_machine_filter.currentData() or ""),
                    "work_type": (
                        ""
                        if self.history_type_filter.currentIndex() == 0
                        else self.history_type_filter.currentText()
                    ),
                    "status": (
                        ""
                        if self.history_status_filter.currentIndex() == 0
                        else self.history_status_filter.currentText()
                    ),
                    "start_date": self.history_start_date.text().strip(),
                    "end_date": self.history_end_date.text().strip(),
                },
            ),
        )

    def update_machine_history(self, rows: object) -> None:
        if isinstance(rows, dict) and "rows" in rows:
            if rows.get("request_id") != self._history_request_id:
                return
            rows = rows["rows"]
        self._machine_history = (
            [row for row in rows if isinstance(row, dict)]
            if isinstance(rows, (tuple, list))
            else []
        )
        self.history_page.set_table(
            (
                "Event",
                "Work order / Request",
                "Machine",
                "Type",
                "Status",
                "Fault / event ID",
                "Timestamp UTC",
                "Scheduled factory time",
                "Maintenance request timeline",
                "Technician(s)",
                "Checklist",
                "Spare parts",
                "Actual minutes",
                "Notes / Sign-off",
                "Downtime",
            ),
            (
                (
                    item.get("event_type"),
                    item.get("work_order_id") or item.get("request_id"),
                    f"{item.get('machine_id', '')} · {item.get('machine_name', '')}",
                    item.get("work_type"),
                    item.get("status"),
                    item.get("fault_reference"),
                    item.get("timestamp_utc"),
                    item.get("scheduled_factory_time"),
                    item.get("maintenance_request_timeline"),
                    item.get("technicians"),
                    item.get("checklist_detail") or item.get("checklist_results"),
                    item.get("spare_parts_consumed"),
                    item.get("actual_duration_minutes"),
                    (
                        item.get("action")
                        or item.get("maintenance_notes")
                        or item.get("completion_summary")
                        or item.get("inspection_findings")
                        or item.get("actor_id")
                    ),
                    item.get("maintenance_downtime", "Not recorded"),
                )
                for item in self._machine_history
            ),
            empty_text="No maintenance history matches the selected filters.",
        )

    def _add_corrective_order_form(self) -> None:
        controls = QWidget(self.corrective_orders_page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.corrective_machine_combo = QComboBox(controls)
        self.corrective_summary_edit = QLineEdit(controls)
        self.corrective_summary_edit.setPlaceholderText("Breakdown summary")
        self.corrective_priority_combo = QComboBox(controls)
        self.corrective_priority_combo.addItems(("LOW", "NORMAL", "HIGH", "URGENT"))
        self.corrective_duration_spin = QSpinBox(controls)
        self.corrective_duration_spin.setRange(1, 1440)
        self.corrective_duration_spin.setSuffix(" min")
        create_button = QPushButton("Create Corrective Order", controls)
        create_button.clicked.connect(self._create_corrective_order)
        for widget in (
            self.corrective_machine_combo,
            self.corrective_summary_edit,
            self.corrective_priority_combo,
            self.corrective_duration_spin,
            create_button,
        ):
            row.addWidget(widget)
        self.corrective_orders_page.content_layout.insertWidget(2, controls)

    def _add_technician_controls(self) -> None:
        controls = QWidget(self.technicians_page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.technician_id_edit = QLineEdit(controls)
        self.technician_id_edit.setPlaceholderText("Technician ID")
        self.technician_name_edit = QLineEdit(controls)
        self.technician_name_edit.setPlaceholderText("Name")
        self.technician_role_edit = QLineEdit(controls)
        self.technician_role_edit.setPlaceholderText("Specialization")
        self.technician_skills_edit = QLineEdit(controls)
        self.technician_skills_edit.setPlaceholderText("Skills, comma separated")
        self.technician_status_combo = QComboBox(controls)
        self.technician_status_combo.addItems(("ACTIVE", "INACTIVE"))
        self.technician_availability_combo = QComboBox(controls)
        self.technician_availability_combo.addItems(
            ("AVAILABLE", "BUSY", "UNAVAILABLE")
        )
        create_button = QPushButton("Add Technician", controls)
        create_button.clicked.connect(self._create_technician)
        update_button = QPushButton("Update Selected", controls)
        update_button.clicked.connect(self._update_technician)
        for widget in (
            self.technician_id_edit,
            self.technician_name_edit,
            self.technician_role_edit,
            self.technician_skills_edit,
            self.technician_status_combo,
            self.technician_availability_combo,
            create_button,
            update_button,
        ):
            row.addWidget(widget)
        self.technicians_page.content_layout.insertWidget(2, controls)
        assignment_controls = QWidget(self.technicians_page)
        assignment_row = QHBoxLayout(assignment_controls)
        assignment_row.setContentsMargins(0, 0, 0, 0)
        self.assignment_order_combo = QComboBox(assignment_controls)
        self.assignment_technician_combo = QComboBox(assignment_controls)
        assign_button = QPushButton("Assign Technician", assignment_controls)
        assign_button.clicked.connect(self._assign_technician)
        self.reassign_button = QPushButton("Reassign Selected", assignment_controls)
        self.reassign_button.clicked.connect(self._reassign_technician)
        assignment_row.addWidget(self.assignment_order_combo)
        assignment_row.addWidget(self.assignment_technician_combo)
        assignment_row.addWidget(assign_button)
        assignment_row.addWidget(self.reassign_button)
        self.technicians_page.content_layout.insertWidget(3, assignment_controls)

    def _add_checklist_controls(self) -> None:
        controls = QWidget(self.checklists_page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.checklist_notes_edit = QLineEdit(controls)
        self.checklist_notes_edit.setPlaceholderText("Inspection notes")
        self.checklist_action_edit = QLineEdit(controls)
        self.checklist_action_edit.setPlaceholderText("Corrective action if failed")
        completed_button = QPushButton("Mark Complete", controls)
        failed_button = QPushButton("Mark Failed", controls)
        completed_button.clicked.connect(
            lambda: self._record_checklist_result("COMPLETED")
        )
        failed_button.clicked.connect(
            lambda: self._record_checklist_result("FAILED")
        )
        for widget in (
            self.checklist_notes_edit,
            self.checklist_action_edit,
            completed_button,
            failed_button,
        ):
            row.addWidget(widget)
        self.checklists_page.content_layout.insertWidget(2, controls)
        if self.checklists_page.table is not None:
            self.checklists_page.table.currentCellChanged.connect(
                self._checklist_selected
            )

    def _add_parts_controls(self) -> None:
        controls = QWidget(self.parts_page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.part_id_edit = QLineEdit(controls)
        self.part_id_edit.setPlaceholderText("Part ID")
        self.part_name_edit = QLineEdit(controls)
        self.part_name_edit.setPlaceholderText("Part name")
        self.part_stock_spin = QSpinBox(controls)
        self.part_stock_spin.setRange(0, 1000000)
        self.part_stock_spin.setPrefix("Stock ")
        self.part_minimum_spin = QSpinBox(controls)
        self.part_minimum_spin.setRange(0, 1000000)
        self.part_minimum_spin.setPrefix("Minimum ")
        add_button = QPushButton("Add Part", controls)
        add_button.clicked.connect(self._create_spare_part)
        self.part_adjust_spin = QSpinBox(controls)
        self.part_adjust_spin.setRange(-1000000, 1000000)
        self.part_adjust_spin.setPrefix("Adjust ")
        adjust_button = QPushButton("Adjust Stock", controls)
        adjust_button.clicked.connect(self._adjust_spare_part)
        for widget in (
            self.part_id_edit,
            self.part_name_edit,
            self.part_stock_spin,
            self.part_minimum_spin,
            add_button,
            self.part_adjust_spin,
            adjust_button,
        ):
            row.addWidget(widget)
        self.parts_page.content_layout.insertWidget(2, controls)
        reservation_controls = QWidget(self.reservations_page)
        reservation_row = QHBoxLayout(reservation_controls)
        reservation_row.setContentsMargins(0, 0, 0, 0)
        self.reservation_order_combo = QComboBox(reservation_controls)
        self.reservation_part_combo = QComboBox(reservation_controls)
        self.reservation_quantity_spin = QSpinBox(reservation_controls)
        self.reservation_quantity_spin.setRange(1, 1000000)
        reserve_button = QPushButton("Reserve Part", reservation_controls)
        reserve_button.clicked.connect(self._reserve_part)
        self.consume_reservation_button = QPushButton(
            "Consume Selected Reservation", reservation_controls
        )
        self.consume_reservation_button.clicked.connect(self._consume_reservation)
        reservation_row.addWidget(self.reservation_order_combo)
        reservation_row.addWidget(self.reservation_part_combo)
        reservation_row.addWidget(self.reservation_quantity_spin)
        reservation_row.addWidget(reserve_button)
        reservation_row.addWidget(self.consume_reservation_button)
        self.reservations_page.content_layout.insertWidget(2, reservation_controls)

    def _assign_technician(self) -> None:
        work_order_id = self.assignment_order_combo.currentData()
        technician_id = self.assignment_technician_combo.currentData()
        if work_order_id is None or technician_id is None:
            return
        self.action_requested.emit(
            "assign_technician",
            (str(work_order_id), str(technician_id), "operator"),
        )

    def _reassign_technician(self) -> None:
        assignment = self._selected_assignment
        next_technician_id = self.assignment_technician_combo.currentData()
        if (
            assignment is None
            or assignment.get("unassigned_at") is not None
            or next_technician_id is None
        ):
            return
        self.action_requested.emit(
            "reassign_technician",
            (
                str(assignment["work_order_id"]),
                str(assignment["technician_id"]),
                str(next_technician_id),
                "operator",
            ),
        )

    def _reserve_part(self) -> None:
        work_order_id = self.reservation_order_combo.currentData()
        part_id = self.reservation_part_combo.currentData()
        if work_order_id is None or part_id is None:
            return
        self.action_requested.emit(
            "reserve_spare_part",
            (
                str(work_order_id),
                str(part_id),
                self.reservation_quantity_spin.value(),
                "operator",
            ),
        )

    def _consume_reservation(self) -> None:
        if self._selected_reservation_id is None:
            return
        self.action_requested.emit(
            "consume_spare_part",
            (self._selected_reservation_id, "operator", ""),
        )

    def _create_corrective_order(self) -> None:
        machine_id = self.corrective_machine_combo.currentData()
        summary = self.corrective_summary_edit.text().strip()
        if machine_id is None or not summary:
            return
        self.action_requested.emit(
            "create_corrective_work_order",
            (
                str(machine_id),
                summary,
                summary,
                self.corrective_priority_combo.currentText(),
                None,
                self.corrective_duration_spin.value(),
                "",
                "operator",
            ),
        )
        self.corrective_summary_edit.clear()

    def _create_technician(self) -> None:
        name = self.technician_name_edit.text().strip()
        if not name:
            return
        skills = tuple(
            item.strip()
            for item in self.technician_skills_edit.text().split(",")
            if item.strip()
        )
        self.action_requested.emit(
            "create_technician",
            (
                self.technician_id_edit.text().strip() or None,
                name,
                self.technician_role_edit.text().strip(),
                None,
                None,
                skills,
                "operator",
            ),
        )
        self.technician_id_edit.clear()
        self.technician_name_edit.clear()
        self.technician_role_edit.clear()
        self.technician_skills_edit.clear()

    def _update_technician(self) -> None:
        technician_id = self._selected_technician_id
        name = self.technician_name_edit.text().strip()
        if technician_id is None or not name:
            return
        skills = tuple(
            item.strip()
            for item in self.technician_skills_edit.text().split(",")
            if item.strip()
        )
        self.action_requested.emit(
            "update_technician",
            (
                technician_id,
                name,
                self.technician_role_edit.text().strip(),
                None,
                None,
                skills,
                self.technician_status_combo.currentText(),
                self.technician_availability_combo.currentText(),
                "operator",
            ),
        )

    def _technician_selected(self, row: int, _column: int) -> None:
        table = self.technicians_page.table
        if table is None or row < 0 or table.item(row, 0) is None:
            self._selected_technician_id = None
            return
        self._selected_technician_id = table.item(row, 0).data(
            Qt.ItemDataRole.UserRole
        )
        technician = self._technicians_by_id.get(str(self._selected_technician_id))
        if technician is None:
            return
        self.technician_name_edit.setText(str(technician.get("name", "")))
        self.technician_role_edit.setText(str(technician.get("role", "")))
        skills = technician.get("skills", [])
        self.technician_skills_edit.setText(
            ", ".join(str(skill) for skill in skills)
            if isinstance(skills, list)
            else ""
        )
        self.technician_status_combo.setCurrentText(
            str(technician.get("status", "ACTIVE"))
        )
        self.technician_availability_combo.setCurrentText(
            str(technician.get("availability", "AVAILABLE"))
        )

    def _assignment_selected(self, row: int, _column: int) -> None:
        table = self.assignments_page.table
        if table is None or row < 0 or table.item(row, 0) is None:
            self._selected_assignment = None
            return
        assignment_id = table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        self._selected_assignment = self._assignments_by_id.get(str(assignment_id))

    def _checklist_selected(self, row: int, _column: int) -> None:
        table = self.checklists_page.table
        if table is None or row < 0 or table.item(row, 0) is None:
            self._selected_checklist_item_id = None
            return
        self._selected_checklist_item_id = table.item(row, 0).data(
            Qt.ItemDataRole.UserRole
        )

    def _record_checklist_result(self, result: str) -> None:
        if self._selected_checklist_item_id is None:
            return
        self.action_requested.emit(
            "record_checklist_result",
            (
                self._selected_checklist_item_id,
                result,
                self.checklist_notes_edit.text(),
                self.checklist_action_edit.text(),
                "operator",
            ),
        )

    def _part_selected(self, row: int, _column: int) -> None:
        table = self.parts_page.table
        if table is None or row < 0 or table.item(row, 0) is None:
            self._selected_part_id = None
            return
        self._selected_part_id = table.item(row, 0).data(Qt.ItemDataRole.UserRole)

    def _reservation_selected(self, row: int, _column: int) -> None:
        table = self.reservations_page.table
        if table is None or row < 0 or table.item(row, 0) is None:
            self._selected_reservation_id = None
            return
        self._selected_reservation_id = table.item(row, 0).data(
            Qt.ItemDataRole.UserRole
        )

    def _create_spare_part(self) -> None:
        part_id = self.part_id_edit.text().strip()
        name = self.part_name_edit.text().strip()
        if not part_id or not name:
            return
        self.action_requested.emit(
            "create_spare_part",
            (
                part_id,
                name,
                "",
                self.part_stock_spin.value(),
                self.part_minimum_spin.value(),
                (),
                "operator",
            ),
        )
        self.part_id_edit.clear()
        self.part_name_edit.clear()

    def _adjust_spare_part(self) -> None:
        if self._selected_part_id is None or self.part_adjust_spin.value() == 0:
            return
        self.action_requested.emit(
            "adjust_spare_part_stock",
            (self._selected_part_id, self.part_adjust_spin.value(), "operator", ""),
        )
        self.part_adjust_spin.setValue(0)

    def _build_plan_editor(self) -> QGroupBox:
        group = QGroupBox("Configure selected preventive plan", self)
        layout = QFormLayout(group)
        self.weekday_combo = QComboBox(group)
        self.weekday_combo.addItems(_WEEKDAY_NAMES)
        self.duration_spin = QSpinBox(group)
        self.duration_spin.setRange(1, 1440)
        self.duration_spin.setSuffix(" min")
        self.interval_spin = QSpinBox(group)
        self.interval_spin.setRange(7, 3650)
        self.interval_spin.setSingleStep(7)
        self.interval_spin.setSuffix(" days")
        self.instructions_edit = QLineEdit(group)
        self.enabled_check = QCheckBox("Enabled", group)
        self.save_plan_button = QPushButton("Save Plan", group)
        self.save_plan_button.setObjectName("primary")
        self.save_plan_button.clicked.connect(self._save_plan)
        layout.addRow("Weekday", self.weekday_combo)
        layout.addRow("Planned duration", self.duration_spin)
        layout.addRow("Recurrence interval", self.interval_spin)
        layout.addRow("Instructions", self.instructions_edit)
        layout.addRow(self.enabled_check)
        layout.addRow(self.save_plan_button)
        self._set_editor_enabled(False)
        return group

    def _new_order_page(self, title: str, subtitle: str) -> DataPage:
        page = DataPage(title, subtitle, self.tabs)
        page.set_table(
            (
                "Work order",
                "Machine",
                "Scheduled factory time",
                "Duration",
                "Priority",
                "Status",
            ),
            (),
        )
        return page

    def _add_work_order_actions(self, page: DataPage) -> None:
        controls = QWidget(page)
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.request_maintenance_button = QPushButton("Request Maintenance", controls)
        self.start_work_button = QPushButton("Start Maintenance", controls)
        self.waiting_parts_button = QPushButton("Waiting for Parts", controls)
        self.complete_work_button = QPushButton("Complete Maintenance", controls)
        self.release_machine_button = QPushButton("Release Machine", controls)
        self.cancel_work_button = QPushButton("Cancel Work Order", controls)
        self.completion_summary_edit = QLineEdit(controls)
        self.completion_summary_edit.setPlaceholderText("Completion summary")
        self.inspection_findings_edit = QLineEdit(controls)
        self.inspection_findings_edit.setPlaceholderText("Inspection findings")
        self.signoff_technician_combo = QComboBox(controls)
        for button in (
            self.request_maintenance_button,
            self.start_work_button,
            self.waiting_parts_button,
            self.complete_work_button,
            self.release_machine_button,
            self.cancel_work_button,
            self.completion_summary_edit,
            self.inspection_findings_edit,
            self.signoff_technician_combo,
        ):
            row.addWidget(button)
        row.addStretch(1)
        self.request_maintenance_button.clicked.connect(self._request_maintenance)
        self.start_work_button.clicked.connect(self._start_maintenance)
        self.waiting_parts_button.clicked.connect(
            lambda: self._transition_work_order("WAITING_FOR_PARTS")
        )
        self.complete_work_button.clicked.connect(self._complete_maintenance)
        self.release_machine_button.clicked.connect(self._release_machine)
        self.cancel_work_button.clicked.connect(
            lambda: self._transition_work_order("CANCELLED")
        )
        page.content_layout.insertWidget(2, controls)
        self.work_order_detail_label = QLabel(
            "Select a work order to view its technician, execution, checklist, parts and completion details.",
            page,
        )
        self.work_order_detail_label.setObjectName("page_subtitle")
        self.work_order_detail_label.setWordWrap(True)
        page.content_layout.insertWidget(3, self.work_order_detail_label)
        self._update_work_order_buttons(None)

    def _set_editor_enabled(self, enabled: bool) -> None:
        for widget in (
            self.weekday_combo,
            self.duration_spin,
            self.interval_spin,
            self.instructions_edit,
            self.enabled_check,
            self.save_plan_button,
        ):
            widget.setEnabled(enabled)

    def _save_plan(self) -> None:
        if self._selected_plan_id is None:
            return
        self.action_requested.emit(
            "update_preventive_plan",
            (
                self._selected_plan_id,
                "operator",
                self.enabled_check.isChecked(),
                self.weekday_combo.currentIndex(),
                self.duration_spin.value(),
                self.interval_spin.value(),
                self.instructions_edit.text(),
            ),
        )

    def _transition_work_order(self, status: str) -> None:
        if self._selected_work_order_id is None:
            return
        self.action_requested.emit(
            "transition_maintenance_work_order",
            (
                self._selected_work_order_id,
                status,
                "operator",
                self.completion_summary_edit.text(),
                self.inspection_findings_edit.text(),
                self.signoff_technician_combo.currentData(),
            ),
        )

    def _request_maintenance(self) -> None:
        if self._selected_work_order_id is None:
            return
        self.action_requested.emit(
            "request_engine_maintenance",
            (self._selected_work_order_id, "operator"),
        )

    def _start_maintenance(self) -> None:
        if self._selected_work_order_id is None:
            return
        self.action_requested.emit(
            "start_engine_maintenance",
            (self._selected_work_order_id, "operator"),
        )

    def _complete_maintenance(self) -> None:
        if self._selected_work_order_id is None:
            return
        self.action_requested.emit(
            "complete_engine_maintenance",
            (
                self._selected_work_order_id,
                self.completion_summary_edit.text(),
                self.inspection_findings_edit.text(),
                self.signoff_technician_combo.currentData() or "",
                "operator",
            ),
        )

    def _release_machine(self) -> None:
        if self._selected_work_order_id is None:
            return
        self.action_requested.emit(
            "release_engine_maintenance",
            (self._selected_work_order_id, "operator"),
        )

    def _plan_selected(self, row: int, _column: int) -> None:
        if row < 0 or row >= len(self._plans):
            self._selected_plan_id = None
            self._set_editor_enabled(False)
            return
        plan = self._plans[row]
        self._selected_plan_id = str(plan["plan_id"])
        self.weekday_combo.setCurrentIndex(int(plan["schedule_weekday"]))
        self.duration_spin.setValue(int(plan.get("estimated_duration_minutes") or 1))
        self.interval_spin.setValue(int(plan["recurrence_interval_days"]))
        self.instructions_edit.setText(str(plan["instructions"]))
        self.enabled_check.setChecked(bool(plan["enabled"]))
        self._set_editor_enabled(True)

    def _work_order_selected(self, row: int, _column: int) -> None:
        table = self.work_orders_page.table
        if table is None or row < 0:
            self._selected_work_order_id = None
            self._update_work_order_buttons(None)
            self.work_order_detail_label.setText(
                "No work order is selected or matches the current filters."
            )
            return
        item = table.item(row, 0)
        self._selected_work_order_id = (
            None if item is None else item.data(Qt.ItemDataRole.UserRole)
        )
        order = self._work_orders.get(str(self._selected_work_order_id))
        self._update_work_order_buttons(order)
        if order is not None:
            machine = self._machines_by_id.get(str(order.get("machine_id")), {})
            execution = order.get("maintenance_execution")
            execution = execution if isinstance(execution, dict) else {}
            work_order_id = str(order.get("work_order_id"))
            assigned_names = sorted(
                {
                    str(item.get("technician_name", item.get("technician_id", "")))
                    for item in self._assignment_records
                    if item.get("work_order_id") == work_order_id
                    and item.get("unassigned_at") is None
                }
            )
            checklist = [
                item
                for item in self._checklist_records
                if item.get("work_order_id") == work_order_id
            ]
            checklist_complete = sum(
                item.get("result") == "COMPLETED" and bool(item.get("is_required"))
                for item in checklist
            )
            checklist_required = sum(
                bool(item.get("is_required")) for item in checklist
            )
            consumed_parts = [
                f"{self._spare_part_names.get(str(item.get('part_id')), item.get('part_id'))} "
                f"(x{abs(int(item.get('quantity_delta', 0)))})"
                for item in self._part_movement_records
                if item.get("work_order_id") == work_order_id
                and item.get("movement_type") == "CONSUMPTION"
            ]
            self.work_order_detail_label.setText(
                f"{order.get('work_order_id')} · {order.get('machine_id')} "
                f"{order.get('machine_name', '')} · {order.get('work_type')} / "
                f"{order.get('lifecycle_status')} · "
                f"Request: {execution.get('status', 'Not requested')} · "
                f"Production: {machine.get('production_state', 'Unavailable')} · "
                f"Operation: {machine.get('active_operation') or 'None'} · "
                f"Fault restriction: {self._fault_summary(machine.get('outstanding_faults'))} · "
                f"Assigned: {', '.join(assigned_names) or 'None'} · "
                f"Checklist: {checklist_complete}/{checklist_required} required complete · "
                f"Parts consumed: {', '.join(consumed_parts) or 'None'} · "
                f"Completion: {order.get('completion_summary') or 'Not recorded'} · "
                f"Sign-off: {order.get('signoff_technician_id') or 'Not recorded'}"
            )

    def _apply_work_order_filters(self) -> None:
        self._render_work_orders(self._selected_work_order_id)

    def _render_work_orders(self, selected_id: str | None = None) -> None:
        search = self.work_order_search.text().strip().casefold()
        work_type = (
            None
            if self.work_order_type_filter.currentIndex() == 0
            else self.work_order_type_filter.currentText()
        )
        priority = (
            None
            if self.work_order_priority_filter.currentIndex() == 0
            else self.work_order_priority_filter.currentText()
        )
        status = (
            None
            if self.work_order_status_filter.currentIndex() == 0
            else self.work_order_status_filter.currentText()
        )
        orders = [
            order
            for order in self._work_orders.values()
            if (
                not search
                or search in str(order.get("work_order_id", "")).casefold()
                or search in str(order.get("machine_id", "")).casefold()
                or search in str(order.get("machine_name", "")).casefold()
            )
            and (work_type is None or order.get("work_type") == work_type)
            and (priority is None or order.get("priority") == priority)
            and (status is None or order.get("lifecycle_status") == status)
        ]
        if self.work_order_sort.currentText() == "Priority":
            priority_order = {
                "LOW": 0,
                "NORMAL": 1,
                "MEDIUM": 2,
                "HIGH": 3,
                "URGENT": 4,
                "CRITICAL": 5,
            }
            orders.sort(
                key=lambda order: (
                    -priority_order.get(str(order.get("priority")), 0),
                    str(order.get("created_at") or ""),
                )
            )
        elif self.work_order_sort.currentText() == "Creation date":
            orders.sort(
                key=lambda order: str(order.get("created_at") or ""),
                reverse=True,
            )
        else:
            orders.sort(
                key=lambda order: (
                    0 if order.get("work_type") == "PREVENTIVE" else 1,
                    (
                        float(order.get("scheduled_simulation_seconds") or 0)
                        if order.get("work_type") == "PREVENTIVE"
                        else str(order.get("due_at") or "")
                    ),
                )
            )
        self._visible_work_order_ids = [
            str(order["work_order_id"]) for order in orders
        ]
        table = self.work_orders_page.table
        if table is not None:
            table.blockSignals(True)
        self.work_orders_page.set_table(
            (
                "Work order",
                "Machine",
                "Scheduled factory time",
                "Duration",
                "Priority",
                "Status",
            ),
            (
                (
                    order.get("work_order_id"),
                    f"{order.get('machine_id')} · {order.get('machine_name', '')}",
                    self._work_order_due_label(order),
                    (
                        f"{order.get('planned_duration_minutes')} min"
                        if order.get("planned_duration_minutes") is not None
                        else "—"
                    ),
                    order.get("priority"),
                    order.get("lifecycle_status"),
                )
                for order in orders
            ),
            empty_text="No work orders match the selected filters.",
        )
        table = self.work_orders_page.table
        if table is not None:
            for index, order in enumerate(orders):
                item = table.item(index, 0)
                if item is not None:
                    item.setData(
                        Qt.ItemDataRole.UserRole,
                        order["work_order_id"],
                    )
            selected_index = next(
                (
                    index
                    for index, order in enumerate(orders)
                    if order.get("work_order_id") == selected_id
                ),
                -1,
            )
            if selected_index >= 0:
                table.selectRow(selected_index)
            table.blockSignals(False)
            self._work_order_selected(selected_index, 0)

    def _update_work_order_buttons(self, order: dict[str, object] | None) -> None:
        status = "" if order is None else str(order.get("lifecycle_status", ""))
        execution = (
            None
            if order is None
            else order.get("maintenance_execution")
        )
        execution = execution if isinstance(execution, dict) else {}
        execution_status = str(execution.get("status", ""))
        machine = (
            {}
            if order is None
            else self._machines_by_id.get(str(order.get("machine_id")), {})
        )
        active_job = machine.get("active_job")
        active_job = active_job if isinstance(active_job, dict) else {}
        has_running_operation = active_job.get("status") == "RUNNING"
        requestable = (
            status in {"OPEN", "ON_HOLD"}
            and execution_status == ""
            and (
                order is not None
                and (
                    order.get("work_type") == "CORRECTIVE"
                    or order.get("status") in {"DUE", "OVERDUE"}
                )
            )
        )
        self.request_maintenance_button.setEnabled(requestable)
        self.start_work_button.setEnabled(
            status in {"OPEN", "ON_HOLD", "WAITING_FOR_PARTS"}
            and execution_status
            in {"READY_FOR_MAINTENANCE", "BLOCKED_BY_FAULT", "IN_MAINTENANCE"}
            and not has_running_operation
            and order is not None
            and bool(
                self._active_technicians_by_order.get(
                    str(order.get("work_order_id")), set()
                )
            )
        )
        self.waiting_parts_button.setEnabled(status == "IN_PROGRESS")
        self.complete_work_button.setEnabled(
            status == "IN_PROGRESS"
            and execution_status == "IN_MAINTENANCE"
        )
        self.release_machine_button.setEnabled(
            status == "COMPLETED"
            and execution_status == "COMPLETED_AWAITING_RELEASE"
            and not execution.get("blocking_reason")
            and machine.get("production_state") == "Maintenance"
        )
        self.cancel_work_button.setEnabled(
            status in {"OPEN", "ON_HOLD", "WAITING_FOR_PARTS"}
            and execution_status in {"", "CANCELLED", "RELEASED"}
        )

    def update_snapshot(self, snapshot: dict[str, object]) -> None:
        """Refresh schedule and maintenance lists from a worker snapshot."""

        maintenance = snapshot.get("maintenance", {})
        data = maintenance if isinstance(maintenance, dict) else {}
        self._assignment_records = [
            item
            for item in data.get("assignments", [])
            if isinstance(item, dict)
        ] if isinstance(data.get("assignments", []), list) else []
        self._checklist_records = [
            item
            for item in data.get("checklist_items", [])
            if isinstance(item, dict)
        ] if isinstance(data.get("checklist_items", []), list) else []
        self._part_movement_records = [
            item
            for item in data.get("part_movements", [])
            if isinstance(item, dict)
        ] if isinstance(data.get("part_movements", []), list) else []
        self._spare_part_names = {
            str(item.get("part_id")): str(item.get("name", ""))
            for item in data.get("spare_parts", [])
            if isinstance(item, dict)
        } if isinstance(data.get("spare_parts", []), list) else {}
        error = data.get("error")
        summary = data.get("preventive_summary", {})
        summary = summary if isinstance(summary, dict) else {}
        self.summary_page.set_table(
            ("Upcoming", "Due", "Overdue", "In progress", "Completed"),
            ((
                summary.get("upcoming", 0),
                summary.get("due", 0),
                summary.get("overdue", 0),
                summary.get("in_progress", 0),
                summary.get("completed", 0),
            ),),
            empty_text=str(error or "No preventive maintenance summary is available."),
        )
        self.schedules_page.subtitle_label.setText(
            f"Simulated factory time: {data.get('factory_time', 'Unavailable')}. "
            "Default maintenance time is 00:00 UTC."
        )

        plans = data.get("plans", [])
        self._plans = [
            item for item in plans if isinstance(item, dict)
        ] if isinstance(plans, list) else []
        selected_plan_id = self._selected_plan_id
        plan_table = self.schedules_page.table
        if plan_table is not None:
            plan_table.blockSignals(True)
        self.schedules_page.set_table(
            (
                "Plan",
                "Machine",
                "Weekday",
                "Duration",
                "Repeat",
                "Priority",
                "Enabled",
            ),
            (
                (
                    plan.get("plan_id"),
                    f"{plan.get('machine_id')} · {plan.get('machine_name', '')}",
                    _WEEKDAY_NAMES[int(plan["schedule_weekday"])],
                    f"{plan.get('estimated_duration_minutes')} min",
                    f"Every {plan.get('recurrence_interval_days')} days",
                    plan.get("priority"),
                    "Yes" if plan.get("enabled") else "No",
                )
                for plan in self._plans
            ),
            empty_text=str(error or "No preventive maintenance plans are configured."),
        )
        machines = data.get("machines", [])
        machines = machines if isinstance(machines, list) else []
        self._machines_by_id = {
            str(machine["machine_id"]): machine
            for machine in machines
            if isinstance(machine, dict) and machine.get("machine_id") is not None
        }
        selected_history_machine = self.history_machine_filter.currentData()
        selected_report_machine = self.report_machine_filter.currentData()
        self.history_machine_filter.clear()
        self.history_machine_filter.addItem("All machines", "")
        self.report_machine_filter.clear()
        self.report_machine_filter.addItem("All machines", "")
        for machine in machines:
            if not isinstance(machine, dict):
                continue
            machine_id = str(machine.get("machine_id", ""))
            label = f"{machine_id} · {machine.get('name', '')}"
            self.history_machine_filter.addItem(label, machine_id)
            self.report_machine_filter.addItem(label, machine_id)
        if selected_history_machine is not None:
            history_index = self.history_machine_filter.findData(
                selected_history_machine
            )
            if history_index >= 0:
                self.history_machine_filter.setCurrentIndex(history_index)
        if selected_report_machine is not None:
            report_index = self.report_machine_filter.findData(
                selected_report_machine
            )
            if report_index >= 0:
                self.report_machine_filter.setCurrentIndex(report_index)
        self._update_dashboard(data)
        assignments_data = data.get("assignments", [])
        technicians_data = data.get("technicians", [])
        active_technician_ids = {
            str(technician.get("technician_id"))
            for technician in technicians_data
            if isinstance(technician, dict)
            and technician.get("status") == "ACTIVE"
        } if isinstance(technicians_data, list) else set()
        self._active_technicians_by_order = {}
        if isinstance(assignments_data, list):
            for assignment in assignments_data:
                if (
                    isinstance(assignment, dict)
                    and assignment.get("unassigned_at") is None
                    and assignment.get("technician_id") is not None
                    and str(assignment["technician_id"]) in active_technician_ids
                ):
                    self._active_technicians_by_order.setdefault(
                        str(assignment.get("work_order_id")), set()
                    ).add(str(assignment["technician_id"]))
        execution_requests = data.get("maintenance_execution_requests", [])
        execution_requests = (
            execution_requests if isinstance(execution_requests, list) else []
        )
        execution_by_machine = {
            str(request["machine_id"]): request
            for request in execution_requests
            if isinstance(request, dict) and request.get("machine_id") is not None
            and request.get("status") not in {"RELEASED", "CANCELLED"}
        }
        self.machines_page.set_table(
            (
                "Machine ID",
                "Machine name",
                "Production state",
                "Active operation",
                "Maintenance request",
                "Outstanding fault",
                "Plans",
                "Active work orders",
            ),
            (
                (
                    machine.get("machine_id"),
                    machine.get("name"),
                    machine.get("production_state", "Unavailable"),
                    machine.get("active_operation") or "—",
                    (
                        execution_by_machine.get(
                            str(machine.get("machine_id")), {}
                        ).get("status", "—")
                    ),
                    self._fault_summary(machine.get("outstanding_faults")),
                    machine.get("plan_count", 0),
                    machine.get("active_work_order_count", 0),
                )
                for machine in machines
                if isinstance(machine, dict)
            ),
            empty_text=str(error or "No registered machines are available."),
        )
        table = self.schedules_page.table
        if table is not None:
            if selected_plan_id is not None:
                for index, plan in enumerate(self._plans):
                    if plan.get("plan_id") == selected_plan_id:
                        table.selectRow(index)
                        break
            table.blockSignals(False)
        if selected_plan_id is None and self._plans:
            self._plan_selected(0, 0)

        work_orders = data.get("work_orders", [])
        self._work_orders = {
            str(order["work_order_id"]): order
            for order in work_orders
            if isinstance(order, dict) and order.get("work_order_id") is not None
        } if isinstance(work_orders, list) else {}
        all_table = self.work_orders_page.table
        selected_work_order_id = self._selected_work_order_id
        if all_table is not None:
            all_table.blockSignals(True)
        self._render_work_orders(selected_work_order_id)
        work_orders_by_id = self._work_orders
        assignments = data.get("assignments", [])
        active_technicians: dict[str, list[str]] = {}
        if isinstance(assignments, list):
            for assignment in assignments:
                if (
                    isinstance(assignment, dict)
                    and assignment.get("unassigned_at") is None
                ):
                    active_technicians.setdefault(
                        str(assignment.get("work_order_id")), []
                    ).append(str(assignment.get("technician_name", "")))
        self.execution_page.set_table(
            (
                "Machine",
                "Production state",
                "Active operation",
                "Work order",
                "Assigned technician",
                "Request status",
                "Maintenance progress",
                "Outstanding fault or restriction",
            ),
            (
                (
                    f"{request.get('machine_id')} · "
                    f"{self._machines_by_id.get(str(request.get('machine_id')), {}).get('name', '')}",
                    self._machines_by_id.get(
                        str(request.get("machine_id")), {}
                    ).get("production_state", "Unavailable"),
                    self._machines_by_id.get(
                        str(request.get("machine_id")), {}
                    ).get("active_operation") or "—",
                    request.get("work_order_id"),
                    ", ".join(
                        active_technicians.get(str(request.get("work_order_id")), [])
                    ) or "—",
                    self._execution_status_label(str(request.get("status", ""))),
                    self._maintenance_progress(
                        work_orders_by_id.get(str(request.get("work_order_id")))
                    ),
                    str(request.get("blocking_reason") or self._fault_summary(
                        self._machines_by_id.get(
                            str(request.get("machine_id")), {}
                        ).get("outstanding_faults")
                    )),
                )
                for request in execution_requests
                if isinstance(request, dict)
            ),
            empty_text="No maintenance execution requests are active or recorded.",
        )
        upcoming_schedules = data.get("upcoming_schedules", [])
        upcoming_schedules = (
            upcoming_schedules if isinstance(upcoming_schedules, list) else []
        )
        self.upcoming_page.set_table(
            (
                "Plan",
                "Machine",
                "Scheduled factory time",
                "Duration",
                "Priority",
            ),
            (
                (
                    occurrence.get("plan_id"),
                    f"{occurrence.get('machine_id')} · {occurrence.get('machine_name', '')}",
                    occurrence.get("due_at"),
                    f"{occurrence.get('planned_duration_minutes')} min",
                    occurrence.get("priority"),
                )
                for occurrence in upcoming_schedules
                if isinstance(occurrence, dict)
            ),
            empty_text="No upcoming enabled preventive schedules.",
        )
        self._update_order_category(self.due_page, "DUE")
        self._update_order_category(self.overdue_page, "OVERDUE")
        self._update_order_category(self.in_progress_page, "IN_PROGRESS")
        self._update_order_category(self.completed_page, "COMPLETED")

        machines = data.get("machines", [])
        machines = machines if isinstance(machines, list) else []
        self.corrective_machine_combo.clear()
        for machine in machines:
            if isinstance(machine, dict):
                self.corrective_machine_combo.addItem(
                    str(machine.get("machine_id")),
                    machine.get("machine_id"),
                )

        corrective_orders = data.get("corrective_work_orders", [])
        corrective_orders = (
            corrective_orders if isinstance(corrective_orders, list) else []
        )
        self.corrective_orders_page.set_table(
            (
                "Work order",
                "Machine",
                "Source fault",
                "Source event",
                "Priority",
                "Status",
                "Duration",
            ),
            (
                (
                    order.get("work_order_id"),
                    f"{order.get('machine_id')} · {order.get('machine_name', '')}",
                    order.get("source_fault_id") or "Manual",
                    order.get("source_event_id") or "—",
                    order.get("priority"),
                    order.get("status"),
                    (
                        f"{order.get('planned_duration_minutes')} min"
                        if order.get("planned_duration_minutes") is not None
                        else "—"
                    ),
                )
                for order in corrective_orders
                if isinstance(order, dict)
            ),
            empty_text="No corrective work orders have been recorded.",
        )
        active_breakdowns = data.get("active_breakdowns", [])
        active_breakdowns = (
            active_breakdowns if isinstance(active_breakdowns, list) else []
        )
        self.active_breakdowns_page.set_table(
            ("Work order", "Machine", "Fault", "Summary", "Priority", "Status"),
            (
                (
                    item.get("work_order", {}).get("work_order_id"),
                    item.get("work_order", {}).get("machine_id"),
                    item.get("request", {}).get("source_fault_id") or "Manual",
                    item.get("request", {}).get("summary"),
                    item.get("request", {}).get("priority"),
                    item.get("work_order", {}).get("status"),
                )
                for item in active_breakdowns
                if isinstance(item, dict)
                and isinstance(item.get("work_order"), dict)
                and isinstance(item.get("request"), dict)
            ),
            empty_text="No active corrective breakdown work orders.",
        )

        requests = data.get("requests", [])
        requests = requests if isinstance(requests, list) else []
        self.breakdowns_page.set_table(
            ("Request", "Machine", "Summary", "Priority", "Status", "Reported"),
            (
                (
                    request.get("request_id"),
                    request.get("machine_id"),
                    request.get("summary"),
                    request.get("priority"),
                    request.get("status"),
                    request.get("created_at"),
                )
                for request in requests
                if isinstance(request, dict)
            ),
            empty_text="No corrective maintenance requests have been recorded.",
        )
        technicians = data.get("technicians", [])
        technicians = technicians if isinstance(technicians, list) else []
        self._technicians_by_id = {
            str(technician["technician_id"]): technician
            for technician in technicians
            if isinstance(technician, dict)
            and technician.get("technician_id") is not None
        }
        technician_table = self.technicians_page.set_table(
            ("Technician", "Name", "Specialization", "Skills", "Availability", "Status"),
            (
                (
                    technician.get("technician_id"),
                    technician.get("name"),
                    technician.get("role"),
                    ", ".join(technician.get("skills", [])),
                    technician.get("availability"),
                    technician.get("status"),
                )
                for technician in technicians
                if isinstance(technician, dict)
            ),
            empty_text="No technicians have been registered.",
        )
        for index, technician in enumerate(technicians):
            if isinstance(technician, dict) and technician_table.item(index, 0) is not None:
                technician_table.item(index, 0).setData(
                    Qt.ItemDataRole.UserRole,
                    technician.get("technician_id"),
                )
        if not self._technician_signal_connected:
            technician_table.currentCellChanged.connect(self._technician_selected)
            self._technician_signal_connected = True
        assignments = data.get("assignments", [])
        assignments = assignments if isinstance(assignments, list) else []
        self._assignments_by_id = {
            str(assignment["assignment_id"]): assignment
            for assignment in assignments
            if isinstance(assignment, dict)
            and assignment.get("assignment_id") is not None
        }
        assignment_table = self.assignments_page.set_table(
            (
                "Assignment",
                "Work order",
                "Technician",
                "Assigned by",
                "Assigned at",
                "Unassigned at",
            ),
            (
                (
                    assignment.get("assignment_id"),
                    assignment.get("work_order_id"),
                    f"{assignment.get('technician_id')} · {assignment.get('technician_name', '')}",
                    assignment.get("assigned_by"),
                    assignment.get("assigned_at"),
                    assignment.get("unassigned_at") or "Active",
                )
                for assignment in assignments
                if isinstance(assignment, dict)
            ),
            empty_text="No technician assignments have been recorded.",
        )
        for index, assignment in enumerate(assignments):
            if (
                isinstance(assignment, dict)
                and assignment_table.item(index, 0) is not None
            ):
                assignment_table.item(index, 0).setData(
                    Qt.ItemDataRole.UserRole,
                    assignment.get("assignment_id"),
                )
        if not self._assignment_signal_connected:
            assignment_table.currentCellChanged.connect(self._assignment_selected)
            self._assignment_signal_connected = True
        self.assignment_order_combo.clear()
        self.reservation_order_combo.clear()
        for order in self._work_orders.values():
            if order.get("lifecycle_status") in {"COMPLETED", "CANCELLED"}:
                continue
            label = f"{order.get('work_order_id')} · {order.get('machine_id')}"
            self.assignment_order_combo.addItem(label, order.get("work_order_id"))
            self.reservation_order_combo.addItem(label, order.get("work_order_id"))
        self.assignment_technician_combo.clear()
        for technician in technicians:
            if isinstance(technician, dict) and technician.get("status") == "ACTIVE":
                self.assignment_technician_combo.addItem(
                    f"{technician.get('technician_id')} · {technician.get('name')}",
                    technician.get("technician_id"),
                )
        self.signoff_technician_combo.clear()
        for technician in technicians:
            if isinstance(technician, dict) and technician.get("status") == "ACTIVE":
                self.signoff_technician_combo.addItem(
                    f"{technician.get('technician_id')} · {technician.get('name')}",
                    technician.get("technician_id"),
                )

        checklist_items = data.get("checklist_items", [])
        checklist_items = checklist_items if isinstance(checklist_items, list) else []
        checklist_table = self.checklists_page.set_table(
            (
                "Checklist item",
                "Work order",
                "Description",
                "Required",
                "Result",
                "Notes",
                "Corrective action",
            ),
            (
                (
                    item.get("checklist_item_id"),
                    item.get("work_order_id"),
                    item.get("description"),
                    "Yes" if item.get("is_required") else "No",
                    item.get("result"),
                    item.get("notes"),
                    item.get("corrective_action"),
                )
                for item in checklist_items
                if isinstance(item, dict)
            ),
            empty_text="No work-order checklist items are available.",
        )
        for index, item in enumerate(checklist_items):
            if isinstance(item, dict) and checklist_table.item(index, 0) is not None:
                checklist_table.item(index, 0).setData(
                    Qt.ItemDataRole.UserRole,
                    item.get("checklist_item_id"),
                )
        if not self._checklist_signal_connected:
            checklist_table.currentCellChanged.connect(self._checklist_selected)
            self._checklist_signal_connected = True

        spare_parts = data.get("spare_parts", [])
        spare_parts = spare_parts if isinstance(spare_parts, list) else []
        low_stock_parts = data.get("low_stock_parts", [])
        low_stock_parts = low_stock_parts if isinstance(low_stock_parts, list) else []
        self.parts_page.subtitle_label.setText(
            f"Independent CMMS inventory. Low stock warnings: {len(low_stock_parts)}."
        )
        parts_table = self.parts_page.set_table(
            (
                "Part ID",
                "Name",
                "On hand",
                "Reserved",
                "Available",
                "Minimum",
                "Low stock",
                "Compatible machines",
            ),
            (
                (
                    part.get("part_id"),
                    part.get("name"),
                    part.get("on_hand"),
                    part.get("reserved_quantity"),
                    part.get("available_quantity"),
                    part.get("minimum_stock"),
                    "LOW" if part.get("low_stock") else "OK",
                    ", ".join(part.get("compatible_machine_ids", [])) or "All",
                )
                for part in spare_parts
                if isinstance(part, dict)
            ),
            empty_text="No CMMS spare parts have been registered.",
        )
        for index, part in enumerate(spare_parts):
            if isinstance(part, dict) and parts_table.item(index, 0) is not None:
                parts_table.item(index, 0).setData(
                    Qt.ItemDataRole.UserRole,
                    part.get("part_id"),
                )
        if not self._parts_signal_connected:
            parts_table.currentCellChanged.connect(self._part_selected)
            self._parts_signal_connected = True
        self.reservation_part_combo.clear()
        for part in spare_parts:
            if isinstance(part, dict):
                self.reservation_part_combo.addItem(
                    f"{part.get('part_id')} · {part.get('name')} "
                    f"(available {part.get('available_quantity')})",
                    part.get("part_id"),
                )

        reservations = data.get("part_reservations", [])
        reservations = reservations if isinstance(reservations, list) else []
        reservation_table = self.reservations_page.set_table(
            ("Reservation", "Work order", "Part", "Quantity", "Status", "Reserved by", "When"),
            (
                (
                    reservation.get("reservation_id"),
                    reservation.get("work_order_id"),
                    reservation.get("part_id"),
                    reservation.get("quantity"),
                    reservation.get("status"),
                    reservation.get("reserved_by"),
                    reservation.get("reserved_at"),
                )
                for reservation in reservations
                if isinstance(reservation, dict)
            ),
            empty_text="No spare-part reservations have been recorded.",
        )
        for index, reservation in enumerate(reservations):
            if isinstance(reservation, dict) and reservation_table.item(index, 0) is not None:
                reservation_table.item(index, 0).setData(
                    Qt.ItemDataRole.UserRole,
                    reservation.get("reservation_id"),
                )
        if not self._reservation_signal_connected:
            reservation_table.currentCellChanged.connect(self._reservation_selected)
            self._reservation_signal_connected = True

        part_movements = data.get("part_movements", [])
        part_movements = part_movements if isinstance(part_movements, list) else []
        self.parts_history_page.set_table(
            (
                "When",
                "Movement",
                "Part",
                "Quantity change",
                "Work order",
                "Actor",
                "Notes",
            ),
            (
                (
                    movement.get("occurred_at"),
                    movement.get("movement_type"),
                    movement.get("part_id"),
                    movement.get("quantity_delta"),
                    movement.get("work_order_id") or "—",
                    movement.get("actor_id"),
                    movement.get("notes"),
                )
                for movement in part_movements
                if isinstance(movement, dict)
            ),
            empty_text="No CMMS spare-part stock movements have been recorded.",
        )
    def _update_dashboard(self, data: dict[str, object]) -> None:
        kpis = data.get("dashboard_kpis")
        kpis = kpis if isinstance(kpis, dict) else {}
        for key, label in self._kpi_values.items():
            value = kpis.get(key)
            label.setText("—" if value is None else str(value))

        analytics = data.get("analytics")
        analytics = analytics if isinstance(analytics, dict) else {}
        preventive = analytics.get("preventive")
        preventive = preventive if isinstance(preventive, dict) else {}
        corrective = analytics.get("corrective")
        corrective = corrective if isinstance(corrective, dict) else {}
        spare_data = analytics.get("spare_parts")
        spare_data = spare_data if isinstance(spare_data, dict) else {}
        technician_data = analytics.get("technicians")
        technician_data = technician_data if isinstance(technician_data, list) else []
        compliance = preventive.get("compliance_percent")
        mttr = corrective.get("mttr_minutes")
        compliance_text = "No data" if compliance is None else f"{float(compliance):.1f}%"
        mttr_text = "No data" if mttr is None else f"{float(mttr):.1f} minutes"
        self.dashboard_subtitle.setText(
            f"Preventive compliance: {compliance_text}; corrective MTTR: {mttr_text}. "
            "Preventive scheduling uses simulated factory time; maintenance activity and MTTR use UTC."
        )
        self.preventive_chart.set_data(
            (
                ("Scheduled", int(preventive.get("scheduled", 0))),
                ("Completed", int(preventive.get("completed", 0))),
                ("Open", int(preventive.get("open", 0))),
                ("Upcoming", int(preventive.get("upcoming_workload", 0))),
            )
        )

        breakdown_rows = corrective.get("breakdowns_by_machine", [])
        breakdown_rows = breakdown_rows if isinstance(breakdown_rows, list) else []
        self.breakdown_chart.set_data(
            (
                (str(item.get("machine_id", "")), int(item.get("breakdowns", 0)))
                for item in breakdown_rows
                if isinstance(item, dict)
            )
        )
        scheduled_rows = preventive.get("scheduled_vs_completed_by_machine", [])
        scheduled_by_machine = {
            str(item.get("machine_id")): item
            for item in scheduled_rows
            if isinstance(item, dict)
        } if isinstance(scheduled_rows, list) else {}
        overdue_rows = preventive.get("overdue_by_machine", [])
        overdue_by_machine = {
            str(item.get("machine_id")): item
            for item in overdue_rows
            if isinstance(item, dict)
        } if isinstance(overdue_rows, list) else {}
        durations = preventive.get("duration_by_machine", [])
        duration_by_machine = {
            str(item.get("machine_id")): item
            for item in durations
            if isinstance(item, dict)
        } if isinstance(durations, list) else {}
        self.preventive_analytics_page.set_table(
            (
                "Machine",
                "Scheduled",
                "Completed",
                "Overdue",
                "Mean actual minutes",
                "Duration sample",
            ),
            (
                (
                    f"{machine_id} · {overdue_by_machine.get(machine_id, {}).get('machine_name', '')}",
                    scheduled_by_machine.get(machine_id, {}).get("scheduled", 0),
                    scheduled_by_machine.get(machine_id, {}).get("completed", 0),
                    overdue_by_machine.get(machine_id, {}).get("overdue", 0),
                    (
                        "No data"
                        if duration_by_machine.get(machine_id, {}).get("average_minutes") is None
                        else f"{float(duration_by_machine[machine_id]['average_minutes']):.1f}"
                    ),
                    duration_by_machine.get(machine_id, {}).get(
                        "completed_orders_with_duration", 0
                    ),
                )
                for machine_id in sorted(overdue_by_machine)
            ),
            empty_text="No preventive analytics are available.",
        )

        corrective_orders = corrective.get("work_orders_by_machine", [])
        corrective_order_counts = {
            str(item.get("machine_id")): item.get("corrective_work_orders", 0)
            for item in corrective_orders
            if isinstance(item, dict)
        } if isinstance(corrective_orders, list) else {}
        distribution = corrective.get("work_order_distribution", {})
        distribution = distribution if isinstance(distribution, dict) else {}
        status_counts = corrective.get("work_orders_by_status", {})
        status_counts = status_counts if isinstance(status_counts, dict) else {}
        corrective_summary_rows = [
            (
                "Work-order distribution",
                "Preventive",
                distribution.get("preventive", 0),
                "—",
                "—",
                "—",
            ),
            (
                "Work-order distribution",
                "Corrective",
                distribution.get("corrective", 0),
                "—",
                "—",
                "—",
            ),
            (
                "Corrective status",
                "Completed",
                status_counts.get("COMPLETED", 0),
                "—",
                mttr_text,
                corrective.get("mttr_sample_size", 0),
            ),
            (
                "Corrective status",
                "Open / in progress / on hold",
                sum(
                    int(status_counts.get(status, 0))
                    for status in ("OPEN", "IN_PROGRESS", "ON_HOLD")
                ),
                "—",
                "—",
                "—",
            ),
        ]
        corrective_summary_rows.extend(
            (
                (
                    "Machine",
                    f"{item.get('machine_id')} · {item.get('machine_name', '')}",
                    corrective_order_counts.get(str(item.get("machine_id")), 0),
                    item.get("breakdowns", 0),
                    mttr_text,
                    corrective.get("mttr_sample_size", 0),
                )
                for item in breakdown_rows
                if isinstance(item, dict)
            )
        )
        self.corrective_analytics_page.set_table(
            (
                "Category",
                "Machine / status",
                "Work-order count",
                "Fault-linked breakdowns",
                "MTTR (minutes)",
                "MTTR sample",
            ),
            corrective_summary_rows,
            empty_text="No corrective analytics are available.",
        )

        stock_levels = spare_data.get("stock_levels", [])
        stock_levels = stock_levels if isinstance(stock_levels, list) else []
        consumption_by_machine = spare_data.get("consumption_by_machine", [])
        consumption_by_machine = (
            consumption_by_machine
            if isinstance(consumption_by_machine, list)
            else []
        )
        consumption_by_work_order = spare_data.get("consumption_by_work_order", [])
        consumption_by_work_order = (
            consumption_by_work_order
            if isinstance(consumption_by_work_order, list)
            else []
        )
        spare_rows = [
            (
                "CURRENT STOCK",
                f"{part.get('part_id')} · {part.get('name', '')}",
                part.get("available_quantity"),
                part.get("minimum_stock"),
                (
                    "LOW STOCK"
                    if int(part.get("available_quantity", 0))
                    <= int(part.get("minimum_stock", 0))
                    else "OK"
                ),
            )
            for part in stock_levels
            if isinstance(part, dict)
        ]
        spare_rows.extend(
            (
                (
                    "MACHINE CONSUMPTION",
                    f"{item.get('machine_id')} · {item.get('machine_name', '')}",
                    item.get("quantity"),
                    "—",
                    "Recorded",
                )
                for item in consumption_by_machine
                if isinstance(item, dict)
            )
        )
        spare_rows.extend(
            (
                (
                    "WORK ORDER CONSUMPTION",
                    f"{item.get('work_order_id')} · {item.get('machine_id')}",
                    item.get("quantity"),
                    "—",
                    "Recorded",
                )
                for item in consumption_by_work_order
                if isinstance(item, dict)
            )
        )
        self.parts_analytics_page.set_table(
            ("Record", "Part / Machine / Work order", "Available / Consumed", "Minimum", "Status"),
            spare_rows,
            empty_text="No spare-part stock or consumption records are available.",
        )
        self.technician_analytics_page.set_table(
            (
                "Technician",
                "Assigned work orders",
                "Completed work orders",
                "Active workload",
                "Actual recorded minutes",
            ),
            (
                (
                    f"{item.get('technician_id')} · {item.get('name', '')}",
                    item.get("assigned_work_orders", 0),
                    item.get("completed_work_orders", 0),
                    item.get("active_workload", 0),
                    item.get("actual_recorded_minutes", 0),
                )
                for item in technician_data
                if isinstance(item, dict)
            ),
            empty_text="No technician activity records are available.",
        )
        notifications = data.get("notifications", [])
        notifications = notifications if isinstance(notifications, list) else []
        self.notifications_page.set_table(
            ("Status", "Machine", "Work order", "Notification"),
            (
                (
                    item.get("status"),
                    item.get("machine_id") or "—",
                    item.get("work_order_id") or "—",
                    item.get("message"),
                )
                for item in notifications
                if isinstance(item, dict)
            ),
            empty_text="No active maintenance notifications.",
        )

    @staticmethod
    def _fault_summary(value: object) -> str:
        if not isinstance(value, (tuple, list)):
            return "—"
        descriptions = [
            f"{item.get('severity')}: {item.get('description')}"
            for item in value
            if isinstance(item, dict)
        ]
        return "; ".join(descriptions) if descriptions else "—"

    @staticmethod
    def _work_order_due_label(order: dict[str, object]) -> str:
        due_at = order.get("due_at")
        if not due_at:
            return "—"
        basis = (
            "factory calendar"
            if order.get("work_type") == "PREVENTIVE"
            else "UTC"
        )
        return f"{due_at} ({basis})"

    @staticmethod
    def _maintenance_progress(order: dict[str, object] | None) -> str:
        if order is None:
            return "Work order unavailable"
        status = str(order.get("lifecycle_status", ""))
        planned = order.get("planned_duration_minutes")
        planned_text = "duration not set" if planned is None else f"planned {planned} min"
        if status == "COMPLETED":
            actual = order.get("actual_duration_minutes")
            actual_text = "duration not recorded" if actual is None else f"{actual} min actual"
            return f"Completed · {actual_text} ({planned_text})"
        if status == "IN_PROGRESS":
            return f"In progress · {planned_text}"
        return f"{status or 'Not started'} · {planned_text}"

    @staticmethod
    def _execution_status_label(status: str) -> str:
        return {
            "REQUESTED": "Request submitted",
            "WAITING_FOR_OPERATION": "Waiting for current operation to finish",
            "READY_FOR_MAINTENANCE": "Ready for maintenance",
            "BLOCKED_BY_FAULT": "Blocked by unresolved fault",
            "IN_MAINTENANCE": "Maintenance in progress",
            "COMPLETED_AWAITING_RELEASE": "Completed; awaiting machine release",
            "RELEASED": "Machine released",
            "CANCELLED": "Cancelled",
        }.get(status, status or "Unavailable")

    def _update_order_category(self, page: DataPage, category: str) -> None:
        page.set_table(
            (
                "Work order",
                "Machine",
                "Scheduled factory / corrective due UTC",
                "Duration",
                "Priority",
                "Status",
            ),
            (
                (
                    order.get("work_order_id"),
                    f"{order.get('machine_id')} · {order.get('machine_name', '')}",
                    self._work_order_due_label(order),
                    f"{order.get('planned_duration_minutes')} min",
                    order.get("priority"),
                    order.get("status"),
                )
                for order in self._work_orders.values()
                if order.get("work_type") == "PREVENTIVE"
                and order.get("status") == category
            ),
            empty_text=f"No {category.lower().replace('_', ' ')} work orders.",
        )


class _MaintenanceBarChart(QWidget):
    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        group = QGroupBox(title, self)
        layout = QVBoxLayout(self)
        layout.addWidget(group)
        self._chart_layout = QVBoxLayout(group)
        self._rows: dict[str, tuple[QWidget, QProgressBar]] = {}
        self.setMinimumWidth(280)

    def set_data(self, values: object) -> None:
        rows = [
            (str(label), max(0, int(value)))
            for label, value in values
        ] if isinstance(values, Iterable) else []
        labels = [label for label, _value in rows]
        if labels != list(self._rows):
            for row, _bar in self._rows.values():
                self._chart_layout.removeWidget(row)
                row.deleteLater()
            self._rows.clear()
            for label_text in labels:
                row_widget = QWidget(self)
                row_layout = QHBoxLayout(row_widget)
                row_layout.setContentsMargins(0, 0, 0, 0)
                label = QLabel(label_text, row_widget)
                label.setMinimumWidth(88)
                bar = QProgressBar(row_widget)
                row_layout.addWidget(label)
                row_layout.addWidget(bar, 1)
                self._chart_layout.addWidget(row_widget)
                self._rows[label_text] = (row_widget, bar)
        maximum = max((value for _label, value in rows), default=0)
        for label_text, value in rows:
            _row_widget, bar = self._rows[label_text]
            bar.setRange(0, max(1, maximum))
            bar.setValue(value)
            bar.setFormat(str(value))
