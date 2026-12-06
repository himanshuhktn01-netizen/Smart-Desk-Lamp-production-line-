import csv
from datetime import datetime, timedelta, timezone

from openpyxl import load_workbook
import pytest

from lampline.core.engine import ProductionEngine
from lampline.core.models import LampVariant
from lampline.mes import CustomerPriority, MESService
from lampline.production.final_testing import FinalTestOutcome, OperationTestResult
from lampline.production.quality import InspectionOutcome
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.reporting import (
    MESReportingService,
    ReportExportError,
    ReportFormat,
    ReportType,
)
from lampline.storage.database import Database
from lampline.work_orders import WorkOrderStatus


FIXED_TIME = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def fixed_clock():
    return lambda: FIXED_TIME


def create_order_service(tmp_path, *, ordered=1, planned=None):
    database = Database(tmp_path / "task3.db")
    engine = ProductionEngine(database, clock=fixed_clock())
    engine.inventory.receive_material("Assembly material", 100, unit="unit")
    engine.inventory.set_bom_requirements(
        "assembly:Basic", {"Assembly material": 1}
    )
    engine.inventory.set_bom_requirements(
        "packaging:Basic", {"Assembly material": 1}
    )
    engine.final_testing.configure_criteria(
        LampVariant.BASIC,
        {
            operation.name: {"variant": "Basic", "operation": operation.name}
            for operation in PRODUCTION_CONFIGURATION.station("M06").operations
        },
    )
    engine.set_simulation_speed(1)
    service = MESService(
        database,
        engine,
        clock=fixed_clock(),
        reports_directory=tmp_path / "reports",
    )
    customer = service.create_customer(
        "Project Customer",
        {"email": "customer@example.test", "phone": "555-0101"},
        customer_id="customer-task3",
        created_at=FIXED_TIME,
    )
    order = service.create_customer_order(
        customer.customer_id,
        FIXED_TIME + timedelta(days=7),
        [{"variant": LampVariant.BASIC, "quantity": ordered}],
        customer_order_id="customer-order-task3",
        created_at=FIXED_TIME,
        priority=CustomerPriority.HIGH,
    )
    service.confirm_customer_order(order.customer_order_id)
    (work_order,) = service.generate_work_orders(order.customer_order_id)
    service.work_orders.set_planned_quantity(
        work_order.work_order_id, ordered if planned is None else planned
    )
    service.add_confirmed_work_order_to_queue(
        work_order.work_order_id, authorized=True
    )
    engine_order_ids = service.release_work_order(
        work_order.work_order_id, authorized=True
    )
    return database, engine, service, order, work_order, engine_order_ids


def passing_final_results():
    return {
        operation.name: OperationTestResult(
            measured_values={"measured": "pass"},
            passed=True,
        )
        for operation in PRODUCTION_CONFIGURATION.station("M06").operations
    }


def finish_production(engine, service, *, include_rework=False):
    engine.start()
    engine.advance(100)
    pending = engine.pending_component_inspections()
    if include_rework:
        repaired = pending[0]
        engine.submit_component_inspection(
            repaired.batch_id,
            InspectionOutcome.REWORK_REQUIRED,
            defect_description="Fit outside tolerance",
            defect_reason="Measured fit defect",
            repairable=True,
        )
        engine.complete_component_rework(repaired.batch_id, "Corrected fit")
        engine.submit_component_inspection(
            repaired.batch_id, InspectionOutcome.PASS
        )
        pending = pending[1:]
    for batch in pending:
        engine.submit_component_inspection(batch.batch_id, InspectionOutcome.PASS)
    engine.advance(250)
    for _ in range(10):
        for test in engine.pending_final_tests():
            engine.submit_final_test_results(
                test.order_id, passing_final_results(), FinalTestOutcome.PASS
            )
        engine.advance(500)
        if all(order.status.value == "PACKAGED" for order in engine.list_orders()):
            break
    service.tracking.process_factory_events()


