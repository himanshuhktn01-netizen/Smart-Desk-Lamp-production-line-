"""Standalone Basic Lamp demo demand and lifecycle regression tests."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from HMI.demo_production import (
    DEMO_LOGICAL_ORDER_COUNT_KEY,
    DEMO_LOGICAL_ORDER_KEY,
    DEMO_ORDER_COUNT,
    DEMO_ORDER_QUANTITY_KEY,
    DEMO_RUN_KEY,
    DEMO_TOTAL_QUANTITY,
    DEMO_SOURCE_KEY,
    DEMO_SOURCE_VALUE,
    BasicLampDemoAutomation,
)
from HMI.pages.overview import OverviewPage
from HMI.pages.qc import QualityControlPage
from HMI.workers import HMIWorker, RuntimeServices, create_runtime_services
from lampline.core.engine import (
    EngineStatus,
    ProductionEngine,
    ProductionOrderStatus,
)
from lampline.core.models import ComponentType, LampVariant
from lampline.production.components import ComponentManufacturer
from lampline.production.final_testing import (
    FinalTestOutcome,
    OperationTestResult,
)
from lampline.production.quality import InspectionOutcome
from lampline.core.engine import PendingComponentInspection
from lampline.production.pacing import M05_RELEASE_INTERVAL_SECONDS
from lampline.production.runtime_estimate import estimate_production_runtime
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def _worker(database_path: Path) -> tuple[HMIWorker, RuntimeServices]:
    services = create_runtime_services(database_path)
    worker = HMIWorker(lambda: services)
    worker._services = services
    return worker, services


def _close_services(services: RuntimeServices) -> None:
    services.database.close()


def _configure_basic_lamp_materials(
    engine: ProductionEngine, quantity: int
) -> None:
    engine.inventory.set_bom_requirements(
        "assembly:Basic", {"Assembly fastener": 1}
    )
    engine.inventory.set_bom_requirements(
        "packaging:Basic", {"Carton": 1}
    )
    engine.inventory.receive_material(
        "Assembly fastener", quantity, unit="piece"
    )
    engine.inventory.receive_material("Carton", quantity, unit="piece")
    engine.final_testing.configure_criteria(
        LampVariant.BASIC,
        {
            operation.name: {"demo_acceptance": "explicit operator result"}
            for operation in engine.configuration.station("M06").operations
        },
    )


def test_start_creates_ten_six_lamp_orders_and_repeated_start_is_idempotent(
    tmp_path: Path,
) -> None:
    worker, services = _worker(tmp_path / "line.db")
    try:
        worker.dispatch("start", ())
        worker.dispatch("start", ())

        orders = services.engine.list_orders()
        assert len(orders) == DEMO_TOTAL_QUANTITY
        assert all(order.variant is LampVariant.BASIC for order in orders)
        logical_orders: dict[str, list[object]] = {}
        for order in orders:
            shipping = order.shipping_information
            assert shipping[DEMO_SOURCE_KEY] == DEMO_SOURCE_VALUE
            assert shipping[DEMO_LOGICAL_ORDER_COUNT_KEY] == DEMO_ORDER_COUNT
            assert shipping[DEMO_ORDER_QUANTITY_KEY] == 6
            logical_orders.setdefault(shipping[DEMO_LOGICAL_ORDER_KEY], []).append(order)
        assert len(logical_orders) == DEMO_ORDER_COUNT
        assert all(len(items) == 6 for items in logical_orders.values())
        assert len({order.shipping_information[DEMO_RUN_KEY] for order in orders}) == 1
        assert services.engine.status is EngineStatus.RUNNING
    finally:
        _close_services(services)


def test_start_reuses_existing_non_demo_production_demand(tmp_path: Path) -> None:
    worker, services = _worker(tmp_path / "line.db")
    try:
        services.engine.request_production(
            LampVariant.SMART,
            shipping_information={"destination": "Existing demand"},
        )

        worker.dispatch("start", ())

        orders = services.engine.list_orders()
        assert len(orders) == DEMO_TOTAL_QUANTITY + 1
        assert orders[0].variant is LampVariant.SMART
        assert DEMO_SOURCE_KEY not in orders[0].shipping_information
        assert sum(
            order.shipping_information.get(DEMO_SOURCE_KEY) == DEMO_SOURCE_VALUE
            for order in orders
        ) == DEMO_TOTAL_QUANTITY
    finally:
        _close_services(services)


def test_basic_demo_uses_normal_flow_and_start_creates_a_later_run(
    tmp_path: Path,
) -> None:
    worker, services = _worker(tmp_path / "line.db")
    engine = services.engine
    engine.set_simulation_speed(1)
    _configure_basic_lamp_materials(engine, quantity=1)
    try:
        order_id = engine.request_production(
            LampVariant.BASIC,
            shipping_information={"destination": "Manual lifecycle regression"},
        )[0]
        engine.start()
        engine.advance(40)

        pending_components = engine.pending_component_inspections()
        assert len(pending_components) == 4
        for inspection in pending_components:
            engine.submit_component_inspection(
                inspection.batch_id, InspectionOutcome.PASS
            )

        engine.advance(200)
        pending_tests = engine.pending_final_tests()
        assert len(pending_tests) == 1
        operation_results = {
            operation.name: OperationTestResult(
                measured_values={"demo_observation": "pass"},
                passed=True,
            )
            for operation in engine.configuration.station("M06").operations
        }
        engine.submit_final_test_results(
            order_id, operation_results, FinalTestOutcome.PASS
        )
        engine.advance(35)

        assert engine.get_order(order_id).status is ProductionOrderStatus.PACKAGED
        assert engine.actual_output_count() == 1
        assert engine.status is EngineStatus.STOPPED

        worker.dispatch("start", ())
        worker.dispatch("start", ())

        orders = engine.list_orders()
        assert len(orders) == DEMO_TOTAL_QUANTITY + 1
        assert orders[0].order_id == order_id
        assert orders[0].status is ProductionOrderStatus.PACKAGED
        assert all(
            order.shipping_information.get(DEMO_SOURCE_KEY) == DEMO_SOURCE_VALUE
            for order in orders[1:]
        )
        assert engine.status is EngineStatus.RUNNING
    finally:
        _close_services(services)


def test_overview_displays_basic_demo_progress(application: QApplication) -> None:
    assert QApplication.instance() is application
    page = OverviewPage()
    page.update_snapshot(
        {
            "engine_status": "RUNNING",
            "output_count": 0,
            "simulation_time": 0,
            "orders": [
                {
                    "order_id": "demo-order-1",
                    "variant": "Basic",
                    "status": "WAITING_QC",
                    "shipping": {DEMO_SOURCE_KEY: DEMO_SOURCE_VALUE},
                }
            ],
            "automatic_demo": {
                "run": {
                    "run_id": "legacy-demo-run",
                    "total_quantity": 1,
                    "logical_order_count": 1,
                    "packaged_lamps": 0,
                    "remaining_quantity": 1,
                }
            },
        }
    )

    assert page.table is not None
    values = {
        page.table.item(row, 0).text(): page.table.item(row, 1).text()
        for row in range(page.table.rowCount())
    }
    assert values["Basic demo progress"] == "0/1 packaged; 1 remaining · 1 logical orders"
    assert values["Latest Basic demo order"] == "demo-order-1 · WAITING_QC"


def test_runtime_estimate_uses_configured_parallel_cycles_and_m05_bottleneck() -> None:
    estimate = estimate_production_runtime(60, simulation_speed=12)

    assert M05_RELEASE_INTERVAL_SECONDS == 69
    assert estimate.quantity == DEMO_TOTAL_QUANTITY
    assert estimate.startup_overhead_seconds == 40
    assert estimate.throughput_interval_seconds == 69
    assert estimate.pipeline_overhead_seconds == 149
    assert estimate.simulated_duration_seconds == 4260
    assert estimate.real_duration_seconds == pytest.approx(355)
    assert estimate.bottleneck_machine_id == "M05"


def test_runtime_estimate_rejects_invalid_quantity_and_speed() -> None:
    with pytest.raises(ValueError, match="quantity"):
        estimate_production_runtime(0)
    with pytest.raises(ValueError, match="speed"):
        estimate_production_runtime(1, simulation_speed=0)


def test_component_queues_remain_supplied_during_automatic_run(tmp_path: Path) -> None:
    worker, services = _worker(tmp_path / "continuous-supply.db")
    engine = services.engine
    try:
        worker.dispatch("start", ())
        automation = services.demo_automation
        assert automation is not None
        automation.step()

        for station in engine.configuration.stations[:4]:
            jobs = engine.machine_jobs(station.machine_id)
            assert len(jobs) == DEMO_TOTAL_QUANTITY
            assert sum(job.status.value == "RUNNING" for job in jobs) == 1
            assert sum(job.status.value == "QUEUED" for job in jobs) == (
                DEMO_TOTAL_QUANTITY - 1
            )

        engine.advance(40 / engine.pacing.simulation_speed)
        automation.step()

        for station in engine.configuration.stations[:4]:
            jobs = engine.machine_jobs(station.machine_id)
            assert sum(job.status.value == "RUNNING" for job in jobs) == 1
            assert sum(job.status.value == "QUEUED" for job in jobs) == (
                DEMO_TOTAL_QUANTITY - 2
            )
        assert any(job.status.value == "RUNNING" for job in engine.machine_jobs("M05"))
    finally:
        _close_services(services)


def test_default_database_path_is_project_root_relative_outside_repo_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_path = (
        Path(__file__).resolve().parents[1] / "data" / "main-production.db"
    )
    monkeypatch.chdir(tmp_path)
    database = Database(initialize=False)
    try:
        assert DEFAULT_DATABASE_PATH == expected_path
        assert database.path == expected_path
    finally:
        database.close()


def _advance_automatic_demo(
    engine: ProductionEngine,
    automation: BasicLampDemoAutomation,
    order_id: str,
    *,
    complete_run: bool = True,
) -> None:
    target = engine.get_order(order_id)
    if target is None:
        raise AssertionError(f"unknown order: {order_id}")
    run_id = target.shipping_information.get(DEMO_RUN_KEY)
    for _ in range(600):
        automation.step()
        engine.advance(1)
        automation.step()
        if complete_run:
            run_orders = []
            for order in engine.list_orders():
                if isinstance(run_id, str):
                    matches_run = order.shipping_information.get(DEMO_RUN_KEY) == run_id
                else:
                    matches_run = order.order_id == order_id
                if matches_run:
                    run_orders.append(order)
            completed = bool(run_orders) and all(
                order.status
                in {ProductionOrderStatus.PACKAGED, ProductionOrderStatus.SCRAPPED}
                for order in run_orders
            )
        else:
            target_order = engine.get_order(order_id)
            completed = target_order is not None and target_order.status in {
                ProductionOrderStatus.PACKAGED,
                ProductionOrderStatus.SCRAPPED,
            }
        if completed:
            if complete_run and engine.status is EngineStatus.RUNNING:
                engine.advance(0)
            elif not complete_run and engine.status is EngineStatus.RUNNING:
                engine.stop()
                for _ in range(10):
                    if engine.status is EngineStatus.STOPPED:
                        break
                    engine.advance(1)
            if not complete_run and engine.status is not EngineStatus.STOPPED:
                raise AssertionError("automatic demo did not stop gracefully")
            break
    else:
        raise AssertionError("automatic demo run did not reach a terminal state")


def test_automatic_demo_completes_every_production_stage_without_manual_decisions(
    tmp_path: Path,
    application: QApplication,
) -> None:
    assert QApplication.instance() is application
    worker, services = _worker(tmp_path / "automatic.db")
    engine = services.engine
    try:
        worker.dispatch("start", ())
        order_id = engine.list_orders()[0].order_id
        _advance_automatic_demo(engine, services.demo_automation, order_id)

        order = engine.get_order(order_id)
        assert order is not None
        assert order.status is ProductionOrderStatus.PACKAGED
        assert len(engine.list_orders()) == DEMO_TOTAL_QUANTITY
        assert engine.status is EngineStatus.STOPPED
        assert engine.actual_output_count() == DEMO_TOTAL_QUANTITY
        assert engine.pending_component_inspections() == ()
        assert engine.pending_final_tests() == ()

        with services.database.read_connection() as connection:
            component_batches = connection.execute(
                """
                SELECT COUNT(*) AS count
                FROM component_quality_inspections
                WHERE result = 'PASS'
                """
            ).fetchone()["count"]
            automatic_component_decisions = connection.execute(
                """
                SELECT COUNT(*) AS count
                FROM factory_events
                WHERE event_type = 'quality.component_inspected'
                    AND json_extract(details_json, '$.decision_source') = 'automatic_demo'
                """
            ).fetchone()["count"]
            operation_results = connection.execute(
                "SELECT COUNT(*) AS count FROM final_test_operation_records"
            ).fetchone()["count"]
            replenishment_receipts = connection.execute(
                """
                SELECT COUNT(*) AS count FROM material_transactions
                WHERE transaction_type = 'RECEIPT'
                    AND reason = 'Automatic Basic Lamp demonstration replenishment'
                """
            ).fetchone()["count"]
            production_machines = connection.execute(
                """
                SELECT COUNT(DISTINCT machine_id) AS count
                FROM machine_runtime_jobs WHERE order_id = ?
                """,
                (order_id,),
            ).fetchone()["count"]
            genealogy_records = connection.execute(
                """
                SELECT COUNT(*) AS count
                FROM assembly_component_genealogy AS genealogy
                JOIN assembly_records AS assembly
                    ON assembly.assembly_id = genealogy.assembly_id
                WHERE assembly.lamp_id IN (
                    SELECT subject_id FROM machine_runtime_jobs
                    WHERE order_id = ? AND job_type = 'ASSEMBLY'
                )
                """,
                (order_id,),
            ).fetchone()["count"]
            test_measurements = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT operation_name, passed, measured_values_json
                    FROM final_test_operation_records
                    """
                )
            ]
            test_criteria = json.loads(
                connection.execute(
                    "SELECT criteria_json FROM final_test_records"
                ).fetchone()["criteria_json"]
            )
            component_measurements = json.loads(
                connection.execute(
                    """
                    SELECT details_json FROM factory_events
                    WHERE event_type = 'quality.component_inspected'
                        AND json_extract(details_json, '$.decision_source') = 'automatic_demo'
                    LIMIT 1
                    """
                ).fetchone()["details_json"]
            )["simulated_measurements"]
            material_receipts = {
                row["material_name"]: row["quantity"]
                for row in connection.execute(
                    """
                    SELECT material_name, SUM(quantity) AS quantity
                    FROM material_transactions
                    WHERE transaction_type = 'RECEIPT'
                        AND reason = 'Automatic Basic Lamp demonstration replenishment'
                    GROUP BY material_name
                    """
                )
            }

        assert component_batches == DEMO_TOTAL_QUANTITY * len(ComponentType)
        assert automatic_component_decisions == DEMO_TOTAL_QUANTITY * len(ComponentType)
        assert operation_results == (
            DEMO_TOTAL_QUANTITY * len(engine.configuration.station("M06").operations)
        )
        assert replenishment_receipts == 2
        assert production_machines == 7
        assert genealogy_records == 4
        assert all(item["passed"] == 1 for item in test_measurements)
        for item in test_measurements:
            measured = json.loads(item["measured_values_json"])["simulated_value"]
            limits = test_criteria[item["operation_name"]]
            assert limits["minimum"] <= measured <= limits["maximum"]
        operation_measurement = next(
            value
            for name, value in component_measurements.items()
            if name != "total_cycle_seconds"
        )
        assert operation_measurement["passed"] is True
        assert abs(
            operation_measurement["measured_cycle_seconds"]
            - operation_measurement["target_cycle_seconds"]
        ) <= operation_measurement["tolerance_seconds"]
        assert set(material_receipts.values()) == {float(DEMO_TOTAL_QUANTITY)}

        snapshot = worker._make_snapshot(services)
        automatic_demo = snapshot["automatic_demo"]
        assert snapshot["pending_component_inspections"] == []
        assert snapshot["pending_final_tests"] == []
        assert automatic_demo["enabled"] is True
        assert automatic_demo["component_inspections"] == DEMO_TOTAL_QUANTITY * len(ComponentType)
        assert automatic_demo["run"]["total_quantity"] == DEMO_TOTAL_QUANTITY
        assert automatic_demo["run"]["logical_order_count"] == DEMO_ORDER_COUNT
        assert automatic_demo["run"]["packaged_lamps"] == DEMO_TOTAL_QUANTITY
        assert automatic_demo["run"]["remaining_quantity"] == 0
        assert snapshot["runtime_estimate"]["simulated_duration_seconds"] == 4260
        assert snapshot["runtime_estimate"]["real_duration_seconds"] == pytest.approx(355)
        qc_page = QualityControlPage()
        qc_page.update_snapshot(snapshot)
        assert any(
            qc_page.history_page.table.item(row, 2).text() == "Automatic PASS"
            for row in range(qc_page.history_page.table.rowCount())
        )

        worker.dispatch("start", ())
        orders = engine.list_orders()
        assert len(orders) == DEMO_TOTAL_QUANTITY * 2
        assert all(
            order.status is ProductionOrderStatus.PACKAGED
            for order in orders[:DEMO_TOTAL_QUANTITY]
        )
        assert len(
            {
                order.shipping_information[DEMO_RUN_KEY]
                for order in orders[DEMO_TOTAL_QUANTITY:]
            }
        ) == 1
    finally:
        _close_services(services)


