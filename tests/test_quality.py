"""Tests for explicit component quality decisions and inspection history."""

from datetime import datetime, timezone

import pytest

from lampline.core.models import ComponentType
from lampline.production.components import ComponentManufacturer
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "quality.db")
    yield db
    db.close()


def manufactured_batch(component=ComponentType.ALUMINIUM_BASE):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(component)
    station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
    manufacturer.advance(batch, station.cycle_time_seconds)
    return batch


def test_inspection_records_explicit_pass_result_and_metadata(database):
    batch = manufactured_batch(ComponentType.LED_MODULE)
    inspected_at = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)

    record = QualityControl(database).inspect(
        batch,
        InspectionOutcome.PASS,
        inspected_at=inspected_at,
    )

    assert record.component_batch_id == batch.batch_id
    assert record.component_type is ComponentType.LED_MODULE
    assert record.machine_id == "M04"
    assert record.timestamp == inspected_at
    assert record.outcome is InspectionOutcome.PASS
    assert QualityControl(database).get_inspection(record.inspection_id) == record
    with database.read_connection() as connection:
        assert connection.execute(
            "SELECT status FROM component_batches WHERE batch_id = ?",
            (batch.batch_id,),
        ).fetchone()["status"] == "APPROVED"


@pytest.mark.parametrize(
    ("outcome", "repairable"),
    [
        (InspectionOutcome.REWORK_REQUIRED, False),
        (InspectionOutcome.SCRAP_REQUIRED, True),
    ],
)
def test_defect_result_requires_matching_repairability(database, outcome, repairable):
    batch = manufactured_batch()

    with pytest.raises(ValueError, match="repairable|non-repairable"):
        QualityControl(database).inspect(
            batch,
            outcome,
            defect_description="Surface defect",
            defect_reason="Coating damage",
            repairable=repairable,
        )


def test_failed_inspection_requires_defect_description_and_reason(database):
    batch = manufactured_batch()
    with pytest.raises(ValueError, match="defect description and reason"):
        QualityControl(database).inspect(
            batch,
            InspectionOutcome.REWORK_REQUIRED,
            defect_description="Loose joint",
            repairable=True,
        )


def test_incomplete_or_already_disposed_batch_cannot_be_inspected(database):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.PLASTIC_HOUSING)
    quality = QualityControl(database)

    with pytest.raises(ValueError, match="manufactured"):
        quality.inspect(batch, InspectionOutcome.PASS)

    manufacturer.advance(batch, PRODUCTION_CONFIGURATION.station("M03").cycle_time_seconds)
    first = quality.inspect(batch, InspectionOutcome.PASS)
    assert first.outcome is InspectionOutcome.PASS
    with pytest.raises(ValueError, match="cannot be inspected"):
        quality.inspect(batch, InspectionOutcome.PASS)


def test_batch_must_match_configured_component_route(database):
    batch = manufactured_batch(ComponentType.LED_MODULE)
    batch.machine_id = "M01"

    with pytest.raises(ValueError, match="configured component route"):
        QualityControl(database).inspect(batch, InspectionOutcome.PASS)