def finish_newly_released_units(engine, service):
    engine.advance(100)
    for batch in engine.pending_component_inspections():
        engine.submit_component_inspection(batch.batch_id, InspectionOutcome.PASS)
    for _ in range(10):
        for test in engine.pending_final_tests():
            engine.submit_final_test_results(
                test.order_id, passing_final_results(), FinalTestOutcome.PASS
            )
        engine.advance(500)
        if all(order.status.value == "PACKAGED" for order in engine.list_orders()):
            break
    service.tracking.process_factory_events()


def test_packaged_order_completion_creates_one_persistent_prompt(tmp_path):
    database, engine, service, order, work_order, _ = create_order_service(
        tmp_path, ordered=2
    )
    try:
        finish_production(engine, service)
        tracking = service.tracking.get_tracking(work_order.work_order_id)
        completed = service.get_customer_order(order.customer_order_id)
        assert tracking.actual_completed_quantity == 2
        assert tracking.status is WorkOrderStatus.COMPLETED
        assert tracking.completion_at == FIXED_TIME
        assert completed.status.value == "Completed"
        assert completed.completion_at == FIXED_TIME
        service.sync_completed_work_orders()
        service.sync_completed_work_orders()
        assert [
            item["to_status"]
            for item in service.customer_order_history(order.customer_order_id)
        ] == ["DRAFT", "CONFIRMED", "COMPLETED"]
        assert len(service.next_order_workflow.list_pending_confirmations()) == 1
        assert service.tracking.process_factory_events() == 0
        with database.read_connection() as connection:
            assert connection.execute(
                """
                SELECT COUNT(*) FROM mes_work_order_status_history
                WHERE work_order_id = ? AND to_status = 'COMPLETED'
                """,
                (work_order.work_order_id,),
            ).fetchone()[0] == 1
            assert connection.execute(
                "SELECT COUNT(*) FROM mes_next_order_workflows"
            ).fetchone()[0] == 1
    finally:
        database.close()


def test_partial_packaging_does_not_complete_short_planned_work_order(tmp_path):
    database, engine, service, order, work_order, first_ids = create_order_service(
        tmp_path, ordered=2, planned=1
    )
    try:
        finish_production(engine, service)
        tracking = service.tracking.get_tracking(work_order.work_order_id)
        assert tracking.actual_completed_quantity == 1
        assert tracking.remaining_quantity == 1
        assert tracking.status is WorkOrderStatus.IN_PROGRESS
        assert tracking.completion_at is None
        assert service.get_customer_order(order.customer_order_id).status.value == "Confirmed"
        assert service.next_order_workflow.list_pending_confirmations() == ()

        service.work_orders.set_planned_quantity(work_order.work_order_id, 2)
        second_ids = service.release_work_order(
            work_order.work_order_id, authorized=True
        )
        assert len(first_ids) == 1
        assert len(second_ids) == 1
        assert set(
            service.work_orders.get_work_order(work_order.work_order_id).engine_order_ids
        ) == set(first_ids + second_ids)
        finish_newly_released_units(engine, service)
        assert service.tracking.get_tracking(
            work_order.work_order_id
        ).actual_completed_quantity == 2
        assert service.work_orders.get_work_order(
            work_order.work_order_id
        ).status is WorkOrderStatus.COMPLETED
    finally:
        database.close()


