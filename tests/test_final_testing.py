"""Tests for explicit M06 final-testing records and outcomes."""

import pytest

from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import FinalAssembly, assembly_bom_name
from lampline.production.components import ComponentManufacturer
from lampline.production.final_testing import (
    FinalTestOutcome,
    FinalTesting,
    OperationTestResult,
)
from lampline.production.inventory import InventoryManager
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database


def provision_components(database, inventory):
    manufacturer = ComponentManufacturer()
    quality = QualityControl(database)
    for component in ComponentType:
        batch = manufacturer.create_batch(component)
        station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
        manufacturer.advance(batch, station.cycle_time_seconds)
        quality.inspect(batch, InspectionOutcome.PASS)
        inventory.deposit(batch.batch_id, component)


def criteria_for(variant):
    operations = PRODUCTION_CONFIGURATION.station("M06").operations
    return {
        operation.name: {
            "profile": f"{variant.value}:{operation.name}",
            "criterion_source": "user configured",
        }
        for operation in operations
    }


def operation_results(*, failing_operation=None):
    operations = PRODUCTION_CONFIGURATION.station("M06").operations
    return {
        operation.name: OperationTestResult(
            measured_values={"observation": f"recorded {operation.name}"},
            passed=operation.name != failing_operation,
            defect_reason=(
                f"explicitly recorded issue in {operation.name}"
                if operation.name == failing_operation
                else ""
            ),
        )
        for operation in operations
    }


def test_variant_criteria_explicit_outcomes_and_complete_test_history(tmp_path):
    path = tmp_path / "final-testing.db"
    with Database(path) as database:
        inventory = InventoryManager(database)
        inventory.receive_material("Assembly material", 3, unit="pieces")
        for variant in LampVariant:
            inventory.set_bom_requirements(
                assembly_bom_name(variant), {"Assembly material": 1}
            )
        assemblies = FinalAssembly(database, inventory)
        lamps = {}
        for variant in LampVariant:
            provision_components(database, inventory)
            lamps[variant] = assemblies.assemble(variant)

        testing = FinalTesting(database)
        for variant in LampVariant:
            testing.configure_criteria(variant, criteria_for(variant))
        assert testing.get_criteria(LampVariant.SMART) == criteria_for(LampVariant.SMART)

        passed = testing.run_tests(
            lamps[LampVariant.BASIC].lamp_id,
            operation_results(),
            FinalTestOutcome.PASS,
        )
        rework = testing.run_tests(
            lamps[LampVariant.SMART].lamp_id,
            operation_results(failing_operation="brightness test"),
            FinalTestOutcome.REWORK_REQUIRED,
            defect_reason="brightness requires review",
        )
        scrapped = testing.run_tests(
            lamps[LampVariant.PREMIUM].lamp_id,
            operation_results(failing_operation="variant-specific test"),
            FinalTestOutcome.SCRAP_REQUIRED,
            defect_reason="premium variant test failed",
        )

        assert passed.cycle_time_seconds == 45
        assert [operation.duration_seconds for operation in passed.operations] == [
            5, 8, 8, 7, 7, 10
        ]
        assert passed.variant is LampVariant.BASIC
        assert rework.outcome is FinalTestOutcome.REWORK_REQUIRED
        assert not rework.operations[1].passed
        assert rework.operations[1].defect_reason
        assert scrapped.outcome is FinalTestOutcome.SCRAP_REQUIRED
        assert testing.test_history(lamps[LampVariant.SMART].lamp_id) == (rework,)

        with pytest.raises(ValueError, match="all test operations to pass"):
            testing.run_tests(
                lamps[LampVariant.SMART].lamp_id,
                operation_results(failing_operation="Power test"),
                FinalTestOutcome.PASS,
            )

        smart_lamp_id = lamps[LampVariant.SMART].lamp_id
        basic_lamp_id = lamps[LampVariant.BASIC].lamp_id
        smart_test_id = rework.test_id

    with Database(path) as reopened:
        history = FinalTesting(reopened).test_history(smart_lamp_id)
        assert len(history) == 1
        assert history[0].test_id == smart_test_id
        assert history[0].outcome is FinalTestOutcome.REWORK_REQUIRED
        assert history[0].variant is LampVariant.SMART
        assert FinalTesting(reopened).test_history(basic_lamp_id)[0].outcome is FinalTestOutcome.PASS


def test_final_testing_requires_variant_criteria_and_full_explicit_results(tmp_path):
    path = tmp_path / "criteria.db"
    with Database(path) as database:
        inventory = InventoryManager(database)
        inventory.receive_material("Assembly material", 1, unit="pieces")
        inventory.set_bom_requirements(
            assembly_bom_name(LampVariant.BASIC), {"Assembly material": 1}
        )
        provision_components(database, inventory)
        lamp = FinalAssembly(database, inventory).assemble(LampVariant.BASIC)
        testing = FinalTesting(database)

        with pytest.raises(ValueError, match="every configured test operation"):
            testing.configure_criteria(
                LampVariant.BASIC, {"Power test": {"profile": "basic"}}
            )
        testing.configure_criteria(LampVariant.BASIC, criteria_for(LampVariant.BASIC))

        incomplete = operation_results()
        incomplete.pop("USB-C test")
        with pytest.raises(ValueError, match="every configured test operation"):
            testing.run_tests(lamp.lamp_id, incomplete, FinalTestOutcome.PASS)
