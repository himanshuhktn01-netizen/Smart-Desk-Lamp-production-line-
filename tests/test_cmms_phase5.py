"""CMMS dashboard, history and reporting acceptance tests."""

from __future__ import annotations

import csv
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from CMMS.controllers.maintenance_controller import MaintenanceController
from CMMS.database import MaintenanceDatabase
from CMMS.repositories.maintenance_repository import MaintenanceRepository
from CMMS.reporting import (
    REPORT_TITLES,
    build_maintenance_report,
    export_maintenance_report,
)
from CMMS.services.maintenance_service import MaintenanceService


FIXED_TIME = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def _service(tmp_path: Path) -> MaintenanceService:
    return MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
        clock=lambda: FIXED_TIME,
    )


def test_dashboard_kpis_and_analytics_match_persisted_records(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.run_preventive_scheduler(0)
    service.create_spare_part(
        part_id="PHASE5-LOW",
        name="Low stock filter part",
        on_hand=1,
        minimum_stock=1,
        actor_id="test",
    )

    snapshot = service.dashboard_snapshot(0)
    orders = service.list_work_orders()
    assert snapshot["dashboard_kpis"]["registered_machines"] == len(
        service.list_machines()
    ) == 7
    assert snapshot["dashboard_kpis"]["open_maintenance_work_orders"] == sum(
        order.status.value in {"OPEN", "IN_PROGRESS", "ON_HOLD"}
        for order in orders
    )
    assert snapshot["dashboard_kpis"]["low_stock_spare_parts"] == len(
        service.low_stock_parts()
    ) == 1
    assert snapshot["analytics"]["preventive"]["scheduled"] == sum(
        order.work_type.value == "PREVENTIVE"
        and order.scheduled_simulation_seconds is not None
        and order.scheduled_simulation_seconds <= 0
        and order.status.value != "CANCELLED"
        for order in orders
    )
    assert snapshot["analytics"]["corrective"]["mttr_minutes"] is None
    assert "simulated factory time" in snapshot["analytics"]["definitions"][
        "time_bases"
    ]

    repeated = service.dashboard_snapshot(0)
    first_ids = [
        item["notification_id"] for item in snapshot["notifications"]
    ]
    assert [
        item["notification_id"] for item in repeated["notifications"]
    ] == first_ids
    assert len(first_ids) == len(set(first_ids))

    controller = MaintenanceController(service)
    live = controller.dashboard_snapshot(
        {machine.machine_id: ("Maintenance" if machine.machine_id == "M01" else "Idle")
         for machine in service.list_machines()},
        simulation_seconds=0,
    )
    assert live["dashboard_kpis"]["machines_under_maintenance"] == 1


def test_notifications_follow_persisted_corrective_and_overdue_state(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.create_corrective_request(
        machine_id="M07",
        summary="Inspect packaging guard",
        reported_by="operator",
        actor_id="operator",
    )
    service.run_preventive_scheduler(0)
    service.dashboard_snapshot(10 * 24 * 60 * 60)

    snapshot = service.dashboard_snapshot(10 * 24 * 60 * 60)
    statuses = {item["status"] for item in snapshot["notifications"]}
    assert "CORRECTIVE_REQUEST" in statuses
    assert "OVERDUE" in statuses


def test_machine_history_includes_work_order_and_audit_records_and_filters(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    order = service.create_corrective_work_order(
        machine_id="M03",
        summary="Replace worn guide",
        description="Corrective inspection",
        priority="HIGH",
        actor_id="operator",
    )
    service.create_corrective_work_order(
        machine_id="M04",
        summary="Check sensor",
        actor_id="operator",
    )

    history = service.machine_maintenance_history(
        machine_id="M03",
        work_type="CORRECTIVE",
    )
    assert any(
        item["event_type"] == "WORK_ORDER"
        and item["work_order_id"] == order.work_order_id
        for item in history
    )
    assert any(
        item["event_type"] == "AUDIT_EVENT"
        and item["work_order_id"] == order.work_order_id
        for item in history
    )
    assert all(item.get("machine_id") == "M03" for item in history)
    assert all(item.get("maintenance_downtime") == "Not recorded" for item in history)
    preventive_history = service.machine_maintenance_history(
        machine_id="M03",
        work_type="PREVENTIVE",
    )
    assert not any(
        item.get("event_type") == "WORK_ORDER"
        for item in preventive_history
    )
    with pytest.raises(ValueError, match="after"):
        service.machine_maintenance_history(
            start_date="2026-12-04",
            end_date="2026-12-03",
        )


@pytest.mark.parametrize("report_type", tuple(REPORT_TITLES))
def test_empty_reports_export_to_csv_and_paginated_pdf(
    application: QApplication,
    tmp_path: Path,
    report_type: str,
) -> None:
    database = MaintenanceDatabase(
        tmp_path / "empty-cmms.db",
        production_database_path=tmp_path / "empty-production.db",
    )
    records = MaintenanceRepository(database).reporting_records()
    assert records["work_orders"] == ()
    assert records["corrective_requests"] == ()
    assert records["spare_parts"] == ()
    report = build_maintenance_report(
        records,
        report_type,
        simulation_seconds=0,
        generated_at=FIXED_TIME,
    )
    csv_path = export_maintenance_report(
        report, tmp_path / f"{report_type}.csv"
    )
    pdf_path = export_maintenance_report(
        report, tmp_path / f"{report_type}.pdf"
    )

    with csv_path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.reader(file))
    assert rows[0] == ["Report", report.title]
    assert rows[1] == ["Generated UTC", FIXED_TIME.isoformat()]
    assert list(report.columns) in rows
    assert pdf_path.read_bytes().startswith(b"%PDF-")
    assert pdf_path.stat().st_size > 1000


def test_populated_report_uses_actual_work_orders_and_date_filters(
    application: QApplication,
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    order = service.create_corrective_work_order(
        machine_id="M02",
        summary="Replace bearing",
        description="Bearing inspection and repair",
        actor_id="operator",
    )
    part = service.create_spare_part(
        part_id="PHASE5-USED",
        name="Used test spare",
        on_hand=3,
        minimum_stock=1,
        compatible_machine_ids=("M02",),
        actor_id="operator",
    )
    reservation = service.reserve_spare_part(
        order.work_order_id,
        part.part_id,
        2,
        actor_id="operator",
    )
    service.consume_spare_part(
        reservation.reservation_id,
        actor_id="technician",
        notes="Installed on M02",
    )
    report = build_maintenance_report(
        service.reporting_records(),
        "corrective",
        simulation_seconds=0,
        generated_at=FIXED_TIME,
        start_date="2026-12-03",
        end_date="2026-12-03",
        machine_id="M02",
    )
    assert report.rows
    assert report.rows[0][0] == order.work_order_id
    assert report.rows[0][1].startswith("M02")
    assert report.summary[0] == ("Corrective work orders", "1")
    csv_path = export_maintenance_report(report, tmp_path / "populated.csv")
    with csv_path.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.reader(file))
    assert any(order.work_order_id in row for row in rows)

    parts_report = build_maintenance_report(
        service.reporting_records(),
        "spare_parts",
        simulation_seconds=0,
        machine_id="M02",
        work_order_id=order.work_order_id,
    )
    assert any(
        row[0] == "CONSUMPTION" and row[1] == "PHASE5-USED" and row[5] == "2"
        for row in parts_report.rows
    )

    empty_range = build_maintenance_report(
        service.reporting_records(),
        "corrective",
        simulation_seconds=0,
        start_date="2026-12-04",
        end_date="2026-12-05",
    )
    assert empty_range.rows == ()
    assert "No data" in dict(empty_range.summary).get(
        "Mean actual corrective duration (MTTR)", "No data"
    )