def test_customer_order_waits_until_every_variant_work_order_is_packaged(tmp_path):
    database = Database(tmp_path / "multi-variant.db")
    engine = ProductionEngine(database, clock=fixed_clock())
    engine.inventory.receive_material("Assembly material", 100, unit="unit")
    for variant in (LampVariant.BASIC, LampVariant.SMART):
        engine.inventory.set_bom_requirements(
            f"assembly:{variant.value}", {"Assembly material": 1}
        )
        engine.inventory.set_bom_requirements(
            f"packaging:{variant.value}", {"Assembly material": 1}
        )
        engine.final_testing.configure_criteria(
            variant,
            {
                operation.name: {"variant": variant.value, "operation": operation.name}
                for operation in PRODUCTION_CONFIGURATION.station("M06").operations
            },
        )
    engine.set_simulation_speed(1)
    service = MESService(
        database, engine, clock=fixed_clock(), reports_directory=tmp_path / "reports"
    )
    try:
        customer = service.create_customer(
            "Multi Variant Customer",
            {"email": "multi@example.test"},
            customer_id="customer-multi",
            created_at=FIXED_TIME,
        )
        order = service.create_customer_order(
            customer.customer_id,
            FIXED_TIME + timedelta(days=8),
            [
                {"variant": LampVariant.BASIC, "quantity": 1},
                {"variant": LampVariant.SMART, "quantity": 1},
            ],
            customer_order_id="customer-order-multi",
            created_at=FIXED_TIME,
        )
        service.confirm_customer_order(order.customer_order_id)
        work_orders = service.generate_work_orders(order.customer_order_id)
        by_variant = {item.variant: item for item in work_orders}
        basic = by_variant[LampVariant.BASIC]
        smart = by_variant[LampVariant.SMART]
        service.add_confirmed_work_order_to_queue(
            basic.work_order_id, authorized=True
        )
        service.release_work_order(basic.work_order_id, authorized=True)
        finish_production(engine, service)

        assert service.work_orders.get_work_order(
            basic.work_order_id
        ).status is WorkOrderStatus.COMPLETED
        assert service.get_customer_order(
            order.customer_order_id
        ).status.value == "Confirmed"
        assert service.next_order_workflow.list_pending_confirmations() == ()

        service.add_confirmed_work_order_to_queue(
            smart.work_order_id, authorized=True
        )
        service.release_work_order(smart.work_order_id, authorized=True)
        finish_newly_released_units(engine, service)
        assert service.get_customer_order(
            order.customer_order_id
        ).status.value == "Completed"
        assert len(service.next_order_workflow.list_pending_confirmations()) == 1
    finally:
        database.close()


def test_next_order_no_keeps_history_and_creates_nothing(tmp_path):
    database, engine, service, order, _work, _ids = create_order_service(tmp_path)
    try:
        finish_production(engine, service)
        before = len(service.list_customer_orders())
        prompt = service.next_order_workflow.confirm_next_order(
            order.customer_order_id, False, authorized=True
        )
        assert prompt.decision == "NO"
        assert prompt.report_path is None
        assert len(service.list_customer_orders()) == before
        assert service.next_order_workflow.list_pending_confirmations() == ()
        with pytest.raises(ValueError, match="must confirm"):
            service.next_order_workflow.create_sample_next_order(
                order.customer_order_id, authorized=True
            )
        with pytest.raises(ValueError, match="conflicting"):
            service.next_order_workflow.confirm_next_order(
                order.customer_order_id, True, authorized=True
            )
    finally:
        database.close()


def test_pending_completion_confirmation_survives_database_reopening(tmp_path):
    database, engine, service, order, work_order, _ids = create_order_service(
        tmp_path
    )
    finish_production(engine, service)
    database.close()
    reopened = Database(tmp_path / "task3.db")
    try:
        restored_engine = ProductionEngine(reopened, clock=fixed_clock())
        restored_service = MESService(
            reopened,
            restored_engine,
            clock=fixed_clock(),
            reports_directory=tmp_path / "reports",
        )
        prompts = restored_service.next_order_workflow.list_pending_confirmations()
        assert len(prompts) == 1
        assert prompts[0].customer_order_id == order.customer_order_id
        assert restored_service.work_orders.get_work_order(
            work_order.work_order_id
        ).status is WorkOrderStatus.COMPLETED
        restored_service.next_order_workflow.confirm_next_order(
            order.customer_order_id, False, authorized=True
        )
        assert restored_service.next_order_workflow.list_pending_confirmations() == ()
    finally:
        reopened.close()


