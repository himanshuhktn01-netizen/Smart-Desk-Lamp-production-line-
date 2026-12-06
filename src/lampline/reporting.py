"""Persisted-data MES reports with PDF, CSV, and XLSX exports."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from html import escape
from pathlib import Path
from typing import Iterable, Optional, Sequence
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from lampline.core.models import LampVariant
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


PROJECT_NAME = "Adaptive Smart Desk Lamp Production Line"


class ReportType(str, Enum):
    CUSTOMER_ORDER = "customer-order"
    PRODUCTION = "production"
    PRODUCT_VARIANT = "product-variant"
    QUALITY = "quality"
    GENEALOGY = "genealogy"
    DAILY_PRODUCTION = "daily-production"
    WEEKLY_PRODUCTION = "weekly-production"


class ReportFormat(str, Enum):
    PDF = "pdf"
    CSV = "csv"
    XLSX = "xlsx"


class ReportExportError(RuntimeError):
    """A report could not be written to its destination."""


@dataclass(frozen=True)
class ReportSection:
    title: str
    headers: tuple[str, ...]
    rows: tuple[tuple[object, ...], ...]


@dataclass(frozen=True)
class ReportDocument:
    title: str
    generated_at: datetime
    references: tuple[str, ...]
    summary: tuple[tuple[str, object], ...]
    sections: tuple[ReportSection, ...]


def _format_timestamp(value: Optional[str]) -> str:
    return "" if value is None else datetime.fromisoformat(value).isoformat()


def _safe_name(value: object) -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-.")
    return normalized[:80] or "report"


def _duration_seconds(start: str, end: Optional[str]) -> float:
    started = datetime.fromisoformat(start)
    finished = datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
    return max((finished - started).total_seconds(), 0.0)


class MESReportingService:
    """Build and export MES reports from the authoritative production database."""

    def __init__(
        self,
        database: Database,
        *,
        output_directory: str | Path = Path("reports"),
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        self.database = database
        self.output_directory = Path(output_directory)
        self._clock = clock

    def build_customer_order_report(self, customer_order_id: str) -> ReportDocument:
        with self.database.read_connection() as connection:
            order = connection.execute(
                """
                SELECT order_row.*, customer.name AS customer_name,
                       customer.contact_information
                FROM mes_customer_orders AS order_row
                JOIN mes_customers AS customer
                    ON customer.customer_id = order_row.customer_id
                WHERE order_row.customer_order_id = ?
                """,
                (customer_order_id,),
            ).fetchone()
            if order is None:
                raise ValueError(f"unknown customer order: {customer_order_id}")
            work_orders = connection.execute(
                """
                SELECT line.variant, line.ordered_quantity AS line_quantity,
                       work.work_order_id, work.ordered_quantity,
                       work.planned_quantity, work.status, work.completion_at,
                       tracking.current_stage, tracking.production_start_at,
                       tracking.rejected_quantity, tracking.reworked_quantity,
                       tracking.scrapped_quantity
                FROM mes_customer_order_lines AS line
                LEFT JOIN mes_work_orders AS work
                    ON work.customer_order_id = line.customer_order_id
                    AND work.variant = line.variant
                LEFT JOIN mes_work_order_tracking AS tracking
                    ON tracking.work_order_id = work.work_order_id
                WHERE line.customer_order_id = ?
                ORDER BY line.line_number
                """,
                (customer_order_id,),
            ).fetchall()
            history = connection.execute(
                """
                SELECT from_status, to_status, changed_at, details_json
                FROM mes_customer_order_status_history
                WHERE customer_order_id = ? ORDER BY changed_at, history_id
                """,
                (customer_order_id,),
            ).fetchall()
            rows = []
            total_completed = 0
            for work in work_orders:
                completed = (
                    0
                    if work["work_order_id"] is None
                    else self._packaged_count(connection, work["work_order_id"])
                )
                total_completed += completed
                rows.append(
                    (
                        work["work_order_id"] or "",
                        work["variant"],
                        work["line_quantity"],
                        work["planned_quantity"] or 0,
                        completed,
                        work["rejected_quantity"] or 0,
                        work["reworked_quantity"] or 0,
                        work["scrapped_quantity"] or 0,
                        _format_timestamp(work["production_start_at"]),
                        _format_timestamp(work["completion_at"]),
                        work["current_stage"] or "Not scheduled",
                        work["status"] or "Not generated",
                    )
                )

        quantity_ordered = sum(row["line_quantity"] for row in work_orders)
        sections = (
            ReportSection(
                "Work order production",
                (
                    "Work order ID",
                    "Variant",
                    "Ordered",
                    "Planned",
                    "Packaged",
                    "Rejected",
                    "Reworked",
                    "Scrapped",
                    "Production start",
                    "Completion",
                    "Stage",
                    "Status",
                ),
                tuple(rows),
            ),
            ReportSection(
                "Customer order status history",
                ("Previous status", "New status", "Changed at", "Details"),
                tuple(
                    (
                        item["from_status"],
                        item["to_status"],
                        _format_timestamp(item["changed_at"]),
                        item["details_json"],
                    )
                    for item in history
                ),
            ),
        )
        return self._document(
            "Customer Order Report",
            (f"Customer order: {customer_order_id}",),
            (
                ("Customer", order["customer_name"]),
                ("Customer ID", order["customer_id"]),
                ("Contact details", order["contact_information"]),
                ("Created", _format_timestamp(order["created_at"])),
                ("Requested delivery", _format_timestamp(order["requested_delivery_at"])),
                ("Completed", _format_timestamp(order["completion_at"])),
                ("Priority", order["priority"]),
                ("Status", order["status"]),
                ("Ordered quantity", quantity_ordered),
                ("Successfully packaged", total_completed),
            ),
            sections,
        )

    def build_production_report(
        self,
        *,
        work_order_id: Optional[str] = None,
        customer_order_id: Optional[str] = None,
    ) -> ReportDocument:
        filters, parameters = self._work_order_filter(
            work_order_id, customer_order_id, "work"
        )
        with self.database.read_connection() as connection:
            work_orders = connection.execute(
                f"""
                SELECT work.work_order_id, work.customer_order_id,
                       work.variant, work.ordered_quantity, work.planned_quantity,
                       work.status, work.completion_at, tracking.current_stage,
                       tracking.production_start_at
                FROM mes_work_orders AS work
                JOIN mes_work_order_tracking AS tracking
                    ON tracking.work_order_id = work.work_order_id
                {filters}
                ORDER BY work.created_at, work.work_order_id
                """,
                parameters,
            ).fetchall()
            if not work_orders:
                raise ValueError("no production records match the requested report")
            work_by_id = {row["work_order_id"]: row for row in work_orders}
            order_ids = self._engine_order_rows(
                connection, tuple(work_by_id)
            )
            engine_rows = []
            interrupted_rows = []
            total_actual = 0
            for engine_order in order_ids:
                work = work_by_id[engine_order["work_order_id"]]
                packaged = self._engine_packaged_count(
                    connection, engine_order["engine_order_id"]
                )
                total_actual += packaged
                engine_rows.append(
                    (
                        engine_order["engine_order_id"],
                        engine_order["work_order_id"],
                        engine_order["customer_order_id"],
                        engine_order["variant"],
                        engine_order["engine_status"],
                        1,
                        packaged,
                        _format_timestamp(work["production_start_at"]),
                        (
                            _format_timestamp(engine_order["engine_updated_at"])
                            if engine_order["engine_status"] == "PACKAGED"
                            else ""
                        ),
                        work["current_stage"],
                    )
                )
                interruptions = connection.execute(
                    """
                    SELECT interruption_id, machine_id, reason, interrupted_at,
                           resolved_at, disposition
                    FROM machine_interruption_records
                    WHERE order_id = ?
                    ORDER BY interrupted_at, interruption_id
                    """,
                    (engine_order["engine_order_id"],),
                ).fetchall()
                for interruption in interruptions:
                    interrupted_rows.append(
                        (
                            engine_order["engine_order_id"],
                            interruption["interruption_id"],
                            interruption["machine_id"],
                            interruption["reason"],
                            _format_timestamp(interruption["interrupted_at"]),
                            _format_timestamp(interruption["resolved_at"]),
                            round(
                                _duration_seconds(
                                    interruption["interrupted_at"],
                                    interruption["resolved_at"],
                                ),
                                2,
                            ),
                            interruption["disposition"] or "",
                        )
                    )
            planned_total = sum(
                row["planned_quantity"] for row in work_orders
            )
        return self._document(
            "Production Report",
            self._report_references(work_orders),
            (
                ("Work orders", len(work_orders)),
                ("Planned target", planned_total),
                ("Packaged actual", total_actual),
                ("Interruptions", len(interrupted_rows)),
            ),
            (
                ReportSection(
                    "Production orders",
                    (
                        "Engine order ID",
                        "Work order ID",
                        "Customer order ID",
                        "Variant",
                        "Engine status",
                        "Work-order target",
                        "Packaged",
                        "Production start",
                        "Completion",
                        "Stage",
                    ),
                    tuple(engine_rows),
                ),
                ReportSection(
                    "Interruptions and delays",
                    (
                        "Engine order ID",
                        "Interruption ID",
                        "Machine",
                        "Reason",
                        "Interrupted",
                        "Resolved",
                        "Elapsed seconds",
                        "Disposition",
                    ),
                    tuple(interrupted_rows),
                ),
            ),
        )

    def build_product_variant_report(self) -> ReportDocument:
        with self.database.read_connection() as connection:
            work_orders = connection.execute(
                """
                SELECT work_order_id, variant, ordered_quantity, planned_quantity,
                       rejected_quantity, reworked_quantity, scrapped_quantity
                FROM mes_work_orders AS work
                JOIN mes_work_order_tracking AS tracking
                    USING (work_order_id)
                """
            ).fetchall()
            quantities = {
                variant.value: {
                    "ordered": 0,
                    "planned": 0,
                    "actual": 0,
                    "rejected": 0,
                    "reworked": 0,
                    "scrapped": 0,
                }
                for variant in LampVariant
            }
            for work in work_orders:
                values = quantities[work["variant"]]
                values["ordered"] += work["ordered_quantity"]
                values["planned"] += work["planned_quantity"]
                values["actual"] += self._packaged_count(
                    connection, work["work_order_id"]
                )
                values["rejected"] += work["rejected_quantity"]
                values["reworked"] += work["reworked_quantity"]
                values["scrapped"] += work["scrapped_quantity"]
        rows = tuple(
            (
                variant.value,
                *(quantities[variant.value][key] for key in (
                    "ordered",
                    "planned",
                    "actual",
                    "rejected",
                    "reworked",
                    "scrapped",
                )),
                self._percentage(
                    quantities[variant.value]["actual"],
                    quantities[variant.value]["planned"],
                ),
            )
            for variant in LampVariant
        )
        return self._document(
            "Product Variant Report",
            ("All variants",),
            (
                ("Variants reported", len(rows)),
                ("Successfully packaged", sum(row[3] for row in rows)),
            ),
            (
                ReportSection(
                    "Variant production and quality",
                    (
                        "Variant",
                        "Ordered",
                        "Planned",
                        "Packaged",
                        "Rejected",
                        "Reworked",
                        "Scrapped",
                        "Plan attainment %",
                    ),
                    rows,
                ),
            ),
        )

    def build_quality_report(
        self,
        *,
        work_order_id: Optional[str] = None,
        customer_order_id: Optional[str] = None,
    ) -> ReportDocument:
        filters, parameters = self._work_order_filter(
            work_order_id, customer_order_id, "work"
        )
        with self.database.read_connection() as connection:
            work_rows = connection.execute(
                f"SELECT work.work_order_id, work.customer_order_id, work.variant "
                f"FROM mes_work_orders AS work {filters}",
                parameters,
            ).fetchall()
            if not work_rows and (work_order_id or customer_order_id):
                raise ValueError("no quality records match the requested report")
            work_ids = tuple(row["work_order_id"] for row in work_rows)
            where, args = self._id_filter(work_ids, "work.work_order_id")
            component_inspections = connection.execute(
                f"""
                SELECT work.work_order_id, work.variant, batch.batch_id,
                       batch.component_type, inspection.inspection_id,
                       inspection.inspected_at, inspection.result,
                       inspection.defect_description, inspection.defect_reason
                FROM component_quality_inspections AS inspection
                JOIN component_batches AS batch
                    ON batch.batch_id = inspection.component_batch_id
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = batch.batch_id
                    AND job.job_type = 'COMPONENT'
                JOIN mes_engine_order_links AS link
                    ON link.engine_order_id = job.order_id
                JOIN mes_work_orders AS work
                    ON work.work_order_id = link.work_order_id
                {where}
                ORDER BY inspection.inspected_at, inspection.inspection_sequence
                """,
                args,
            ).fetchall()
            final_tests = connection.execute(
                f"""
                SELECT work.work_order_id, work.variant, test.test_id, test.lamp_id,
                       test.tested_at, test.outcome, test.defect_reason
                FROM final_test_records AS test
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = test.lamp_id AND job.job_type = 'ASSEMBLY'
                JOIN mes_engine_order_links AS link
                    ON link.engine_order_id = job.order_id
                JOIN mes_work_orders AS work
                    ON work.work_order_id = link.work_order_id
                {where}
                ORDER BY test.tested_at, test.test_sequence
                """,
                args,
            ).fetchall()
            component_rework = connection.execute(
                f"""
                SELECT work.work_order_id, work.variant, rework.rework_id,
                       rework.component_batch_id, rework.status, rework.defect_reason,
                       rework.repair_actions, rework.created_at, rework.completed_at
                FROM rework_records AS rework
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = rework.component_batch_id
                    AND job.job_type = 'COMPONENT'
                JOIN mes_engine_order_links AS link
                    ON link.engine_order_id = job.order_id
                JOIN mes_work_orders AS work
                    ON work.work_order_id = link.work_order_id
                {where}
                ORDER BY rework.created_at, rework.rework_id
                """,
                args,
            ).fetchall()
            component_scrap = connection.execute(
                f"""
                SELECT work.work_order_id, work.variant, scrap.scrap_id,
                       scrap.component_batch_id, scrap.reason, scrap.source,
                       scrap.scrapped_at
                FROM scrap_records AS scrap
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = scrap.component_batch_id
                    AND job.job_type = 'COMPONENT'
                JOIN mes_engine_order_links AS link
                    ON link.engine_order_id = job.order_id
                JOIN mes_work_orders AS work
                    ON work.work_order_id = link.work_order_id
                {where}
                ORDER BY scrap.scrapped_at, scrap.scrap_id
                """,
                args,
            ).fetchall()
        inspection_rows = [
            (
                "Component inspection",
                row["work_order_id"],
                row["variant"],
                row["inspection_id"],
                f"{row['component_type']} / {row['batch_id']}",
                row["result"],
                _format_timestamp(row["inspected_at"]),
                row["defect_reason"] or row["defect_description"],
            )
            for row in component_inspections
        ]
        inspection_rows.extend(
            (
                "Final test",
                row["work_order_id"],
                row["variant"],
                row["test_id"],
                row["lamp_id"],
                row["outcome"],
                _format_timestamp(row["tested_at"]),
                row["defect_reason"],
            )
            for row in final_tests
        )
        disposition_rows = [
            (
                "Rework",
                row["work_order_id"],
                row["variant"],
                row["rework_id"],
                row["component_batch_id"],
                row["status"],
                row["defect_reason"],
                row["repair_actions"],
                _format_timestamp(row["created_at"]),
                _format_timestamp(row["completed_at"]),
            )
            for row in component_rework
        ]
        disposition_rows.extend(
            (
                "Scrap",
                row["work_order_id"],
                row["variant"],
                row["scrap_id"],
                row["component_batch_id"],
                row["source"],
                row["reason"],
                "",
                _format_timestamp(row["scrapped_at"]),
                "",
            )
            for row in component_scrap
        )
        passed = sum(row[5] == "PASS" for row in inspection_rows)
        failed = len(inspection_rows) - passed
        return self._document(
            "Quality Report",
            self._report_references(work_rows),
            (
                ("Inspection and test records", len(inspection_rows)),
                ("Pass results", passed),
                ("Failure results", failed),
                ("Rework records", len(component_rework)),
                ("Scrap records", len(component_scrap)),
            ),
            (
                ReportSection(
                    "Inspection and final test history",
                    (
                        "Record type",
                        "Work order",
                        "Variant",
                        "Record ID",
                        "Item or component batch",
                        "Result",
                        "Recorded at",
                        "Defect reason",
                    ),
                    tuple(inspection_rows),
                ),
                ReportSection(
                    "Rework and scrap history",
                    (
                        "Disposition",
                        "Work order",
                        "Variant",
                        "Record ID",
                        "Component batch",
                        "Status or source",
                        "Defect or scrap reason",
                        "Repair actions",
                        "Created",
                        "Completed",
                    ),
                    tuple(disposition_rows),
                ),
            ),
        )

    def build_genealogy_report(
        self,
        *,
        lamp_id: Optional[str] = None,
        work_order_id: Optional[str] = None,
        customer_order_id: Optional[str] = None,
    ) -> ReportDocument:
        conditions = []
        parameters: list[object] = []
        if lamp_id is not None:
            conditions.append("genealogy.lamp_id = ?")
            parameters.append(lamp_id)
        if work_order_id is not None:
            conditions.append("genealogy.work_order_id = ?")
            parameters.append(work_order_id)
        if customer_order_id is not None:
            conditions.append("genealogy.customer_order_id = ?")
            parameters.append(customer_order_id)
        where = "" if not conditions else "WHERE " + " AND ".join(conditions)
        with self.database.read_connection() as connection:
            genealogy = connection.execute(
                f"""
                SELECT genealogy.*, work.variant AS work_variant
                FROM mes_product_genealogy AS genealogy
                JOIN mes_work_orders AS work
                    ON work.work_order_id = genealogy.work_order_id
                {where}
                ORDER BY genealogy.recorded_at, genealogy.lamp_id
                """,
                parameters,
            ).fetchall()
            if not genealogy:
                raise ValueError("no packaged genealogy records match the report")
            gene_rows = []
            history_rows = []
            for item in genealogy:
                gene_rows.append(
                    (
                        item["lamp_id"],
                        item["customer_order_id"],
                        item["work_order_id"],
                        item["engine_order_id"],
                        item["variant"],
                        item["aluminium_base_batch_id"],
                        item["adjustable_arm_batch_id"],
                        item["plastic_housing_batch_id"],
                        item["led_module_batch_id"],
                        item["assembly_record_id"],
                        item["final_test_record_id"],
                        item["packaging_record_id"],
                        _format_timestamp(item["recorded_at"]),
                    )
                )
                batch_ids = (
                    item["aluminium_base_batch_id"],
                    item["adjustable_arm_batch_id"],
                    item["plastic_housing_batch_id"],
                    item["led_module_batch_id"],
                )
                history_rows.extend(
                    self._genealogy_quality_rows(
                        connection, item["lamp_id"], batch_ids
                    )
                )
        references = tuple(
            sorted(
                {
                    f"Customer order: {item['customer_order_id']}"
                    for item in genealogy
                }
                | {
                    f"Work order: {item['work_order_id']}"
                    for item in genealogy
                }
            )
        )
        return self._document(
            "Product Genealogy Report",
            references,
            (
                ("Packaged lamps traced", len(gene_rows)),
                ("Quality and rework history entries", len(history_rows)),
            ),
            (
                ReportSection(
                    "Finished product genealogy",
                    (
                        "Lamp ID",
                        "Customer order",
                        "Work order",
                        "Engine order",
                        "Variant",
                        "Aluminium base batch",
                        "Adjustable arm batch",
                        "Plastic housing batch",
                        "LED module batch",
                        "Assembly record",
                        "Final test record",
                        "Packaging record",
                        "Recorded at",
                    ),
                    tuple(gene_rows),
                ),
                ReportSection(
                    "Quality, final test, rework, and scrap history",
                    (
                        "Lamp ID",
                        "Record type",
                        "Record ID",
                        "Component batch",
                        "Result or status",
                        "Defect or reason",
                        "Recorded at",
                    ),
                    tuple(history_rows),
                ),
            ),
        )

    def build_daily_production_report(
        self, day: Optional[date] = None
    ) -> ReportDocument:
        report_day = self._validate_date(day or self._clock().date())
        return self._build_period_report(report_day, report_day, "Daily Production Report")

    def build_weekly_production_report(
        self, week_of: Optional[date] = None
    ) -> ReportDocument:
        selected_day = self._validate_date(week_of or self._clock().date())
        start = selected_day - timedelta(days=selected_day.weekday())
        return self._build_period_report(
            start, start + timedelta(days=6), "Weekly Production Report"
        )

    def export(
        self,
        report_type: ReportType | str,
        file_format: ReportFormat | str,
        *,
        output_directory: str | Path | None = None,
        **filters: object,
    ) -> Path:
        try:
            selected_type = (
                report_type
                if isinstance(report_type, ReportType)
                else ReportType(str(report_type).lower())
            )
            selected_format = (
                file_format
                if isinstance(file_format, ReportFormat)
                else ReportFormat(str(file_format).lower().lstrip("."))
            )
        except ValueError as error:
            raise ValueError("unsupported MES report type or export format") from error
        builders = {
            ReportType.CUSTOMER_ORDER: self.build_customer_order_report,
            ReportType.PRODUCTION: self.build_production_report,
            ReportType.PRODUCT_VARIANT: self.build_product_variant_report,
            ReportType.QUALITY: self.build_quality_report,
            ReportType.GENEALOGY: self.build_genealogy_report,
            ReportType.DAILY_PRODUCTION: self.build_daily_production_report,
            ReportType.WEEKLY_PRODUCTION: self.build_weekly_production_report,
        }
        document = builders[selected_type](**filters)
        scope = "-".join(document.references) if document.references else document.title
        return self._write(document, selected_format, scope, output_directory)

    def export_customer_order_report(
        self, customer_order_id: str, file_format: ReportFormat | str = ReportFormat.PDF
    ) -> Path:
        return self.export(
            ReportType.CUSTOMER_ORDER, file_format, customer_order_id=customer_order_id
        )

    def export_production_report(
        self,
        file_format: ReportFormat | str = ReportFormat.PDF,
        *,
        work_order_id: Optional[str] = None,
        customer_order_id: Optional[str] = None,
    ) -> Path:
        return self.export(
            ReportType.PRODUCTION,
            file_format,
            work_order_id=work_order_id,
            customer_order_id=customer_order_id,
        )

    def export_product_variant_report(
        self, file_format: ReportFormat | str = ReportFormat.PDF
    ) -> Path:
        return self.export(ReportType.PRODUCT_VARIANT, file_format)

    def export_quality_report(
        self,
        file_format: ReportFormat | str = ReportFormat.PDF,
        *,
        work_order_id: Optional[str] = None,
        customer_order_id: Optional[str] = None,
    ) -> Path:
        return self.export(
            ReportType.QUALITY,
            file_format,
            work_order_id=work_order_id,
            customer_order_id=customer_order_id,
        )

    def export_genealogy_report(
        self,
        file_format: ReportFormat | str = ReportFormat.PDF,
        *,
        lamp_id: Optional[str] = None,
        work_order_id: Optional[str] = None,
        customer_order_id: Optional[str] = None,
    ) -> Path:
        return self.export(
            ReportType.GENEALOGY,
            file_format,
            lamp_id=lamp_id,
            work_order_id=work_order_id,
            customer_order_id=customer_order_id,
        )

    def export_daily_production_report(
        self,
        day: Optional[date] = None,
        file_format: ReportFormat | str = ReportFormat.PDF,
    ) -> Path:
        return self.export(ReportType.DAILY_PRODUCTION, file_format, day=day)

    def export_weekly_production_report(
        self,
        week_of: Optional[date] = None,
        file_format: ReportFormat | str = ReportFormat.PDF,
    ) -> Path:
        return self.export(
            ReportType.WEEKLY_PRODUCTION, file_format, week_of=week_of
        )

    def _build_period_report(
        self, start: date, end: date, title: str
    ) -> ReportDocument:
        start_value = datetime.combine(start, time.min, timezone.utc).isoformat()
        end_value = datetime.combine(
            end + timedelta(days=1), time.min, timezone.utc
        ).isoformat()
        with self.database.read_connection() as connection:
            targets = self._daily_target_values(connection, start_value, end_value)
            actuals = self._daily_packaged_values(connection, start_value, end_value)
            quality = self._daily_quality_values(connection, start_value, end_value)
            rework = self._daily_rework_values(connection, start_value, end_value)
            scraps = self._daily_scrap_values(connection, start_value, end_value)
            interruptions = connection.execute(
                """
                SELECT substr(interruption.interrupted_at, 1, 10) AS report_day,
                       work.variant, interruption.interrupted_at,
                       interruption.resolved_at
                FROM machine_interruption_records AS interruption
                JOIN mes_engine_order_links AS link
                    ON link.engine_order_id = interruption.order_id
                JOIN mes_work_orders AS work
                    ON work.work_order_id = link.work_order_id
                WHERE interruption.interrupted_at >= ?
                    AND interruption.interrupted_at < ?
                """,
                (start_value, end_value),
            ).fetchall()
        downtime: dict[tuple[str, str], float] = {}
        for interruption in interruptions:
            key = (interruption["report_day"], interruption["variant"])
            downtime[key] = downtime.get(key, 0.0) + _duration_seconds(
                interruption["interrupted_at"], interruption["resolved_at"]
            )

        days = tuple(
            start + timedelta(days=offset)
            for offset in range((end - start).days + 1)
        )
        rows = []
        for day in days:
            day_key = day.isoformat()
            for variant in LampVariant:
                key = (day_key, variant.value)
                target = targets.get(key, 0)
                actual = actuals.get(key, 0)
                passed, failed = quality.get(key, (0, 0))
                rows.append(
                    (
                        day_key,
                        variant.value,
                        target,
                        actual,
                        passed,
                        failed,
                        rework.get(key, 0),
                        scraps.get(key, 0),
                        round(downtime.get(key, 0.0), 2),
                        self._percentage(passed, passed + failed),
                    )
                )
        return self._document(
            title,
            (f"Period: {start.isoformat()} through {end.isoformat()}",),
            (
                ("Planned target", sum(row[2] for row in rows)),
                ("Packaged output", sum(row[3] for row in rows)),
                ("Quality failures", sum(row[5] for row in rows)),
                ("Rework records", sum(row[6] for row in rows)),
                ("Scrap records", sum(row[7] for row in rows)),
                ("Downtime seconds", round(sum(row[8] for row in rows), 2)),
            ),
            (
                ReportSection(
                    "Output, variant mix, quality, and downtime",
                    (
                        "Date",
                        "Variant",
                        "Planned target",
                        "Packaged actual",
                        "Quality passes",
                        "Quality failures",
                        "Rework",
                        "Scrap",
                        "Downtime seconds",
                        "Quality yield %",
                    ),
                    tuple(rows),
                ),
            ),
        )

    def _daily_target_values(
        self, connection: sqlite3.Connection, start: str, end: str
    ) -> dict[tuple[str, str], int]:
        rows = connection.execute(
            """
            SELECT substr(created_at, 1, 10) AS report_day, variant,
                   SUM(planned_quantity) AS target
            FROM mes_work_orders
            WHERE created_at >= ? AND created_at < ?
            GROUP BY report_day, variant
            """,
            (start, end),
        ).fetchall()
        return {(row["report_day"], row["variant"]): row["target"] for row in rows}

    def _daily_packaged_values(
        self, connection: sqlite3.Connection, start: str, end: str
    ) -> dict[tuple[str, str], int]:
        rows = connection.execute(
            """
            SELECT substr(package.packaged_at, 1, 10) AS report_day,
                   package.variant, COUNT(DISTINCT package.lamp_id) AS actual
            FROM packaging_records AS package
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = package.lamp_id AND job.job_type = 'ASSEMBLY'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            WHERE package.packaged_at >= ? AND package.packaged_at < ?
            GROUP BY report_day, package.variant
            """,
            (start, end),
        ).fetchall()
        return {(row["report_day"], row["variant"]): row["actual"] for row in rows}

    def _daily_quality_values(
        self, connection: sqlite3.Connection, start: str, end: str
    ) -> dict[tuple[str, str], tuple[int, int]]:
        result: dict[tuple[str, str], list[int]] = {}
        component_rows = connection.execute(
            """
            SELECT substr(inspection.inspected_at, 1, 10) AS report_day,
                   work.variant, inspection.result
            FROM component_quality_inspections AS inspection
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = inspection.component_batch_id
                AND job.job_type = 'COMPONENT'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            JOIN mes_work_orders AS work
                ON work.work_order_id = link.work_order_id
            WHERE inspection.inspected_at >= ? AND inspection.inspected_at < ?
            """,
            (start, end),
        ).fetchall()
        final_rows = connection.execute(
            """
            SELECT substr(test.tested_at, 1, 10) AS report_day,
                   work.variant, test.outcome
            FROM final_test_records AS test
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = test.lamp_id AND job.job_type = 'ASSEMBLY'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            JOIN mes_work_orders AS work
                ON work.work_order_id = link.work_order_id
            WHERE test.tested_at >= ? AND test.tested_at < ?
            """,
            (start, end),
        ).fetchall()
        for column, rows in (("result", component_rows), ("outcome", final_rows)):
            for row in rows:
                counts = result.setdefault(
                    (row["report_day"], row["variant"]), [0, 0]
                )
                counts[0 if row[column] == "PASS" else 1] += 1
        return {key: (value[0], value[1]) for key, value in result.items()}

    def _daily_rework_values(
        self, connection: sqlite3.Connection, start: str, end: str
    ) -> dict[tuple[str, str], int]:
        component = connection.execute(
            """
            SELECT substr(rework.created_at, 1, 10) AS report_day,
                   work.variant, COUNT(*) AS quantity
            FROM rework_records AS rework
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = rework.component_batch_id
                AND job.job_type = 'COMPONENT'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            JOIN mes_work_orders AS work
                ON work.work_order_id = link.work_order_id
            WHERE rework.created_at >= ? AND rework.created_at < ?
            GROUP BY report_day, work.variant
            """,
            (start, end),
        ).fetchall()
        final = connection.execute(
            """
            SELECT substr(test.tested_at, 1, 10) AS report_day,
                   work.variant, COUNT(*) AS quantity
            FROM final_test_records AS test
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = test.lamp_id AND job.job_type = 'ASSEMBLY'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            JOIN mes_work_orders AS work
                ON work.work_order_id = link.work_order_id
            WHERE test.tested_at >= ? AND test.tested_at < ?
                AND test.outcome = 'REWORK_REQUIRED'
            GROUP BY report_day, work.variant
            """,
            (start, end),
        ).fetchall()
        values: dict[tuple[str, str], int] = {}
        for row in (*component, *final):
            key = (row["report_day"], row["variant"])
            values[key] = values.get(key, 0) + row["quantity"]
        return values

    def _daily_scrap_values(
        self, connection: sqlite3.Connection, start: str, end: str
    ) -> dict[tuple[str, str], int]:
        rows = connection.execute(
            """
            SELECT substr(scrap.scrapped_at, 1, 10) AS report_day,
                   work.variant, COUNT(*) AS quantity
            FROM scrap_records AS scrap
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = scrap.component_batch_id
                AND job.job_type = 'COMPONENT'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            JOIN mes_work_orders AS work
                ON work.work_order_id = link.work_order_id
            WHERE scrap.scrapped_at >= ? AND scrap.scrapped_at < ?
            GROUP BY report_day, work.variant
            """,
            (start, end),
        ).fetchall()
        final_rows = connection.execute(
            """
            SELECT substr(test.tested_at, 1, 10) AS report_day,
                   work.variant, COUNT(*) AS quantity
            FROM final_test_records AS test
            JOIN machine_runtime_jobs AS job
                ON job.subject_id = test.lamp_id AND job.job_type = 'ASSEMBLY'
            JOIN mes_engine_order_links AS link
                ON link.engine_order_id = job.order_id
            JOIN mes_work_orders AS work
                ON work.work_order_id = link.work_order_id
            WHERE test.tested_at >= ? AND test.tested_at < ?
                AND test.outcome = 'SCRAP_REQUIRED'
            GROUP BY report_day, work.variant
            """,
            (start, end),
        ).fetchall()
        values: dict[tuple[str, str], int] = {}
        for row in (*rows, *final_rows):
            key = (row["report_day"], row["variant"])
            values[key] = values.get(key, 0) + row["quantity"]
        return values

    @staticmethod
    def _genealogy_quality_rows(
        connection: sqlite3.Connection, lamp_id: str, batch_ids: Sequence[str]
    ) -> list[tuple[object, ...]]:
        placeholders = ",".join("?" for _ in batch_ids)
        inspections = connection.execute(
            f"""
            SELECT inspection_id, component_batch_id, result, defect_reason,
                   defect_description, inspected_at
            FROM component_quality_inspections
            WHERE component_batch_id IN ({placeholders})
            ORDER BY inspected_at, inspection_sequence
            """,
            tuple(batch_ids),
        ).fetchall()
        histories = [
            (
                lamp_id,
                "Component inspection",
                row["inspection_id"],
                row["component_batch_id"],
                row["result"],
                row["defect_reason"] or row["defect_description"],
                _format_timestamp(row["inspected_at"]),
            )
            for row in inspections
        ]
        reworks = connection.execute(
            f"""
            SELECT rework_id, component_batch_id, status, defect_reason,
                   created_at
            FROM rework_records
            WHERE component_batch_id IN ({placeholders})
            ORDER BY created_at, rework_id
            """,
            tuple(batch_ids),
        ).fetchall()
        histories.extend(
            (
                lamp_id,
                "Component rework",
                row["rework_id"],
                row["component_batch_id"],
                row["status"],
                row["defect_reason"],
                _format_timestamp(row["created_at"]),
            )
            for row in reworks
        )
        scraps = connection.execute(
            f"""
            SELECT scrap_id, component_batch_id, reason, scrapped_at
            FROM scrap_records
            WHERE component_batch_id IN ({placeholders})
            ORDER BY scrapped_at, scrap_id
            """,
            tuple(batch_ids),
        ).fetchall()
        histories.extend(
            (
                lamp_id,
                "Component scrap",
                row["scrap_id"],
                row["component_batch_id"],
                "SCRAPPED",
                row["reason"],
                _format_timestamp(row["scrapped_at"]),
            )
            for row in scraps
        )
        tests = connection.execute(
            """
            SELECT test_id, outcome, defect_reason, tested_at
            FROM final_test_records WHERE lamp_id = ?
            ORDER BY test_sequence
            """,
            (lamp_id,),
        ).fetchall()
        histories.extend(
            (
                lamp_id,
                "Final test",
                row["test_id"],
                "",
                row["outcome"],
                row["defect_reason"],
                _format_timestamp(row["tested_at"]),
            )
            for row in tests
        )
        return histories

    @staticmethod
    def _work_order_filter(
        work_order_id: Optional[str],
        customer_order_id: Optional[str],
        alias: str,
    ) -> tuple[str, tuple[object, ...]]:
        conditions = []
        parameters: list[object] = []
        if work_order_id is not None:
            conditions.append(f"{alias}.work_order_id = ?")
            parameters.append(work_order_id)
        if customer_order_id is not None:
            conditions.append(f"{alias}.customer_order_id = ?")
            parameters.append(customer_order_id)
        where = "" if not conditions else "WHERE " + " AND ".join(conditions)
        return where, tuple(parameters)

    @staticmethod
    def _id_filter(
        work_order_ids: Sequence[str], column: str
    ) -> tuple[str, tuple[object, ...]]:
        if not work_order_ids:
            return "WHERE 0", ()
        placeholders = ",".join("?" for _ in work_order_ids)
        return f"WHERE {column} IN ({placeholders})", tuple(work_order_ids)

    @staticmethod
    def _engine_order_rows(
        connection: sqlite3.Connection, work_order_ids: Sequence[str]
    ) -> tuple[sqlite3.Row, ...]:
        placeholders = ",".join("?" for _ in work_order_ids)
        return tuple(
            connection.execute(
                f"""
                SELECT link.engine_order_id, link.work_order_id,
                       link.customer_order_id, production.variant,
                       production.status AS engine_status,
                       production.updated_at AS engine_updated_at
                FROM mes_engine_order_links AS link
                JOIN production_orders AS production
                    ON production.order_id = link.engine_order_id
                WHERE link.work_order_id IN ({placeholders})
                ORDER BY production.requested_at, production.order_id
                """,
                tuple(work_order_ids),
            ).fetchall()
        )

    @staticmethod
    def _packaged_count(connection: sqlite3.Connection, work_order_id: str) -> int:
        return int(
            connection.execute(
                """
                SELECT COUNT(DISTINCT package.lamp_id)
                FROM mes_engine_order_links AS link
                JOIN machine_runtime_jobs AS job
                    ON job.order_id = link.engine_order_id
                    AND job.job_type = 'ASSEMBLY'
                JOIN packaging_records AS package
                    ON package.lamp_id = job.subject_id
                WHERE link.work_order_id = ?
                """,
                (work_order_id,),
            ).fetchone()[0]
        )

    @staticmethod
    def _engine_packaged_count(
        connection: sqlite3.Connection, engine_order_id: str
    ) -> int:
        return int(
            connection.execute(
                """
                SELECT COUNT(DISTINCT package.lamp_id)
                FROM machine_runtime_jobs AS job
                JOIN packaging_records AS package
                    ON package.lamp_id = job.subject_id
                WHERE job.order_id = ? AND job.job_type = 'ASSEMBLY'
                """,
                (engine_order_id,),
            ).fetchone()[0]
        )

    @staticmethod
    def _report_references(rows: Iterable[sqlite3.Row]) -> tuple[str, ...]:
        customer_ids = sorted({row["customer_order_id"] for row in rows})
        work_ids = sorted({row["work_order_id"] for row in rows})
        return tuple(
            [*(f"Customer order: {item}" for item in customer_ids),
             *(f"Work order: {item}" for item in work_ids)]
        )

    def _document(
        self,
        title: str,
        references: tuple[str, ...],
        summary: tuple[tuple[str, object], ...],
        sections: tuple[ReportSection, ...],
    ) -> ReportDocument:
        generated_at = self._clock()
        if generated_at.tzinfo is None or generated_at.utcoffset() is None:
            raise ValueError("report generation clock must be timezone-aware")
        return ReportDocument(
            title=title,
            generated_at=generated_at.astimezone(timezone.utc),
            references=references,
            summary=summary,
            sections=sections,
        )

    def _write(
        self,
        document: ReportDocument,
        file_format: ReportFormat,
        scope: str,
        output_directory: str | Path | None = None,
    ) -> Path:
        if output_directory is not None and not str(output_directory).strip():
            raise ReportExportError("report save location must not be empty")
        destination_directory = (
            self.output_directory
            if output_directory is None
            else Path(output_directory).expanduser()
        )
        try:
            if destination_directory.exists() and not destination_directory.is_dir():
                raise NotADirectoryError("path exists but is not a folder")
            destination_directory.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as error:
            raise ReportExportError(
                f"invalid report save location '{destination_directory}': {error}"
            ) from error
        suffix = file_format.value
        filename = (
            f"{_safe_name(document.title)}-{_safe_name(scope)}.{suffix}"
        )
        destination = destination_directory / filename
        temporary = destination_directory / f".{uuid4().hex}.{suffix}"
        try:
            if file_format is ReportFormat.CSV:
                self._write_csv(document, temporary)
            elif file_format is ReportFormat.XLSX:
                self._write_xlsx(document, temporary)
            else:
                self._write_pdf(document, temporary)
            temporary.replace(destination)
        except (OSError, ValueError) as error:
            raise ReportExportError(
                f"could not export {file_format.value.upper()} report to "
                f"{destination}; verify the save location is writable: {error}"
            ) from error
        finally:
            if temporary.exists():
                temporary.unlink()
        return destination

    @staticmethod
    def _write_csv(document: ReportDocument, path: Path) -> None:
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow((PROJECT_NAME,))
            writer.writerow((document.title,))
            writer.writerow(("Generated at", document.generated_at.isoformat()))
            for reference in document.references:
                writer.writerow(("Reference", reference))
            writer.writerow(())
            writer.writerow(("Summary",))
            for label, value in document.summary:
                writer.writerow((label, value))
            for section in document.sections:
                writer.writerow(())
                writer.writerow((section.title,))
                writer.writerow(section.headers)
                writer.writerows(section.rows)

    @staticmethod
    def _write_xlsx(document: ReportDocument, path: Path) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "MES Report"
        sheet.append((PROJECT_NAME,))
        sheet.append((document.title,))
        sheet.append(("Generated at", document.generated_at.isoformat()))
        for reference in document.references:
            sheet.append(("Reference", reference))
        sheet.append(())
        sheet.append(("Summary",))
        for label, value in document.summary:
            sheet.append((label, value))
        for section in document.sections:
            sheet.append(())
            sheet.append((section.title,))
            header_row = sheet.max_row + 1
            sheet.append(section.headers)
            for row in section.rows:
                sheet.append(tuple("" if value is None else value for value in row))
            for cell in sheet[header_row]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="24476B")
                cell.alignment = Alignment(wrap_text=True, vertical="top")
        for column in sheet.columns:
            letter = column[0].column_letter
            sheet.column_dimensions[letter].width = min(
                max(
                    len(str(cell.value or ""))
                    for cell in column
                    if cell.value is not None
                )
                + 2,
                44,
            )
        sheet.freeze_panes = "A2"
        workbook.save(path)

    @staticmethod
    def _write_pdf(document: ReportDocument, path: Path) -> None:
        page_size = landscape(A4)
        page_width, _ = page_size
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle(
            "MESReportTitle",
            parent=styles["Title"],
            alignment=TA_CENTER,
            textColor=colors.HexColor("#183B5B"),
            fontSize=17,
            spaceAfter=6,
        )
        subtitle_style = ParagraphStyle(
            "MESReportSubtitle",
            parent=styles["Heading2"],
            textColor=colors.HexColor("#24476B"),
            fontSize=11,
            spaceBefore=8,
            spaceAfter=5,
        )
        body_style = ParagraphStyle(
            "MESReportBody",
            parent=styles["BodyText"],
            fontSize=8,
            leading=10,
        )
        cell_style = ParagraphStyle(
            "MESReportCell",
            parent=body_style,
            fontSize=6.5,
            leading=8,
            wordWrap="CJK",
        )
        story = [
            Paragraph(escape(PROJECT_NAME), title_style),
            Paragraph(escape(document.title), subtitle_style),
            Paragraph(
                f"Generated: {escape(document.generated_at.isoformat())}",
                body_style,
            ),
        ]
        for reference in document.references:
            story.append(Paragraph(escape(reference), body_style))
        story.extend((Spacer(1, 3 * mm), Paragraph("Production and quality summary", subtitle_style)))
        summary_data = [
            [
                Paragraph(escape(str(label)), body_style),
                Paragraph(escape(str(value)), body_style),
            ]
            for label, value in document.summary
        ]
        if summary_data:
            summary_table = Table(
                summary_data,
                colWidths=(page_width * 0.32, page_width * 0.58),
                hAlign="LEFT",
            )
            summary_table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#E8EFF5")),
                        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#B7C5D1")),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 5),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ]
                )
            )
            story.extend((summary_table, Spacer(1, 4 * mm)))

        available_width = page_width - 24 * mm
        for index, section in enumerate(document.sections):
            if index:
                story.append(Spacer(1, 4 * mm))
            story.append(Paragraph(escape(section.title), subtitle_style))
            if not section.rows:
                story.append(Paragraph("No persisted records for this section.", body_style))
                continue
            values = [section.headers, *section.rows]
            table_data = [
                [
                    Paragraph(escape("" if value is None else str(value)), cell_style)
                    for value in row
                ]
                for row in values
            ]
            table = Table(
                table_data,
                colWidths=[available_width / len(section.headers)] * len(section.headers),
                repeatRows=1,
                splitByRow=1,
                hAlign="LEFT",
            )
            table.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#24476B")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                        ("GRID", (0, 0), (-1, -1), 0.3, colors.HexColor("#AAB8C4")),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
                            colors.white,
                            colors.HexColor("#F3F6F8"),
                        ]),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 3),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                        ("TOPPADDING", (0, 0), (-1, -1), 3),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ]
                )
            )
            story.extend((table, Spacer(1, 3 * mm)))

        def footer(canvas, doc) -> None:
            canvas.saveState()
            canvas.setFont("Helvetica", 8)
            canvas.setFillColor(colors.HexColor("#526578"))
            canvas.drawRightString(page_width - 12 * mm, 8 * mm, f"Page {doc.page}")
            canvas.restoreState()

        document_template = SimpleDocTemplate(
            str(path),
            pagesize=page_size,
            rightMargin=12 * mm,
            leftMargin=12 * mm,
            topMargin=12 * mm,
            bottomMargin=15 * mm,
            title=document.title,
            author=PROJECT_NAME,
        )
        document_template.build(story, onFirstPage=footer, onLaterPages=footer)

    @staticmethod
    def _percentage(numerator: int, denominator: int) -> str:
        return "0.00%" if denominator == 0 else f"{100 * numerator / denominator:.2f}%"

    @staticmethod
    def _validate_date(value: date) -> date:
        if not isinstance(value, date) or isinstance(value, datetime):
            raise ValueError("report period must be a calendar date")
        return value
