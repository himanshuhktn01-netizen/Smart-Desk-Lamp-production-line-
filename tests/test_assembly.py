"""Tests for M05 final assembly and component genealogy."""

import pytest

from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import FinalAssembly, assembly_bom_name
from lampline.production.components import ComponentManufacturer
from lampline.production.inventory import (
    InsufficientComponentsError,
    InsufficientMaterialError,
    InventoryManager,
)
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "assembly.db")
    yield db
    db.close()


def approved_batch(database, component):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(component)
    station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
    manufacturer.advance(batch, station.cycle_time_seconds)
    QualityControl(database).inspect(batch, InspectionOutcome.PASS)
    return batch


def provision_components(database, inventory, components=tuple(ComponentType)):
    batches = {}
    for component in components:
        batch = approved_batch(database, component)
        inventory.deposit(batch.batch_id, component)
        batches[component] = batch.batch_id
    return batches


def test_assembles_each_variant_with_exact_component_genealogy(database):
    inventory = InventoryManager(database)
    assemblies = FinalAssembly(database, inventory)
    inventory.receive_material("Assembly material", 3, unit="pieces")
    for variant in LampVariant:
        inventory.set_bom_requirements(
            assembly_bom_name(variant), {"Assembly material": 1}
        )
    expected_steps = PRODUCTION_CONFIGURATION.station("M05").operations

    records = []
    for variant in LampVariant:
        expected_batches = provision_components(database, inventory)
        record = assemblies.assemble(variant)
        records.append(record)

        assert record.variant is variant
        assert record.lamp.components == tuple(ComponentType)
        assert set(record.component_batch_ids) == set(ComponentType)
        assert record.component_batch_ids == expected_batches
        assert record.assembled_at.tzinfo is not None
        assert record.cycle_time_seconds == 69
        assert [(step.name, step.duration_seconds) for step in record.steps] == [
            (operation.name, operation.duration_seconds)
            for operation in expected_steps
        ]
        assert all(inventory.get_bin(component).quantity == 0 for component in ComponentType)

        persisted = assemblies.get_assembly(record.lamp_id)
        assert persisted == record

    assert len({record.lamp_id for record in records}) == 3
    assert inventory.get_material_stock("Assembly material").quantity == 0


def test_assembly_missing_components_and_bom_shortage_roll_back_atomically(database):
    inventory = InventoryManager(database)
    assemblies = FinalAssembly(database, inventory)
    inventory.set_bom_requirements(
        assembly_bom_name(LampVariant.BASIC), {"Assembly material": 1}
    )
    provision_components(database, inventory, tuple(ComponentType)[:-1])

    with pytest.raises(InsufficientComponentsError):
        assemblies.assemble(LampVariant.BASIC)
    assert [
        inventory.get_bin(component).quantity for component in tuple(ComponentType)[:-1]
    ] == [1, 1, 1]

    missing_component = tuple(ComponentType)[-1]
    batch = approved_batch(database, missing_component)
    inventory.deposit(batch.batch_id, missing_component)
    with pytest.raises(InsufficientMaterialError):
        assemblies.assemble(LampVariant.BASIC)
    assert all(inventory.get_bin(component).quantity == 1 for component in ComponentType)
    assert assemblies.get_assembly("not-a-lamp") is None

    inventory.receive_material("Assembly material", 1, unit="pieces")
    record = assemblies.assemble(LampVariant.BASIC)
    assert record.lamp_id
    assert all(inventory.get_bin(component).quantity == 0 for component in ComponentType)