def test_next_order_yes_creates_manual_order_once_and_only_queues_it(tmp_path):
    database, engine, service, order, _work, engine_ids = create_order_service(tmp_path)
    try:
        finish_production(engine, service)
        prompt = service.next_order_workflow.confirm_next_order(
            order.customer_order_id, True, authorized=True
        )
        assert prompt.decision == "YES"
        assert prompt.report_path is not None
        assert prompt.report_path.exists()
        customer = service.create_customer(
            "Next Customer",
            {"email": "next@example.test"},
            customer_id="customer-next",
            created_at=FIXED_TIME,
        )
        delivery = FIXED_TIME + timedelta(days=10)
        first = service.next_order_workflow.create_manual_next_order(
            order.customer_order_id,
            customer_id=customer.customer_id,
            requested_delivery_at=delivery,
            lines=[{"variant": LampVariant.SMART, "quantity": 4}],
            authorized=True,
        )
        repeated = service.next_order_workflow.create_manual_next_order(
            order.customer_order_id,
            customer_id=customer.customer_id,
            requested_delivery_at=delivery,
            lines=[{"variant": LampVariant.SMART, "quantity": 4}],
            authorized=True,
        )
        assert first.customer_order.customer_order_id == repeated.customer_order.customer_order_id
        assert first.customer_order.lines[0].ordered_quantity == 4
        assert first.customer_order.status.value == "Confirmed"
        assert len(first.work_orders) == 1
        assert len(first.queued_work_order_ids) == 1
        assert repeated.queued_work_order_ids == ()
        assert service.get_queue_entry(first.work_orders[0].work_order_id).status.value == "Queued"
        assert len(engine.list_orders()) == len(engine_ids)
        with pytest.raises(PermissionError):
            service.release_work_order(first.work_orders[0].work_order_id)
    finally:
        database.close()


def test_next_order_sample_path_uses_generator_and_is_idempotent(tmp_path):
    database, engine, service, order, _work, _ids = create_order_service(tmp_path)
    try:
        finish_production(engine, service)
        service.next_order_workflow.confirm_next_order(
            order.customer_order_id, True, authorized=True
        )
        first = service.next_order_workflow.create_sample_next_order(
            order.customer_order_id, authorized=True
        )
        second = service.next_order_workflow.create_sample_next_order(
            order.customer_order_id, authorized=True
        )
        assert first.customer_order.customer_order_id == "demo-order-1"
        assert first.customer_order.is_sample
        assert first.customer_order.status.value == "Confirmed"
        assert first.customer_order.lines[0].ordered_quantity == 1
        assert first.customer_order.customer_order_id == second.customer_order.customer_order_id
        assert len(first.queued_work_order_ids) == 1
        assert second.queued_work_order_ids == ()
        assert len(engine.list_orders()) == 1
    finally:
        database.close()


def test_reporting_exports_actual_customer_production_quality_and_genealogy(tmp_path):
    database, engine, service, order, work_order, _ids = create_order_service(tmp_path)
    try:
        finish_production(engine, service, include_rework=True)
        customer_document = service.reporting.build_customer_order_report(
            order.customer_order_id
        )
        customer_row = customer_document.sections[0].rows[0]
        assert customer_row[0] == work_order.work_order_id
        assert customer_row[2:8] == (1, 1, 1, 1, 1, 0)
        assert customer_document.summary[0] == ("Customer", "Project Customer")

        quality_document = service.reporting.build_quality_report(
            work_order_id=work_order.work_order_id
        )
        assert any(row[0] == "Component inspection" for row in quality_document.sections[0].rows)
        assert any(row[0] == "Final test" for row in quality_document.sections[0].rows)
        assert quality_document.summary[3] == ("Rework records", 1)

        genealogy_document = service.reporting.build_genealogy_report(
            work_order_id=work_order.work_order_id
        )
        genealogy_row = genealogy_document.sections[0].rows[0]
        assert genealogy_row[0]
        assert all(genealogy_row[index] for index in range(5, 12))
        assert any(
            row[1] == "Component rework"
            for row in genealogy_document.sections[1].rows
        )

        csv_path = service.reporting.export_customer_order_report(
            order.customer_order_id, ReportFormat.CSV
        )
        with csv_path.open(encoding="utf-8-sig", newline="") as file:
            csv_rows = list(csv.reader(file))
        assert any(work_order.work_order_id in row for row in csv_rows)
        assert any("Successfully packaged" in row for row in csv_rows)

        xlsx_path = service.reporting.export_customer_order_report(
            order.customer_order_id, ReportFormat.XLSX
        )
        worksheet = load_workbook(xlsx_path, read_only=True).active
        xlsx_values = [value for row in worksheet.iter_rows(values_only=True) for value in row]
        assert work_order.work_order_id in xlsx_values
        assert "Customer Order Report" in xlsx_values

        pdf_path = service.reporting.export_customer_order_report(
            order.customer_order_id, ReportFormat.PDF
        )
        assert pdf_path.read_bytes().startswith(b"%PDF")
        assert pdf_path.parent == tmp_path / "reports"
    finally:
        database.close()


