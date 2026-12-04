"""CSV and PDF maintenance reports built only from persisted CMMS records."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPageLayout, QPageSize, QPainter, QPdfWriter

from CMMS.analytics import build_machine_history, build_maintenance_analytics
from CMMS.scheduling import SECONDS_PER_FACTORY_DAY, factory_datetime


REPORT_TITLES = {
    "summary": "Maintenance Summary Report",
    "preventive": "Preventive Maintenance Report",
    "corrective": "Corrective Maintenance and Breakdown Report",
    "machine_history": "Machine Maintenance History Report",
    "technicians": "Technician Workload and Activity Report",
    "spare_parts": "Spare Parts Consumption and Low-Stock Report",
    "work_order_detail": "Maintenance Work Order Detail Report",
}

_REPORT_COLUMNS = {
    "summary": (
        "Work Order",
        "Machine",
        "Type",
        "Status",
        "Priority",
        "Scheduled / Reported",
        "Started UTC",
        "Completed UTC",
        "Actual Minutes",
        "Technicians",
    ),
    "preventive": (
        "Plan / Work Order",
        "Machine",
        "Record Type",
        "Status",
        "Scheduled Factory Time",
        "Due Window (Factory Calendar)",
        "Planned Minutes",
        "Actual Minutes",
        "Priority",
    ),
    "corrective": (
        "Work Order / Request",
        "Machine",
        "Fault ID",
        "Summary",
        "Priority",
        "Status",
        "Reported UTC",
        "Started UTC",
        "Completed UTC",
        "Actual Minutes",
    ),
    "machine_history": (
        "Event",
        "Work Order / Request",
        "Machine",
        "Type",
        "Status",
        "Fault / Event ID",
        "UTC Timestamp",
        "Scheduled Factory Time",
        "Maintenance Request Timeline",
        "Technicians",
        "Checklist",
        "Parts Consumed",
        "Actual Minutes",
        "Notes / Sign-off",
        "Downtime",
    ),
    "technicians": (
        "Technician",
        "Work Order",
        "Machine",
        "Type",
        "Status",
        "Assigned UTC",
        "Unassigned UTC",
        "Actual Work-Order Minutes",
    ),
    "spare_parts": (
        "Record",
        "Part ID",
        "Part",
        "Machine",
        "Work Order",
        "Quantity",
        "Available",
        "Minimum",
        "Timestamp UTC",
        "Actor",
        "Notes",
    ),
    "work_order_detail": (
        "Work Order",
        "Machine",
        "Type",
        "Status",
        "Priority",
        "Source Fault",
        "Created UTC",
        "Started UTC",
        "Completed UTC",
        "Actual Minutes",
        "Technicians",
        "Checklist Results",
        "Parts Consumed",
        "Completion Summary",
        "Inspection Findings",
        "Sign-off",
        "Maintenance Downtime",
    ),
}


@dataclass(frozen=True)
class MaintenanceReport:
    report_type: str
    title: str
    generated_at_utc: str
    date_range: str
    machine_filter: str
    work_order_filter: str
    time_basis: str
    summary: tuple[tuple[str, str], ...]
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


def build_maintenance_report(
    records: Mapping[str, Sequence[Mapping[str, object]]],
    report_type: str,
    *,
    simulation_seconds: float,
    generated_at: datetime | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    machine_id: str | None = None,
    work_order_id: str | None = None,
) -> MaintenanceReport:
    normalized_type = report_type.strip().lower()
    if normalized_type not in REPORT_TITLES:
        raise ValueError(f"unsupported maintenance report type: {report_type}")
    _validate_filters(
        records,
        start_date=start_date,
        end_date=end_date,
        machine_id=machine_id,
        work_order_id=work_order_id,
    )
    now = generated_at or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("report generation timestamp must be timezone-aware")
    generated_utc = now.astimezone(timezone.utc).isoformat()
    date_range = (
        "All available dates"
        if not start_date and not end_date
        else f"{start_date or 'Beginning'} through {end_date or 'Present'}"
    )
    filter_text = (
        "Current stock is reported as of generation time. "
        "Preventive schedule dates use simulated factory time; activity and "
        "corrective timestamps use UTC."
    )
    machine_names = {
        str(machine["machine_id"]): str(machine.get("name", ""))
        for machine in records.get("machines", ())
    }
    orders = [
        order
        for order in records.get("work_orders", ())
        if (not machine_id or order.get("machine_id") == machine_id)
        and (not work_order_id or order.get("work_order_id") == work_order_id)
        and _work_order_in_range(order, start_date, end_date)
    ]
    report_records = dict(records)
    report_records["work_orders"] = tuple(orders)
    report_records["machines"] = tuple(
        machine
        for machine in records.get("machines", ())
        if not machine_id or machine.get("machine_id") == machine_id
    )
    report_records["spare_parts"] = tuple(
        _parts_for_machine(records, machine_id)
    )
    analytics = build_maintenance_analytics(
        report_records,
        simulation_seconds=simulation_seconds,
    )
    request_by_id = {
        str(request["request_id"]): request
        for request in records.get("corrective_requests", ())
    }
    assignments: dict[str, list[Mapping[str, object]]] = {}
    technician_names = {
        str(tech["technician_id"]): str(tech.get("name", ""))
        for tech in records.get("technicians", ())
    }
    for assignment in records.get("assignments", ()):
        assignments.setdefault(str(assignment["work_order_id"]), []).append(assignment)
    part_names = {
        str(part["part_id"]): str(part.get("name", ""))
        for part in records.get("spare_parts", ())
    }
    work_order_machine = {
        str(order["work_order_id"]): str(order["machine_id"])
        for order in records.get("work_orders", ())
    }
    rows: list[tuple[str, ...]] = []
    summary: list[tuple[str, str]] = []

    if normalized_type == "summary":
        pm = [order for order in orders if order.get("work_type") == "PREVENTIVE"]
        corrective = [
            order for order in orders if order.get("work_type") == "CORRECTIVE"
        ]
        completed = [order for order in orders if order.get("status") == "COMPLETED"]
        active = [
            order
            for order in orders
            if order.get("status") in {"OPEN", "IN_PROGRESS", "ON_HOLD"}
        ]
        low_stock_count = sum(
            int(part.get("on_hand", 0)) - int(part.get("reserved_quantity", 0))
            <= int(part.get("minimum_stock", 0))
            for part in _parts_for_machine(records, machine_id)
        )
        summary.extend(
            (
                ("Registered machines", str(len(records.get("machines", ())))),
                (
                    "Preventive work orders in selected range",
                    str(len(pm)),
                ),
                ("Corrective work orders in selected range", str(len(corrective))),
                ("Completed work orders in selected range", str(len(completed))),
                ("Open / active work orders in selected range", str(len(active))),
                ("Low-stock spare parts (current)", str(low_stock_count)),
                (
                    "Preventive compliance",
                    _percent(analytics["preventive"]["compliance_percent"]),
                ),
                ("Corrective MTTR", _minutes(analytics["corrective"]["mttr_minutes"])),
            )
        )
        for order in orders:
            rows.append(
                (
                    str(order["work_order_id"]),
                    _machine_label(order, machine_names),
                    str(order["work_type"]),
                    str(order["status"]),
                    str(order["priority"]),
                    _schedule_or_reported(order),
                    str(order.get("started_at") or ""),
                    str(order.get("completed_at") or ""),
                    _value(order.get("actual_duration_minutes")),
                    _assigned_names(assignments.get(str(order["work_order_id"]), []), technician_names),
                )
            )
        time_basis = filter_text
    elif normalized_type == "preventive":
        pm_orders = [order for order in orders if order.get("work_type") == "PREVENTIVE"]
        summary.extend(
            (
                (
                    "Scheduled work orders through current simulated time",
                    str(analytics["preventive"]["scheduled"]),
                ),
                (
                    "Completed scheduled work orders",
                    str(analytics["preventive"]["completed"]),
                ),
                (
                    "Compliance",
                    _percent(analytics["preventive"]["compliance_percent"]),
                ),
                ("Future enabled plan occurrences", str(len(_upcoming_plan_rows(records, simulation_seconds, start_date, end_date, machine_id)))),
            )
        )
        for order in pm_orders:
            scheduled_time = _scheduled_factory_time(order)
            rows.append(
                (
                    str(order.get("work_order_id", "")),
                    _machine_label(order, machine_names),
                    "WORK ORDER",
                    str(order.get("status", "")),
                    scheduled_time,
                    str(order.get("due_at") or ""),
                    _value(order.get("planned_duration_minutes")),
                    _value(order.get("actual_duration_minutes")),
                    str(order.get("priority", "")),
                )
            )
        for plan_row in _upcoming_plan_rows(
            records, simulation_seconds, start_date, end_date, machine_id
        ):
            rows.append(plan_row)
        time_basis = (
            "Scheduled and due-window dates use simulated factory time; "
            "work-order start and completion timestamps use real UTC."
        )
    elif normalized_type == "corrective":
        corrective_orders = [
            order for order in orders if order.get("work_type") == "CORRECTIVE"
        ]
        summary.extend(
            (
                ("Corrective work orders", str(len(corrective_orders))),
                ("Completed corrective work orders", str(sum(order.get("status") == "COMPLETED" for order in corrective_orders))),
                ("Open corrective work orders", str(sum(order.get("status") in {"OPEN", "IN_PROGRESS", "ON_HOLD"} for order in corrective_orders))),
                (
                    "Mean actual corrective duration (MTTR)",
                    _minutes(analytics["corrective"]["mttr_minutes"]),
                ),
                (
                    "MTTR work-order sample size",
                    str(analytics["corrective"]["mttr_sample_size"]),
                ),
            )
        )
        for order in corrective_orders:
            request = request_by_id.get(str(order.get("request_id")), {})
            rows.append(
                (
                    str(order["work_order_id"]),
                    _machine_label(order, machine_names),
                    str(order.get("source_fault_id") or request.get("source_fault_id") or ""),
                    str(request.get("summary") or order.get("work_description") or ""),
                    str(order.get("priority", "")),
                    str(order.get("status", "")),
                    str(request.get("created_at") or order.get("created_at") or ""),
                    str(order.get("started_at") or ""),
                    str(order.get("completed_at") or ""),
                    _value(order.get("actual_duration_minutes")),
                )
            )
        linked_request_ids = {str(order.get("request_id")) for order in corrective_orders}
        for request in records.get("corrective_requests", ()):
            if (
                request.get("request_id") in linked_request_ids
                or (machine_id and request.get("machine_id") != machine_id)
                or (
                    work_order_id
                    and request.get("request_id")
                    not in {
                        order.get("request_id")
                        for order in corrective_orders
                    }
                )
                or not _utc_in_range(request.get("created_at"), start_date, end_date)
            ):
                continue
            rows.append(
                (
                    str(request["request_id"]),
                    f"{request.get('machine_id')} · {machine_names.get(str(request.get('machine_id')), '')}",
                    str(request.get("source_fault_id") or ""),
                    str(request.get("summary") or ""),
                    str(request.get("priority") or ""),
                    str(request.get("status") or ""),
                    str(request.get("created_at") or ""),
                    "",
                    "",
                    "",
                )
            )
        time_basis = "Corrective request and work-order timestamps are real UTC."
    elif normalized_type == "machine_history":
        history = build_machine_history(
            records,
            machine_id=machine_id,
            start_date=start_date,
            end_date=end_date,
        )
        if work_order_id:
            history = tuple(
                row
                for row in history
                if row.get("work_order_id") == work_order_id
                or row.get("request_id") == work_order_id
            )
        summary.append(("Maintenance history records", str(len(history))))
        for row in history:
            rows.append(
                (
                    str(row.get("event_type") or ""),
                    str(row.get("work_order_id") or row.get("request_id") or ""),
                    f"{row.get('machine_id') or ''} · {row.get('machine_name') or ''}",
                    str(row.get("work_type") or ""),
                    str(row.get("status") or ""),
                    str(row.get("fault_reference") or ""),
                    str(row.get("timestamp_utc") or ""),
                    str(row.get("scheduled_factory_time") or ""),
                    str(row.get("maintenance_request_timeline") or ""),
                    str(row.get("technicians") or ""),
                    str(row.get("checklist_detail") or row.get("checklist_results") or ""),
                    str(row.get("spare_parts_consumed") or ""),
                    _value(row.get("actual_duration_minutes")),
                    _history_notes(row),
                    str(row.get("maintenance_downtime") or "Not recorded"),
                )
            )
        time_basis = (
            "UTC timestamps filter maintenance activity; preventive scheduled "
            "time is displayed separately in simulated factory time."
        )
    elif normalized_type == "technicians":
        assignments_rows = []
        order_by_id = {
            str(order["work_order_id"]): order
            for order in records.get("work_orders", ())
        }
        for assignment in records.get("assignments", ()):
            order_id = str(assignment.get("work_order_id"))
            order = order_by_id.get(order_id)
            if order is None:
                continue
            if machine_id and order.get("machine_id") != machine_id:
                continue
            if work_order_id and order_id != work_order_id:
                continue
            if not _utc_in_range(assignment.get("assigned_at"), start_date, end_date):
                continue
            assignments_rows.append((assignment, order))
        summary.extend(
            (
                ("Technician records", str(len(records.get("technicians", ())))),
                ("Assignment records in selected range", str(len(assignments_rows))),
                ("Unique assigned work orders", str(len({item[1]["work_order_id"] for item in assignments_rows}))),
            )
        )
        for assignment, order in assignments_rows:
            rows.append(
                (
                    f"{assignment.get('technician_id')} · {technician_names.get(str(assignment.get('technician_id')), '')}",
                    str(order["work_order_id"]),
                    _machine_label(order, machine_names),
                    str(order.get("work_type", "")),
                    str(order.get("status", "")),
                    str(assignment.get("assigned_at", "")),
                    str(assignment.get("unassigned_at") or ""),
                    _value(order.get("actual_duration_minutes")),
                )
            )
        time_basis = "Assignment and completion activity timestamps are real UTC."
    elif normalized_type == "spare_parts":
        movements = [
            movement
            for movement in records.get("part_movements", ())
            if (not work_order_id or movement.get("work_order_id") == work_order_id)
            and (
                not machine_id
                or work_order_machine.get(str(movement.get("work_order_id"))) == machine_id
            )
            and _utc_in_range(movement.get("occurred_at"), start_date, end_date)
        ]
        parts = _parts_for_machine(records, machine_id)
        summary.extend(
            (
                ("Registered spare parts", str(len(parts))),
                ("Low-stock spare parts (current)", str(sum(
                    int(part.get("on_hand", 0)) - int(part.get("reserved_quantity", 0))
                    <= int(part.get("minimum_stock", 0))
                    for part in parts
                ))),
                ("Consumption movements in selected range", str(sum(movement.get("movement_type") == "CONSUMPTION" for movement in movements))),
            )
        )
        for part in parts:
            available = int(part.get("on_hand", 0)) - int(part.get("reserved_quantity", 0))
            rows.append(
                (
                    "CURRENT STOCK",
                    str(part["part_id"]),
                    str(part.get("name", "")),
                    machine_id or "All compatible machines",
                    "",
                    "",
                    str(available),
                    str(part.get("minimum_stock", 0)),
                    str(part.get("updated_at", "")),
                    "",
                    "Available stock at report generation",
                )
            )
        for movement in movements:
            if movement.get("movement_type") != "CONSUMPTION":
                continue
            part_id = str(movement.get("part_id"))
            order_id = str(movement.get("work_order_id") or "")
            rows.append(
                (
                    "CONSUMPTION",
                    part_id,
                    part_names.get(part_id, ""),
                    work_order_machine.get(order_id, ""),
                    order_id,
                    str(abs(int(movement.get("quantity_delta", 0)))),
                    "",
                    "",
                    str(movement.get("occurred_at", "")),
                    str(movement.get("actor_id", "")),
                    str(movement.get("notes", "")),
                )
            )
        time_basis = (
            "Stock is a current as-of-generation value; consumption movement "
            "timestamps and date filters use real UTC."
        )
    else:
        detailed_orders = orders
        checklists: dict[str, list[Mapping[str, object]]] = {}
        for item in records.get("checklist_items", ()):
            checklists.setdefault(str(item["work_order_id"]), []).append(item)
        movements: dict[str, list[Mapping[str, object]]] = {}
        for item in records.get("part_movements", ()):
            if item.get("movement_type") == "CONSUMPTION":
                movements.setdefault(str(item.get("work_order_id")), []).append(item)
        summary.extend(
            (
                ("Work orders in selected detail", str(len(detailed_orders))),
                ("Completed work orders", str(sum(order.get("status") == "COMPLETED" for order in detailed_orders))),
            )
        )
        for order in detailed_orders:
            order_id = str(order["work_order_id"])
            checklist_items = checklists.get(order_id, [])
            required_count = sum(bool(item.get("is_required")) for item in checklist_items)
            completed_count = sum(
                item.get("result") == "COMPLETED" and bool(item.get("is_required"))
                for item in checklist_items
            )
            consumed_parts = ", ".join(
                f"{part_names.get(str(item.get('part_id')), item.get('part_id'))} "
                f"(x{abs(int(item.get('quantity_delta', 0)))})"
                for item in movements.get(order_id, [])
            )
            checklist_summary = (
                f"{completed_count}/{required_count} required complete"
                if checklist_items
                else "No checklist items"
            )
            checklist_detail = "; ".join(
                f"{item.get('description')}: {item.get('result')}"
                + (f" — {item.get('notes')}" if item.get("notes") else "")
                for item in checklist_items
            )
            rows.append(
                (
                    order_id,
                    _machine_label(order, machine_names),
                    str(order.get("work_type", "")),
                    str(order.get("status", "")),
                    str(order.get("priority", "")),
                    str(order.get("source_fault_id") or ""),
                    str(order.get("created_at") or ""),
                    str(order.get("started_at") or ""),
                    str(order.get("completed_at") or ""),
                    _value(order.get("actual_duration_minutes")),
                    _assigned_names(assignments.get(order_id, []), technician_names),
                    f"{checklist_summary}; {checklist_detail}".rstrip("; "),
                    consumed_parts,
                    str(order.get("completion_summary") or ""),
                    str(order.get("inspection_findings") or ""),
                    str(order.get("signoff_technician_id") or ""),
                    "Not recorded",
                )
            )
        time_basis = filter_text

    return MaintenanceReport(
        report_type=normalized_type,
        title=REPORT_TITLES[normalized_type],
        generated_at_utc=generated_utc,
        date_range=date_range,
        machine_filter=machine_id or "All machines",
        work_order_filter=work_order_id or "All work orders",
        time_basis=time_basis,
        summary=tuple(summary),
        columns=_REPORT_COLUMNS[normalized_type],
        rows=tuple(rows),
    )


def export_maintenance_report(
    report: MaintenanceReport,
    destination: str | Path,
) -> Path:
    target = Path(destination).expanduser().resolve()
    suffix = target.suffix.lower()
    if suffix not in {".csv", ".pdf"}:
        raise ValueError("maintenance reports must use .csv or .pdf")
    target.parent.mkdir(parents=True, exist_ok=True)
    if suffix == ".csv":
        _write_csv(report, target)
    else:
        _write_pdf(report, target)
    return target


def _write_csv(report: MaintenanceReport, target: Path) -> None:
    with target.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(("Report", report.title))
        writer.writerow(("Generated UTC", report.generated_at_utc))
        writer.writerow(("Selected date range", report.date_range))
        writer.writerow(("Machine filter", report.machine_filter))
        writer.writerow(("Work-order filter", report.work_order_filter))
        writer.writerow(("Time basis", report.time_basis))
        writer.writerow(())
        writer.writerow(("Summary", "Value"))
        writer.writerows(report.summary or (("No data", "No records matched the selected filters."),))
        writer.writerow(())
        writer.writerow(report.columns)
        writer.writerows(report.rows)


def _write_pdf(report: MaintenanceReport, target: Path) -> None:
    writer = QPdfWriter(str(target))
    writer.setResolution(96)
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageOrientation(QPageLayout.Orientation.Landscape)
    writer.setTitle(report.title)
    painter = QPainter(writer)
    if not painter.isActive():
        raise OSError("could not initialize PDF report painter")
    page_width = writer.width()
    page_height = writer.height()
    margin = 34
    title_font = QFont("Arial", 14, QFont.Weight.Bold)
    meta_font = QFont("Arial", 7)
    header_font = QFont("Arial", 7, QFont.Weight.Bold)
    cell_font = QFont("Arial", 7)
    table_top = 150
    footer_y = page_height - 18
    column_widths = _column_widths(page_width - margin * 2, len(report.columns))
    header_height = 30
    cell_metrics = QFontMetrics(cell_font)
    wrapped_rows = [
        _wrapped_row(row, column_widths, cell_metrics)
        for row in (report.rows or (("No data",) + ("",) * (len(report.columns) - 1),))
    ]
    row_heights = [max(27, max(item[1] for item in row) + 10) for row in wrapped_rows]
    body_capacity = footer_y - table_top - header_height
    pages: list[list[int]] = [[]]
    used = 0
    for index, row_height in enumerate(row_heights):
        if used and used + row_height > body_capacity:
            pages.append([])
            used = 0
        pages[-1].append(index)
        used += row_height
    for page_index, row_indexes in enumerate(pages):
        if page_index:
            writer.newPage()
        painter.fillRect(0, 0, page_width, page_height, QColor("#ffffff"))
        painter.setPen(QColor("#16222b"))
        painter.setFont(title_font)
        painter.drawText(margin, 28, page_width - margin * 2, 24, Qt.AlignmentFlag.AlignLeft, report.title)
        painter.setFont(meta_font)
        painter.setPen(QColor("#45545f"))
        metadata = (
            f"Generated UTC: {report.generated_at_utc}    "
            f"Date range: {report.date_range}    "
            f"Machine: {report.machine_filter}    "
            f"Work order: {report.work_order_filter}"
        )
        painter.drawText(margin, 55, page_width - margin * 2, 24, Qt.AlignmentFlag.AlignLeft, metadata)
        summary_text = "   |   ".join(f"{key}: {value}" for key, value in report.summary)
        painter.drawText(
            QRect(margin, 78, page_width - margin * 2, 43),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            summary_text or "No data: no summary records.",
        )
        painter.drawText(
            QRect(margin, 120, page_width - margin * 2, 24),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            report.time_basis,
        )
        x = margin
        painter.setFont(header_font)
        painter.setPen(QColor("#ffffff"))
        painter.setBrush(QColor("#263b4a"))
        painter.drawRect(margin, table_top, page_width - margin * 2, header_height)
        for column_index, column in enumerate(report.columns):
            rect = QRect(x + 3, table_top + 2, column_widths[column_index] - 6, header_height - 4)
            painter.drawText(
                rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
                column,
            )
            x += column_widths[column_index]
        y = table_top + header_height
        for row_index in row_indexes:
            cells = wrapped_rows[row_index]
            row_height = row_heights[row_index]
            painter.setBrush(
                QColor("#f2f5f7") if row_index % 2 == 0 else QColor("#ffffff")
            )
            painter.setPen(QColor("#d4dce1"))
            painter.drawRect(margin, y, page_width - margin * 2, row_height)
            x = margin
            painter.setFont(cell_font)
            painter.setPen(QColor("#17232c"))
            for column_index, (text, height) in enumerate(cells):
                width = column_widths[column_index]
                rect = QRect(x + 4, y + 3, width - 8, max(height, row_height - 6))
                painter.drawText(
                    rect,
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
                    text,
                )
                painter.drawLine(x, y, x, y + row_height)
                x += width
            painter.drawLine(margin, y + row_height, page_width - margin, y + row_height)
            y += row_height
        painter.setFont(meta_font)
        painter.setPen(QColor("#45545f"))
        painter.drawText(
            margin,
            footer_y,
            page_width - margin * 2,
            12,
            Qt.AlignmentFlag.AlignRight,
            f"Page {page_index + 1} of {len(pages)}",
        )
    painter.end()


def _validate_filters(
    records: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    start_date: str | None,
    end_date: str | None,
    machine_id: str | None,
    work_order_id: str | None,
) -> None:
    for value in (start_date, end_date):
        if value:
            datetime.strptime(value, "%Y-%m-%d")
    if start_date and end_date and start_date > end_date:
        raise ValueError("date range start must not be after its end")
    if machine_id and machine_id not in {
        str(machine["machine_id"]) for machine in records.get("machines", ())
    }:
        raise ValueError(f"unknown maintenance machine: {machine_id}")
    if work_order_id and work_order_id not in {
        str(order["work_order_id"]) for order in records.get("work_orders", ())
    }:
        raise ValueError(f"unknown maintenance work order: {work_order_id}")


def _work_order_in_range(
    order: Mapping[str, object],
    start_date: str | None,
    end_date: str | None,
) -> bool:
    if order.get("work_type") == "PREVENTIVE":
        seconds = _float(order.get("scheduled_simulation_seconds"))
        timestamp = (
            None
            if seconds is None
            else factory_datetime(seconds).isoformat()
        )
        return _date_in_range(timestamp, start_date, end_date)
    return _utc_in_range(order.get("created_at"), start_date, end_date)


def _upcoming_plan_rows(
    records: Mapping[str, Sequence[Mapping[str, object]]],
    simulation_seconds: float,
    start_date: str | None,
    end_date: str | None,
    machine_id: str | None,
) -> list[tuple[str, ...]]:
    progress_by_plan = {
        str(row["plan_id"]): row
        for row in records.get("schedule_progress", ())
    }
    machine_names = {
        str(machine["machine_id"]): str(machine.get("name", ""))
        for machine in records.get("machines", ())
    }
    rows = []
    for plan in records.get("plans", ()):
        if (
            plan.get("status") != "ACTIVE"
            or not plan.get("enabled")
            or (machine_id and plan.get("machine_id") != machine_id)
        ):
            continue
        progress = progress_by_plan.get(str(plan["plan_id"]))
        if progress is None:
            continue
        occurrence_day = int(progress["next_occurrence_day"])
        scheduled_seconds = (
            occurrence_day * SECONDS_PER_FACTORY_DAY
            + float(plan.get("schedule_time_seconds") or 0)
        )
        if scheduled_seconds <= simulation_seconds:
            continue
        scheduled = factory_datetime(scheduled_seconds).isoformat()
        if not _date_in_range(scheduled, start_date, end_date):
            continue
        machine = str(plan["machine_id"])
        rows.append(
            (
                str(plan["plan_id"]),
                f"{machine} · {machine_names.get(machine, '')}",
                "UPCOMING PLAN",
                "UPCOMING",
                scheduled,
                "",
                _value(plan.get("estimated_duration_minutes")),
                "",
                str(plan.get("priority") or ""),
            )
        )
    return rows


def _assigned_names(
    assignments: Sequence[Mapping[str, object]],
    technician_names: Mapping[str, str],
) -> str:
    return ", ".join(
        sorted(
            {
                technician_names.get(str(item.get("technician_id")), "")
                for item in assignments
                if technician_names.get(str(item.get("technician_id")), "")
            }
        )
    )


def _history_notes(row: Mapping[str, object]) -> str:
    if row.get("event_type") == "AUDIT_EVENT":
        return f"{row.get('action') or ''} · {row.get('actor_id') or ''} · {row.get('details') or ''}"
    return " · ".join(
        str(value)
        for value in (
            row.get("maintenance_notes"),
            row.get("completion_summary"),
            row.get("inspection_findings"),
            row.get("signoff_technician_id"),
        )
        if value
    )


def _machine_label(
    order: Mapping[str, object],
    machine_names: Mapping[str, str],
) -> str:
    machine = str(order.get("machine_id", ""))
    return f"{machine} · {machine_names.get(machine, '')}"


def _schedule_or_reported(order: Mapping[str, object]) -> str:
    return _scheduled_factory_time(order) if order.get("work_type") == "PREVENTIVE" else str(order.get("created_at") or "")


def _scheduled_factory_time(order: Mapping[str, object]) -> str:
    seconds = _float(order.get("scheduled_simulation_seconds"))
    return "" if seconds is None else factory_datetime(seconds).isoformat()


def _date_in_range(
    timestamp: str | None,
    start_date: str | None,
    end_date: str | None,
) -> bool:
    if not start_date and not end_date:
        return True
    if not timestamp:
        return False
    record_date = timestamp[:10]
    return (not start_date or record_date >= start_date) and (
        not end_date or record_date <= end_date
    )


def _utc_in_range(
    timestamp: object,
    start_date: str | None,
    end_date: str | None,
) -> bool:
    return _date_in_range(None if timestamp is None else str(timestamp), start_date, end_date)


def _value(value: object) -> str:
    return "" if value is None else str(value)


def _parts_for_machine(
    records: Mapping[str, Sequence[Mapping[str, object]]],
    machine_id: str | None,
) -> list[Mapping[str, object]]:
    compatibility: dict[str, set[str]] = {}
    for row in records.get("part_compatibility", ()):
        compatibility.setdefault(str(row["part_id"]), set()).add(
            str(row["machine_id"])
        )
    return [
        part
        for part in records.get("spare_parts", ())
        if not machine_id
        or not compatibility.get(str(part["part_id"]))
        or machine_id in compatibility[str(part["part_id"])]
    ]


def _float(value: object) -> float | None:
    return None if value is None else float(value)


def _percent(value: object) -> str:
    return "No data" if value is None else f"{float(value):.1f}%"


def _minutes(value: object) -> str:
    return "No data" if value is None else f"{float(value):.1f} minutes"


def _column_widths(total_width: int, count: int) -> list[int]:
    base = total_width // count
    widths = [base] * count
    widths[-1] += total_width - sum(widths)
    return widths


def _wrapped_row(
    row: Sequence[str],
    widths: Sequence[int],
    metrics: QFontMetrics,
) -> list[tuple[str, int]]:
    result = []
    for index, width in enumerate(widths):
        text = str(row[index]) if index < len(row) else ""
        if len(text) > 500:
            text = text[:497] + "..."
        rect = metrics.boundingRect(
            QRect(0, 0, max(1, width - 8), 500),
            int(Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap),
            text,
        )
        result.append((text, max(metrics.height(), rect.height())))
    return result
