"""HMI and worker regression coverage for explicit component QC decisions."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from HMI.pages.qc import QualityControlPage
from HMI.workers import HMIWorker, RuntimeServices
from lampline.core.engine import ProductionEngine
from lampline.core.models import ComponentType, LampVariant
from lampline.production.quality import InspectionOutcome
from lampline.storage.database import Database


@pytest.fixture
def application() -> QApplication:
    instance = QApplication.instance()
    return instance if instance is not None else QApplication([])


def _pending_runtime(path: Path) -> tuple[Database, ProductionEngine, HMIWorker]:
    database = Database(path)
    engine = ProductionEngine(database)
    engine.set_simulation_speed(1)
    engine.request_production(
        LampVariant.BASIC,
        shipping_information={"purpose": "QC HMI regression"},
    )
    engine.start()
    cycle_time = max(
        engine.configuration.station(route.machine_id).cycle_time_seconds
        for route in engine.configuration.component_routes
    )
    engine.advance(cycle_time)
    assert len(engine.pending_component_inspections()) == 4
    services = RuntimeServices(database, engine, engine.fault_manager)
    worker = HMIWorker(lambda: services)
    worker._services = services
    return database, engine, worker


def test_pending_component_rows_expose_confirmed_decision_controls(
    application: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = QualityControlPage()
    decisions: list[tuple[object, ...]] = []
    page.decision_requested.connect(lambda *args: decisions.append(args))
    page.update_snapshot(
        {
            "pending_component_inspections": [
                {
                    "batch_id": "batch-pass",
                    "component": "Aluminium Base",
                    "machine_id": "M01",
                    "order_id": "order-pass",
                    "inspection_details": "Cycle 40.0s; initial inspection",
                },
                {
                    "batch_id": "batch-rework",
                    "component": "Adjustable Arm",
                    "machine_id": "M02",
                    "order_id": "order-rework",
                    "inspection_details": "Prior defect noted",
                },
                {
                    "batch_id": "batch-scrap",
                    "component": "LED Module",
                    "machine_id": "M04",
                    "order_id": "order-scrap",
                    "inspection_details": "Initial inspection",
                },
            ],
            "pending_final_tests": [],
            "component_inspections": [],
            "final_test_records": [],
            "rework_records": [],
            "scrap_records": [],
        }
    )
    panel = page.components_page
    assert panel.table.rowCount() == 3
    assert panel.table.item(0, 0).text() == "batch-pass"
    assert panel.table.item(0, 1).text() == "Aluminium Base"
    assert panel.table.item(0, 2).text() == "M01"
    assert panel.table.item(0, 3).text() == "order-pass"
    assert panel.table.item(0, 4).text() == "Cycle 40.0s; initial inspection"

    yes = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: yes)
    monkeypatch.setattr(
        "HMI.pages.qc.QInputDialog.getMultiLineText",
        lambda *args, **kwargs: ("Operator defect notes", True),
    )
    approve_button = panel.table.cellWidget(0, 5)
    rework_button = panel.table.cellWidget(1, 6)
    scrap_button = panel.table.cellWidget(2, 7)
    assert isinstance(approve_button, QPushButton)
    assert isinstance(rework_button, QPushButton)
    assert isinstance(scrap_button, QPushButton)
    approve_button.click()
    rework_button.click()
    scrap_button.click()

    assert decisions == [
        ("batch-pass", "PASS", "", "", None),
        (
            "batch-rework",
            "REWORK_REQUIRED",
            "Operator defect notes",
            "Operator defect notes",
            True,
        ),
        (
            "batch-scrap",
            "SCRAP_REQUIRED",
            "Operator defect notes",
            "Operator defect notes",
            False,
        ),
    ]


def test_worker_routes_pass_rework_and_scrap_through_engine(
    tmp_path: Path,
) -> None:
    database, engine, worker = _pending_runtime(tmp_path / "qc-decisions.db")
    try:
        pending = engine.pending_component_inspections()
        approved, repairable, scrap = pending[:3]
        errors: list[str] = []
        worker.error_occurred.connect(errors.append)

        worker.dispatch(
            "quality_decision",
            (approved.batch_id, InspectionOutcome.PASS.value, "", "", None),
        )
        approved_bin = engine.inventory.get_bin(approved.component_type)
        assert approved.batch_id in approved_bin.batch_ids
        approved_history = engine.quality.inspection_history(approved.batch_id)
        assert len(approved_history) == 1
        assert approved_history[0].outcome is InspectionOutcome.PASS

        worker.dispatch(
            "quality_decision",
            (
                repairable.batch_id,
                InspectionOutcome.REWORK_REQUIRED.value,
                "Loose connector",
                "Connector is repairable",
                True,
            ),
        )
        rework_history = engine.quality.inspection_history(repairable.batch_id)
        rework_records = engine.rework.rework_history(repairable.batch_id)
        assert rework_history[0].outcome is InspectionOutcome.REWORK_REQUIRED
        assert rework_history[0].timestamp.tzinfo is not None
        assert rework_history[0].defect_reason == "Connector is repairable"
        assert len(rework_records) == 1
        assert rework_records[0].status.value == "OPEN"
        assert repairable.batch_id not in engine.inventory.get_bin(
            repairable.component_type
        ).batch_ids

        worker.dispatch(
            "quality_decision",
            (
                scrap.batch_id,
                InspectionOutcome.SCRAP_REQUIRED.value,
                "Burnt LED",
                "Electrical damage is not repairable",
                False,
            ),
        )
        scrap_history = engine.quality.inspection_history(scrap.batch_id)
        scrap_record = engine.rework.get_scrap(scrap.batch_id)
        assert scrap_history[0].outcome is InspectionOutcome.SCRAP_REQUIRED
        assert scrap_record is not None
        assert scrap_record.source == "QUALITY_CONTROL"
        assert scrap.batch_id not in engine.inventory.get_bin(scrap.component_type).batch_ids

        with database.read_connection() as connection:
            quality_events = connection.execute(
                """
                SELECT details_json FROM factory_events
                WHERE event_type = 'quality.component_inspected'
                ORDER BY timestamp
                """
            ).fetchall()
            event_details = [json.loads(row["details_json"]) for row in quality_events]
            assert {
                (event["order_id"], event["batch_id"], event["outcome"])
                for event in event_details
            } >= {
                (approved.order_id, approved.batch_id, "PASS"),
                (repairable.order_id, repairable.batch_id, "REWORK_REQUIRED"),
                (scrap.order_id, scrap.batch_id, "SCRAP_REQUIRED"),
            }

        with pytest.raises(ValueError, match="not awaiting a QC decision"):
            engine.submit_component_inspection(
                approved.batch_id, InspectionOutcome.PASS
            )
        assert not errors
    finally:
        database.close()


def test_approved_batches_release_assembly_through_normal_scheduler(
    tmp_path: Path,
) -> None:
    database, engine, _worker = _pending_runtime(tmp_path / "qc-progress.db")
    try:
        engine.inventory.receive_material("Assembly fastener", 1)
        engine.inventory.set_bom_requirements(
            "assembly:Basic", {"Assembly fastener": 1}
        )
        for pending in engine.pending_component_inspections():
            engine.submit_component_inspection(pending.batch_id, InspectionOutcome.PASS)

        assembly_jobs = engine.machine_jobs("M05")
        assert any(job.status.value == "RUNNING" for job in assembly_jobs)
        assert all(
            engine.inventory.get_bin(component).quantity == 0
            for component in ComponentType
        )
    finally:
        database.close()