def test_automatic_rework_reinspects_and_completes_demo_batch(tmp_path: Path) -> None:
    worker, services = _worker(tmp_path / "rework.db")
    engine = services.engine
    target_batch: str | None = None

    def decision(
        pending: PendingComponentInspection,
        _attempts: int,
    ) -> tuple[InspectionOutcome, str, str, bool | None]:
        nonlocal target_batch
        if target_batch is None:
            target_batch = pending.batch_id
        if pending.batch_id == target_batch and _attempts == 0:
            return (
                InspectionOutcome.REWORK_REQUIRED,
                "Simulated alignment deviation",
                "Automatic demonstration defect",
                True,
            )
        return InspectionOutcome.PASS, "", "", None

    automation = BasicLampDemoAutomation(engine, component_decision=decision)
    try:
        worker.dispatch("start", ())
        order_id = engine.list_orders()[0].order_id
        _advance_automatic_demo(engine, automation, order_id)

        assert engine.get_order(order_id).status is ProductionOrderStatus.PACKAGED
        assert target_batch is not None
        inspections = engine.quality.inspection_history(target_batch)
        assert [inspection.outcome for inspection in inspections] == [
            InspectionOutcome.REWORK_REQUIRED,
            InspectionOutcome.PASS,
        ]
        rework = engine.rework.rework_history(target_batch)
        assert len(rework) == 1
        assert rework[0].status.value == "COMPLETED"
        automatic_demo = worker._make_snapshot(services)["automatic_demo"]
        assert automatic_demo["rework_count"] == 1
        assert automatic_demo["scrap_count"] == 0
    finally:
        _close_services(services)


