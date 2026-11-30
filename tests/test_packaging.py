"""Tests for M07 packaging and shipping traceability."""

import pytest

from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import FinalAssembly, assembly_bom_name
from lampline.production.components import ComponentManufacturer
from lampline.production.final_testing import (
    FinalTestOutcome,
    FinalTesting,
    OperationTestResult,
)
from lampline.production.inventory import (
    InsufficientMaterialError,
    InventoryManager,
)
from lampline.production.packaging import (
    DuplicatePackagingError,
    FinalTestNotPassedError,
    Packaging,
    packaging_bom_name,
)
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database


def prepare_lamp(database, inventory, variant):
    inventory.receive_material("Assembly material", 1, unit="piece")
    inventory.set_bom_requirements(
        assembly_bom_name(variant), {"Assembly material": 1}
    )
    manufacturer = ComponentManufacturer()
    quality = QualityControl(database)
    for component in ComponentType:
        batch = manufacturer.create_batch(component)
        station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
        manufacturer.advance(batch, station.cycle_time_seconds)
        quality.inspect(batch, InspectionOutcome.PASS)
        inventory.deposit(batch.batch_id, component)

    lamp = FinalAssembly(database, inventory).assemble(variant)
    testing = FinalTesting(database)
    criteria = {
        operation.name: {"profile": f"{variant.value}:{operation.name}"}
        for operation in PRODUCTION_CONFIGURATION.station("M06").operations
    }
    testing.configure_criteria(variant, criteria)
    results = {
        operation.name: OperationTestResult(
            measured_values={"observation": "recorded"},
            passed=True,
        )
        for operation in PRODUCTION_CONFIGURATION.station("M06").operations
    }
    return lamp, testing, results


def test_packaging_requires_latest_pass_consumes_variant_bom_and_persists(tmp_path):
    path = tmp_path / "packaging.db"
    variant = LampVariant.PREMIUM
    with Database(path) as database:
        inventory = InventoryManager(database)
        lamp, testing, passing_results = prepare_lamp(database, inventory, variant)

        materials = {"Premium carton": 1, "Premium accessory": 2}
        inventory.set_bom_requirements(packaging_bom_name(variant), materials)
        inventory.receive_material("Premium carton", 1, unit="piece")
        # Leave one unit short to verify the whole packaging transaction rolls back.
        inventory.receive_material("Premium accessory", 1, unit="piece")

        failed_results = dict(passing_results)
        failed_results["Power test"] = OperationTestResult(
            measured_values={"observation": "failure recorded"},
            passed=False,
            defect_reason="power test requires investigation",
        )
        testing.run_tests(
            lamp.lamp_id,
            failed_results,
            FinalTestOutcome.REWORK_REQUIRED,
            defect_reason="power test failed",
        )
        with pytest.raises(FinalTestNotPassedError):
            Packaging(database, inventory).package(
                lamp.lamp_id, {"carrier": "Example", "tracking": "T-1"}
            )
        assert inventory.get_material_stock("Premium carton").quantity == 1

        testing.run_tests(lamp.lamp_id, passing_results, FinalTestOutcome.PASS)
        packaging = Packaging(database, inventory)
        shipping = {"carrier": "Example", "tracking": "T-1"}
        with pytest.raises(InsufficientMaterialError):
            packaging.package(lamp.lamp_id, shipping)
        assert inventory.get_material_stock("Premium carton").quantity == 1
        assert inventory.get_material_stock("Premium accessory").quantity == 1
        assert packaging.get_package(lamp.lamp_id) is None

        inventory.receive_material("Premium accessory", 1, unit="piece")
        package = packaging.package(lamp.lamp_id, shipping)
        assert package.lamp_id == lamp.lamp_id
        assert package.variant is variant
        assert package.final_test_id == testing.test_history(lamp.lamp_id)[-1].test_id
        assert package.shipping_information == shipping
        assert package.cycle_time_seconds == 35
        assert [(operation.name, operation.duration_seconds) for operation in package.operations] == [
            (operation.name, operation.duration_seconds)
            for operation in PRODUCTION_CONFIGURATION.station("M07").operations
        ]
        assert {name: usage.quantity for name, usage in package.material_usage.items()} == materials
        assert inventory.get_material_stock("Premium carton").quantity == 0
        assert inventory.get_material_stock("Premium accessory").quantity == 0

        with pytest.raises(DuplicatePackagingError):
            packaging.package(lamp.lamp_id, shipping)
        package_id = package.package_id
        lamp_id = lamp.lamp_id

    with Database(path) as reopened:
        persisted = Packaging(reopened, InventoryManager(reopened)).get_package(lamp_id)
        assert persisted is not None
        assert persisted.package_id == package_id
        assert persisted.shipping_information == shipping
        assert persisted.material_usage["Premium accessory"].quantity == 2
        assert persisted.material_usage["Premium accessory"].unit == "piece"
        assert persisted.cycle_time_seconds == 35


def test_packaging_rejects_empty_or_non_json_shipping_information(tmp_path):
    with Database(tmp_path / "invalid-shipping.db") as database:
        inventory = InventoryManager(database)
        with pytest.raises(ValueError, match="non-empty mapping"):
            Packaging(database, inventory).package("unknown", {})
        with pytest.raises(ValueError, match="JSON serializable"):
            Packaging(database, inventory).package(
                "unknown", {"unsupported": object()}
            )
