"""Tests for repair, reinspection, and permanent scrap workflows."""

import pytest

from lampline.core.models import ComponentType
from lampline.production.components import ComponentManufacturer
from lampline.production.inventory import (
    ComponentNotApprovedError,
    InventoryManager,
)
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.rework import ReworkManager, ReworkStatus
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "rework.db")
    yield db
    db.close()


def manufactured_batch(component=ComponentType.ADJUSTABLE_ARM):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(component)
    station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
    manufacturer.advance(batch, station.cycle_time_seconds)
    return batch


def repairable_inspection(quality, batch):
    return quality.inspect(
        batch,
        InspectionOutcome.REWORK_REQUIRED,
        defect_description="Loose arm joint",
        defect_reason="Insufficient joint torque",
        repairable=True,
    )


def test_repairable_defect_rework_and_successful_reinspection_allow_bin_entry(database):
    batch = manufactured_batch()
    quality = QualityControl(database)
    rework_manager = ReworkManager(database)
    inventory = InventoryManager(database)

    initial_inspection = repairable_inspection(quality, batch)
    rework = rework_manager.process_inspection(
        initial_inspection, assigned_to="Technician A"
    )
    assert rework.component_batch_id == batch.batch_id
    assert rework.component_type is ComponentType.ADJUSTABLE_ARM
    assert rework.assigned_to == "Technician A"
    assert rework.status is ReworkStatus.OPEN

    repaired = rework_manager.complete_repair(
        rework.rework_id, "Retorqued and secured the joint"
    )
    assert repaired.status is ReworkStatus.AWAITING_REINSPECTION
    assert repaired.repair_actions == "Retorqued and secured the joint"
    assert repaired.repaired_at is not None
    with pytest.raises(ValueError, match="already been routed"):
        rework_manager.process_inspection(initial_inspection)

    reinspection = quality.inspect(batch, InspectionOutcome.PASS)
    completed = rework_manager.process_inspection(reinspection)
    assert completed.status is ReworkStatus.COMPLETED
    assert completed.reinspection_id == reinspection.inspection_id
    assert completed.completed_at is not None
    assert len(quality.inspection_history(batch.batch_id)) == 2

    inventory.deposit(batch.batch_id, batch.component)
    assert inventory.get_bin(batch.component).batch_ids == (batch.batch_id,)


def test_failed_reinspection_sends_repaired_component_to_scrap(database):
    batch = manufactured_batch(ComponentType.LED_MODULE)
    quality = QualityControl(database)
    rework_manager = ReworkManager(database)
    inventory = InventoryManager(database)

    first = repairable_inspection(quality, batch)
    rework = rework_manager.process_inspection(first)
    rework_manager.complete_repair(rework.rework_id, "Replaced solder joint")

    failed_reinspection = quality.inspect(
        batch,
        InspectionOutcome.REWORK_REQUIRED,
        defect_description="Intermittent connection",
        defect_reason="Failed electrical continuity",
        repairable=True,
    )
    scrap = rework_manager.process_inspection(failed_reinspection)

    assert scrap.source == "REWORK"
    assert scrap.component_batch_id == batch.batch_id
    assert rework_manager.get_rework(rework.rework_id).status is ReworkStatus.FAILED
    assert rework_manager.get_scrap(batch.batch_id) == scrap
    with pytest.raises(ComponentNotApprovedError):
        inventory.deposit(batch.batch_id, batch.component)
    with pytest.raises(ValueError, match="cannot be inspected"):
        quality.inspect(batch, InspectionOutcome.PASS)


def test_nonrepairable_defect_goes_directly_to_scrap(database):
    batch = manufactured_batch(ComponentType.PLASTIC_HOUSING)
    quality = QualityControl(database)
    rework_manager = ReworkManager(database)

    inspection = quality.inspect(
        batch,
        InspectionOutcome.SCRAP_REQUIRED,
        defect_description="Cracked housing",
        defect_reason="Moulding fracture",
        repairable=False,
    )
    scrap = rework_manager.process_inspection(inspection)

    assert scrap.source == "QUALITY_CONTROL"
    assert scrap.reason == "Moulding fracture: Cracked housing"
    assert rework_manager.rework_history(batch.batch_id) == ()
    assert rework_manager.scrap_history() == (scrap,)


def test_component_cannot_be_scrapped_twice_or_reused(database):
    batch = manufactured_batch()
    quality = QualityControl(database)
    rework_manager = ReworkManager(database)

    inspection = quality.inspect(
        batch,
        InspectionOutcome.SCRAP_REQUIRED,
        defect_description="Bent arm",
        defect_reason="Irreversible deformation",
        repairable=False,
    )
    rework_manager.process_inspection(inspection)

    with pytest.raises(ValueError, match="cannot be inspected"):
        quality.inspect(
            batch,
            InspectionOutcome.SCRAP_REQUIRED,
            defect_description="Duplicate",
            defect_reason="Duplicate",
            repairable=False,
        )
    with pytest.raises(ValueError, match="terminal scrap disposition"):
        rework_manager.process_inspection(inspection)


def test_quality_rework_and_scrap_records_persist_after_reopen(tmp_path):
    path = tmp_path / "persistent-rework.db"
    batch = manufactured_batch()
    with Database(path) as database:
        quality = QualityControl(database)
        manager = ReworkManager(database)
        inspection = repairable_inspection(quality, batch)
        rework = manager.process_inspection(inspection)
        manager.complete_repair(rework.rework_id, "Adjusted and tightened arm")
        failed = quality.inspect(
            batch,
            InspectionOutcome.SCRAP_REQUIRED,
            defect_description="Arm still unstable",
            defect_reason="Stability criteria not met",
            repairable=False,
        )
        scrap = manager.process_inspection(failed)
        batch_id = batch.batch_id
        rework_id = rework.rework_id

    with Database(path) as reopened:
        quality = QualityControl(reopened)
        manager = ReworkManager(reopened)
        assert len(quality.inspection_history(batch_id)) == 2
        assert manager.get_rework(rework_id).status is ReworkStatus.FAILED
        assert manager.get_scrap(batch_id).scrap_id == scrap.scrap_id