def test_demo_preserves_configured_boms_and_replenishes_shortages(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "configured-bom.db")
    engine = ProductionEngine(database)
    engine.inventory.set_bom_requirements(
        "assembly:Basic", {"Configured assembly screw": 2}
    )
    engine.inventory.set_bom_requirements(
        "packaging:Basic", {"Configured shipping carton": 1}
    )
    engine.inventory.receive_material("Configured assembly screw", 1, unit="piece")
    order_id = engine.request_production(
        LampVariant.BASIC,
        shipping_information={
            DEMO_SOURCE_KEY: DEMO_SOURCE_VALUE,
            "destination": "test",
        },
    )[0]
    automation = BasicLampDemoAutomation(engine)
    try:
        automation.step()

        assert engine.inventory.get_bom_requirements("assembly:Basic") == {
            "Configured assembly screw": 2.0
        }
        assert engine.inventory.get_bom_requirements("packaging:Basic") == {
            "Configured shipping carton": 1.0
        }
        assert engine.inventory.get_material_stock(
            "Configured assembly screw"
        ).quantity == 2
        assert engine.inventory.get_material_stock(
            "Configured shipping carton"
        ).quantity == 1
        assert engine.get_order(order_id).status is ProductionOrderStatus.QUEUED
    finally:
        database.close()