def test_variant_daily_and_weekly_report_calculations_use_persisted_records(tmp_path):
    database, engine, service, order, _work, _ids = create_order_service(tmp_path)
    try:
        finish_production(engine, service)
        variant_document = service.reporting.build_product_variant_report()
        basic_row = next(
            row for row in variant_document.sections[0].rows if row[0] == "Basic"
        )
        assert basic_row[1:7] == (1, 1, 1, 0, 0, 0)

        daily = service.reporting.build_daily_production_report(FIXED_TIME.date())
        basic_daily = next(
            row for row in daily.sections[0].rows
            if row[0] == FIXED_TIME.date().isoformat() and row[1] == "Basic"
        )
        assert basic_daily[2] == 1
        assert basic_daily[3] == 1
        assert daily.summary[0] == ("Planned target", 1)
        assert daily.summary[1] == ("Packaged output", 1)

        weekly = service.reporting.build_weekly_production_report(FIXED_TIME.date())
        assert len(weekly.sections[0].rows) == 21
        assert weekly.summary[1] == ("Packaged output", 1)
        path = service.reporting.export_weekly_production_report(
            FIXED_TIME.date(), ReportFormat.CSV
        )
        assert path.exists()
        assert service.reporting.export(
            ReportType.DAILY_PRODUCTION, "csv", day=FIXED_TIME.date()
        ).exists()
    finally:
        database.close()


def test_report_export_uses_custom_save_location_and_preserves_filename(tmp_path):
    database, _engine, service, order, _work, _ids = create_order_service(tmp_path)
    try:
        custom_directory = tmp_path / "custom-reports"
        for file_format in (
            ReportFormat.PDF,
            ReportFormat.CSV,
            ReportFormat.XLSX,
        ):
            default_path = service.reporting.export_customer_order_report(
                order.customer_order_id, file_format
            )
            custom_path = service.reporting.export(
                ReportType.CUSTOMER_ORDER,
                file_format,
                output_directory=custom_directory,
                customer_order_id=order.customer_order_id,
            )
            assert custom_path.parent == custom_directory
            assert custom_path.name == default_path.name
            assert custom_path.is_file()
    finally:
        database.close()


def test_report_export_rejects_a_save_location_that_is_not_a_folder(tmp_path):
    database, _engine, service, order, _work, _ids = create_order_service(tmp_path)
    try:
        not_a_folder = tmp_path / "not-a-folder"
        not_a_folder.write_text("not a folder", encoding="utf-8")
        with pytest.raises(ReportExportError, match="invalid report save location"):
            service.reporting.export(
                ReportType.CUSTOMER_ORDER,
                ReportFormat.CSV,
                output_directory=not_a_folder,
                customer_order_id=order.customer_order_id,
            )
    finally:
        database.close()


def test_production_report_includes_persisted_interruption(tmp_path):
    database, engine, service, order, work_order, _ids = create_order_service(tmp_path)
    try:
        engine.start()
        engine.advance(1)
        engine.force_stop("deterministic interruption")
        document = service.reporting.build_production_report(
            work_order_id=work_order.work_order_id
        )
        assert document.summary[3][0] == "Interruptions"
        assert document.summary[3][1] > 0
        assert document.sections[1].rows[0][3] == "deterministic interruption"
        assert service.get_customer_order(order.customer_order_id).status.value == "Confirmed"
    finally:
        database.close()


def test_reporting_rejects_missing_records_and_reuses_report_filename(tmp_path):
    database, _engine, service, order, _work, _ids = create_order_service(tmp_path)
    try:
        with pytest.raises(ValueError, match="unknown customer order"):
            service.reporting.build_customer_order_report("missing")
        first = service.reporting.export_customer_order_report(
            order.customer_order_id, ReportFormat.CSV
        )
        second = service.reporting.export_customer_order_report(
            order.customer_order_id, ReportFormat.CSV
        )
        assert first == second
        assert len(tuple((tmp_path / "reports").glob("*.csv"))) == 1
    finally:
        database.close()
