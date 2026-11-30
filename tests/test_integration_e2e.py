"""Deterministic end-to-end production-line integration scenarios."""

from datetime import datetime, timedelta, timezone

import pytest

from lampline.core.engine import EngineStatus, ProductionEngine, ProductionOrderStatus
from lampline.core.models import ComponentType, LampVariant
from lampline.production.final_testing import FinalTestOutcome, OperationTestResult
from lampline.production.inventory import InsufficientMaterialError
from lampline.production.quality import InspectionOutcome
from lampline.production.stations import PRODUCTION_CONFIGURATION
from lampline.storage.database import Database


class DeterministicClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        value = self.current
        self.current += timedelta(microseconds=1)
        return value


def configure_variant(engine: ProductionEngine, variant: LampVariant) -> None:
    engine.inventory.receive_material("Assembly fastener", 10, unit="piece")
    engine.inventory.set_bom_requirements(
        f"assembly:{variant.value}", {"Assembly fastener": 1}
    )
    engine.inventory.receive_material("Carton", 10, unit="piece")
    engine.inventory.set_bom_requirements(
        f"packaging:{variant.value}", {"Carton": 1}
    )
    engine.final_testing.configure_criteria(
        variant,
        {
            operation.name: {"variant": variant.value, "check": operation.name}
            for operation in PRODUCTION_CONFIGURATION.station("M06").operations
        },
    )


def passing_results() -> dict[str, OperationTestResult]:
    return {
        operation.name: OperationTestResult(
            measured_values={"result": "PASS"},
            passed=True,
        )
        for operation in PRODUCTION_CONFIGURATION.station("M06").operations
    }


@pytest.mark.parametrize("variant", [LampVariant.BASIC, LampVariant.SMART, LampVariant.PREMIUM])
def test_e2e_complete_variant_journey(tmp_path, variant: LampVariant) -> None:
    path = tmp_path / f"{variant.value.lower()}-journey.db"
    with Database(path) as database:
        engine = ProductionEngine(database, clock=DeterministicClock())
        configure_variant(engine, variant)
        engine.set_simulation_speed(1)
        (order_id,) = engine.request_production(
            variant,
            shipping_information={"carrier": "E2E carrier", "destination": "Test"},
        )
        engine.start()
        engine.advance(40)
        pending = engine.pending_component_inspections()
        assert len(pending) == 4
        for batch in pending:
            engine.submit_component_inspection(batch.batch_id, InspectionOutcome.PASS)
        engine.advance(200)
        assert len(engine.pending_final_tests()) == 1
        engine.submit_final_test_results(
            order_id, passing_results(), FinalTestOutcome.PASS
        )
        engine.advance(200)

        assert engine.actual_output_count() == 1
        assert engine.get_order(order_id).status is ProductionOrderStatus.PACKAGED
        assembly_jobs = [
            job for job in engine.machine_jobs("M05") if job.order_id == order_id
        ]
        lamp_id = assembly_jobs[-1].subject_id
        assembly = engine.assembly.get_assembly(lamp_id)
        assert assembly is not None
        assert set(assembly.component_batch_ids) == set(ComponentType)


def test_e2e_rejection_rework_reinspection_and_scrap(tmp_path) -> None:
    with Database(tmp_path / "rework.db") as database:
        engine = ProductionEngine(database, clock=DeterministicClock())
        configure_variant(engine, LampVariant.BASIC)
        engine.set_simulation_speed(1)
        engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Test"},
        )
        engine.start()
        engine.advance(40)
        pending = engine.pending_component_inspections()
        repair_batch = pending[0]
        engine.submit_component_inspection(
            repair_batch.batch_id,
            InspectionOutcome.REWORK_REQUIRED,
            defect_description="Tolerance issue",
            defect_reason="Configured repairable defect",
            repairable=True,
        )
        engine.complete_component_rework(repair_batch.batch_id, "Corrected and deburred")
        engine.submit_component_inspection(repair_batch.batch_id, InspectionOutcome.PASS)

        other = next(
            batch for batch in pending if batch.batch_id != repair_batch.batch_id
        )
        engine.submit_component_inspection(
            other.batch_id,
            InspectionOutcome.SCRAP_REQUIRED,
            defect_description="Crack",
            defect_reason="Non-repairable structural defect",
            repairable=False,
        )
        engine.advance(200)
        assert len(engine.rework.rework_history(repair_batch.batch_id)) == 1
        assert engine.rework.rework_history(repair_batch.batch_id)[0].status.value == "COMPLETED"
        assert engine.actual_output_count() == 0