def test_demo_uses_existing_approved_fifo_stock_without_duplicate_manufacturing(
    tmp_path: Path,
) -> None:
    worker, services = _worker(tmp_path / "approved-stock.db")
    engine = services.engine
    manufacturer = ComponentManufacturer(engine.configuration)
    try:
        for component in ComponentType:
            batch = manufacturer.create_batch(component)
            station = engine.configuration.station(batch.machine_id)
            manufacturer.advance(batch, station.cycle_time_seconds)
            engine.quality.inspect(batch, InspectionOutcome.PASS)
            engine.inventory.deposit(batch.batch_id, component)

        worker.dispatch("start", ())
        order_id = engine.list_orders()[0].order_id
        component_jobs = [
            job
            for station in engine.configuration.stations[:4]
            for job in engine.machine_jobs(station.machine_id)
            if job.order_id == order_id
        ]
        assert len(component_jobs) == 4
        assert all(job.status.value == "COMPLETED" for job in component_jobs)
        assert all(job.subject_id is None for job in component_jobs)

        _advance_automatic_demo(
            engine,
            services.demo_automation,
            order_id,
            complete_run=False,
        )

        assert engine.get_order(order_id).status is ProductionOrderStatus.PACKAGED
        with services.database.read_connection() as connection:
            component_starts = connection.execute(
                """
                SELECT COUNT(*) AS count FROM factory_events
                WHERE event_type = 'machine.job_started'
                    AND json_extract(details_json, '$.order_id') = ?
                    AND json_extract(details_json, '$.job_type') = 'COMPONENT'
                """,
                (order_id,),
            ).fetchone()["count"]
            allocations = connection.execute(
                """
                SELECT COUNT(*) AS count FROM factory_events
                WHERE event_type = 'production.component_allocated_from_bin'
                    AND json_extract(details_json, '$.order_id') = ?
                """,
                (order_id,),
            ).fetchone()["count"]
        assert component_starts == 0
        assert allocations == 4
    finally:
        _close_services(services)


def test_automatic_replacement_limit_terminates_scrapped_demo_order(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "replacement-limit.db")
    engine = ProductionEngine(database, max_component_replacements=1)
    target_component = next(
        route.component
        for route in engine.configuration.component_routes
        if route.machine_id == "M01"
    )

    def decision(
        pending: PendingComponentInspection,
        _attempts: int,
    ) -> tuple[InspectionOutcome, str, str, bool | None]:
        if pending.component_type is target_component:
            return (
                InspectionOutcome.SCRAP_REQUIRED,
                "Simulated non-repairable defect",
                f"Automatic replacement-limit test attempt {_attempts + 1}",
                False,
            )
        return InspectionOutcome.PASS, "", "", None

    automation = BasicLampDemoAutomation(engine, component_decision=decision)
    try:
        order_id = engine.request_production(
            LampVariant.BASIC,
            shipping_information={
                DEMO_SOURCE_KEY: DEMO_SOURCE_VALUE,
                "destination": "test",
            },
        )[0]
        engine.start()
        _advance_automatic_demo(engine, automation, order_id)

        assert engine.get_order(order_id).status is ProductionOrderStatus.SCRAPPED
        with database.read_connection() as connection:
            replacement_events = connection.execute(
                """
                SELECT COUNT(*) AS count FROM factory_events
                WHERE event_type = 'production.component_replacement_queued'
                    AND json_extract(details_json, '$.order_id') = ?
                """,
                (order_id,),
            ).fetchone()["count"]
            limit_events = connection.execute(
                """
                SELECT COUNT(*) AS count FROM factory_events
                WHERE event_type = 'production.component_replacement_limit_reached'
                    AND json_extract(details_json, '$.order_id') = ?
                """,
                (order_id,),
            ).fetchone()["count"]
        assert replacement_events == 1
        assert limit_events == 1
        assert engine.inventory.get_bin(ComponentType.ALUMINIUM_BASE).quantity == 0
        assert engine.status is EngineStatus.STOPPED
    finally:
        database.close()