def test_e2e_missing_material_does_not_block_unrelated_machines(tmp_path) -> None:
    with Database(tmp_path / "shortage.db") as database:
        engine = ProductionEngine(database, clock=DeterministicClock())
        engine.set_simulation_speed(1)
        engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Test"},
        )
        engine.start()
        engine.advance(40)
        for pending in engine.pending_component_inspections():
            engine.submit_component_inspection(pending.batch_id, InspectionOutcome.PASS)
        engine.advance(1)
        assert engine.get_order(engine.list_orders()[0].order_id).status is ProductionOrderStatus.WAITING_ASSEMBLY_MATERIAL
        assert engine.machine_state("M05").value == "Blocked/Waiting"
        assert engine.machine_state("M01").value != "Fault"


def test_e2e_full_bin_blocks_only_corresponding_route(tmp_path) -> None:
    with Database(tmp_path / "full-bin.db") as database:
        engine = ProductionEngine(database, clock=DeterministicClock())
        engine.inventory.set_bin_capacity(ComponentType.ALUMINIUM_BASE, 1)
        engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Test"},
        )
        engine.start()
        engine.advance(40)
        pending = engine.pending_component_inspections()
        base = next(
            batch
            for batch in pending
            if batch.component_type is ComponentType.ALUMINIUM_BASE
        )
        engine.submit_component_inspection(base.batch_id, InspectionOutcome.PASS)
        assert engine.inventory.get_bin("ALUMINIUM_BASE").quantity == 1


def test_e2e_failed_final_test_prevents_packaging(tmp_path) -> None:
    with Database(tmp_path / "failed-test.db") as database:
        engine = ProductionEngine(database, clock=DeterministicClock())
        configure_variant(engine, LampVariant.BASIC)
        engine.set_simulation_speed(1)
        (order_id,) = engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Test"},
        )
        engine.start()
        engine.advance(40)
        for pending in engine.pending_component_inspections():
            engine.submit_component_inspection(pending.batch_id, InspectionOutcome.PASS)
        engine.advance(200)
        results = passing_results()
        first = next(iter(results))
        results[first] = OperationTestResult(
            measured_values={"result": "FAIL"},
            passed=False,
            defect_reason="Deterministic test failure",
        )
        engine.submit_final_test_results(
            order_id,
            results,
            FinalTestOutcome.SCRAP_REQUIRED,
            defect_reason="Deterministic test failure",
        )
        engine.advance(100)
        assert engine.actual_output_count() == 0
        assert engine.get_order(order_id).status is ProductionOrderStatus.SCRAPPED


def test_e2e_persistence_and_duplicate_processing(tmp_path) -> None:
    path = tmp_path / "persist.db"
    with Database(path) as database:
        engine = ProductionEngine(database, clock=DeterministicClock())
        configure_variant(engine, LampVariant.BASIC)
        (order_id,) = engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Persist"},
        )
        engine.start()
        engine.advance(40)
        for pending in engine.pending_component_inspections():
            engine.submit_component_inspection(pending.batch_id, InspectionOutcome.PASS)
        engine.advance(200)
        engine.submit_final_test_results(
            order_id, passing_results(), FinalTestOutcome.PASS
        )
        engine.advance(200)
        lamp_id = engine.machine_jobs("M07")[0].subject_id

    with Database(path) as reopened:
        restored = ProductionEngine(reopened, clock=DeterministicClock())
        assert restored.actual_output_count() == 1
        assert restored.get_order(order_id).status is ProductionOrderStatus.PACKAGED
        assert restored.assembly.get_assembly(lamp_id) is not None