def test_automatic_final_test_rework_retests_then_scraps_exhausted_failure(
    tmp_path: Path,
) -> None:
    worker, services = _worker(tmp_path / "final-rework.db")
    testing_operations = services.engine.configuration.station("M06").operations
    services.engine.final_testing.configure_criteria(
        LampVariant.BASIC,
        {
            operation.name: (
                {"minimum": 10.0, "maximum": 20.0, "expected": 5.0}
                if operation is testing_operations[0]
                else {"minimum": 0.0, "maximum": 100.0}
            )
            for operation in testing_operations
        },
    )
    automation = BasicLampDemoAutomation(services.engine)
    try:
        worker.dispatch("start", ())
        order_id = services.engine.list_orders()[0].order_id
        _advance_automatic_demo(services.engine, automation, order_id)

        order = services.engine.get_order(order_id)
        assert order is not None
        assert order.status is ProductionOrderStatus.SCRAPPED
        with services.database.read_connection() as connection:
            outcomes = [
                row["outcome"]
                for row in connection.execute(
                    """
                    SELECT outcome FROM final_test_records
                    WHERE lamp_id = (
                        SELECT subject_id FROM machine_runtime_jobs
                        WHERE order_id = ? AND job_type = 'ASSEMBLY'
                        ORDER BY created_at DESC LIMIT 1
                    )
                    ORDER BY test_sequence
                    """,
                    (order_id,),
                )
            ]
        assert outcomes == ["REWORK_REQUIRED", "SCRAP_REQUIRED"]
    finally:
        _close_services(services)
