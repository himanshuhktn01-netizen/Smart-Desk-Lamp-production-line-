"""Basic Lamp demonstration demand and deterministic automatic production."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Optional
from uuid import uuid4

from lampline.core.engine import (
    PendingComponentInspection,
    ProductionEngine,
    ProductionOrder,
    ProductionOrderStatus,
)
from lampline.core.machine import JobKind, RuntimeJobStatus
from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import assembly_bom_name
from lampline.production.final_testing import (
    FinalTestOutcome,
    OperationTestResult,
)
from lampline.production.packaging import packaging_bom_name
from lampline.production.quality import InspectionOutcome
from lampline.production.stations import OperationConfiguration


DEMO_SOURCE_KEY = "demo_source"
DEMO_SOURCE_VALUE = "MAIN_BASIC_LAMP_DEMO"
DEMO_RUN_KEY = "demo_run_id"
DEMO_LOGICAL_ORDER_KEY = "demo_logical_order_id"
DEMO_LOGICAL_ORDER_NUMBER_KEY = "demo_logical_order_number"
DEMO_LOGICAL_ORDER_COUNT_KEY = "demo_logical_order_count"
DEMO_ORDER_QUANTITY_KEY = "demo_order_quantity"
DEMO_ORDER_COUNT = 10
DEMO_LAMPS_PER_ORDER = 6
DEMO_TOTAL_QUANTITY = DEMO_ORDER_COUNT * DEMO_LAMPS_PER_ORDER

_TERMINAL_ORDER_STATUSES = {
    ProductionOrderStatus.PACKAGED,
    ProductionOrderStatus.SCRAPPED,
}
_DEFAULT_ASSEMBLY_BOM = {"Demo assembly fasteners": 1}
_DEFAULT_PACKAGING_BOM = {"Demo packaging carton": 1}
_DEFAULT_TEST_CRITERIA = {
    "minimum": 0.0,
    "maximum": 100.0,
    "unit": "simulated score",
}

ComponentDecision = Callable[
    [PendingComponentInspection, int],
    tuple[InspectionOutcome, str, str, Optional[bool]],
]
FinalTestDecision = Callable[[str, int], FinalTestOutcome]


def ensure_basic_lamp_demo_demand(engine: ProductionEngine) -> str | None:
    """Create or complete one idempotent run of ten six-lamp logical orders."""

    demo_orders = tuple(
        order
        for order in engine.list_orders()
        if order.shipping_information.get(DEMO_SOURCE_KEY) == DEMO_SOURCE_VALUE
    )
    active_runs: dict[str, list[ProductionOrder]] = {}
    legacy_active = False
    for order in demo_orders:
        if order.status in _TERMINAL_ORDER_STATUSES:
            continue
        run_id = order.shipping_information.get(DEMO_RUN_KEY)
        if isinstance(run_id, str) and run_id:
            active_runs.setdefault(run_id, []).append(order)
        else:
            legacy_active = True

    if active_runs:
        run_id = min(
            active_runs,
            key=lambda key: min(order.requested_at for order in active_runs[key]),
        )
    elif legacy_active:
        return None
    else:
        run_id = str(uuid4())

    existing_counts: dict[str, int] = {}
    for order in demo_orders:
        if order.shipping_information.get(DEMO_RUN_KEY) != run_id:
            continue
        logical_order_id = order.shipping_information.get(DEMO_LOGICAL_ORDER_KEY)
        if isinstance(logical_order_id, str):
            existing_counts[logical_order_id] = (
                existing_counts.get(logical_order_id, 0) + 1
            )

    for order_number in range(1, DEMO_ORDER_COUNT + 1):
        logical_order_id = f"{run_id}-order-{order_number:02d}"
        existing_quantity = existing_counts.get(logical_order_id, 0)
        if existing_quantity > DEMO_LAMPS_PER_ORDER:
            raise RuntimeError(
                f"logical demo order {logical_order_id} exceeds its configured quantity"
            )
        missing_quantity = DEMO_LAMPS_PER_ORDER - existing_quantity
        if not missing_quantity:
            continue
        engine.request_production(
            LampVariant.BASIC,
            quantity=missing_quantity,
            shipping_information={
                DEMO_SOURCE_KEY: DEMO_SOURCE_VALUE,
                "destination": "MAIN HMI demonstration",
                DEMO_RUN_KEY: run_id,
                DEMO_LOGICAL_ORDER_KEY: logical_order_id,
                DEMO_LOGICAL_ORDER_NUMBER_KEY: order_number,
                DEMO_LOGICAL_ORDER_COUNT_KEY: DEMO_ORDER_COUNT,
                DEMO_ORDER_QUANTITY_KEY: DEMO_LAMPS_PER_ORDER,
                "demo_total_quantity": DEMO_TOTAL_QUANTITY,
            },
        )
    engine.allocate_approved_fifo_stock(
        order.order_id
        for order in engine.list_orders()
        if order.shipping_information.get(DEMO_RUN_KEY) == run_id
        and order.status not in _TERMINAL_ORDER_STATUSES
    )
    return run_id


class BasicLampDemoAutomation:
    """Run the automatic Basic-only quality, material, and recovery workflow."""

    def __init__(
        self,
        engine: ProductionEngine,
        *,
        component_decision: Optional[ComponentDecision] = None,
        final_test_decision: Optional[FinalTestDecision] = None,
        max_final_test_retries: int = 1,
    ) -> None:
        if (
            isinstance(max_final_test_retries, bool)
            or not isinstance(max_final_test_retries, int)
            or max_final_test_retries < 0
        ):
            raise ValueError("max_final_test_retries must be a non-negative integer")
        self.engine = engine
        self._component_decision = component_decision
        self._final_test_decision = final_test_decision
        self.max_final_test_retries = max_final_test_retries

    def step(self) -> None:
        """Advance automatic work that is ready for a non-machine decision."""

        demo_orders = self._demo_orders()
        if not demo_orders:
            return
        self._ensure_materials(demo_orders)
        demo_order_ids = {order.order_id for order in demo_orders}

        for machine in self.engine.configuration.stations:
            for job in self.engine.machine_jobs(machine.machine_id):
                if (
                    job.order_id in demo_order_ids
                    and job.kind is JobKind.COMPONENT
                    and job.status is RuntimeJobStatus.WAITING_REWORK
                    and job.subject_id is not None
                ):
                    self.engine.complete_component_rework(
                        job.subject_id,
                        "Automatic simulated repair; deterministic healthy inputs restored.",
                        decision_source="automatic_demo",
                    )

        for pending in self.engine.pending_component_inspections():
            if pending.order_id not in demo_order_ids:
                continue
            self._inspect_component(pending)

        for pending in self.engine.pending_final_tests():
            if pending.order_id not in demo_order_ids:
                continue
            self._test_lamp(pending.order_id, pending.lamp_id, pending.variant)

        for order in self._demo_orders():
            if order.status is not ProductionOrderStatus.WAITING_FINAL_REWORK:
                continue
            history = self.engine.final_testing.test_history(
                self._lamp_for_order(order.order_id)
            )
            self.engine.resubmit_after_final_rework(
                order.order_id,
                repair_actions=(
                    "Automatic simulated product repair."
                    if len(history) <= self.max_final_test_retries
                    else "Retest after bounded recovery; exhausted failures route to scrap."
                ),
                decision_source="automatic_demo",
            )

    def _demo_orders(self) -> tuple[ProductionOrder, ...]:
        return tuple(
            order
            for order in self.engine.list_orders()
            if order.variant is LampVariant.BASIC
            and order.shipping_information.get(DEMO_SOURCE_KEY) == DEMO_SOURCE_VALUE
            and order.status not in _TERMINAL_ORDER_STATUSES
        )

    def _ensure_materials(self, orders: tuple[ProductionOrder, ...]) -> None:
        inventory = self.engine.inventory
        assembly_bom = assembly_bom_name(LampVariant.BASIC)
        packaging_bom = packaging_bom_name(LampVariant.BASIC)
        if not inventory.get_bom_requirements(assembly_bom):
            inventory.set_bom_requirements(assembly_bom, _DEFAULT_ASSEMBLY_BOM)
        if not inventory.get_bom_requirements(packaging_bom):
            inventory.set_bom_requirements(packaging_bom, _DEFAULT_PACKAGING_BOM)

        assembly_orders = tuple(
            order
            for order in orders
            if order.status
            not in {
                ProductionOrderStatus.ASSEMBLY_IN_PROGRESS,
                ProductionOrderStatus.TESTING,
                ProductionOrderStatus.WAITING_FINAL_TEST,
                ProductionOrderStatus.WAITING_FINAL_REWORK,
                ProductionOrderStatus.TESTED_PASS,
                ProductionOrderStatus.WAITING_PACKAGING_MATERIAL,
            }
        )
        packaging_orders = tuple(
            order
            for order in orders
            if order.status not in _TERMINAL_ORDER_STATUSES
        )
        for bom_name, required_orders in (
            (assembly_bom, assembly_orders),
            (packaging_bom, packaging_orders),
        ):
            for material, per_lamp in inventory.get_bom_requirements(bom_name).items():
                required = per_lamp * len(required_orders)
                stock = inventory.get_material_stock(material)
                available = 0 if stock is None else stock.quantity
                if available < required:
                    inventory.receive_material(
                        material,
                        required - available,
                        unit="" if stock is None else stock.unit,
                        reason="Automatic Basic Lamp demonstration replenishment",
                    )

        if not self.engine.final_testing.get_criteria(LampVariant.BASIC):
            testing_station = self.engine.configuration.station(
                self.engine.configuration.testing_machine_id
            )
            if testing_station is None:
                raise ValueError("final testing station is not configured")
            self.engine.final_testing.configure_criteria(
                LampVariant.BASIC,
                {
                    operation.name: dict(_DEFAULT_TEST_CRITERIA)
                    for operation in testing_station.operations
                },
            )

    def _inspect_component(self, pending: PendingComponentInspection) -> None:
        history = self.engine.quality.inspection_history(pending.batch_id)
        machine = self.engine.configuration.station(pending.machine_id)
        if machine is None:
            raise ValueError(f"component station {pending.machine_id} is not configured")
        if self._component_decision is None:
            measurements, outcome, description, reason, repairable = (
                self._inspect_healthy_component(pending, machine.operations)
            )
        else:
            outcome, description, reason, repairable = self._component_decision(
                pending, len(history)
            )
            measurements = self._component_measurements(
                pending, machine.operations
            )
        self.engine.submit_component_inspection(
            pending.batch_id,
            outcome,
            defect_description=description,
            defect_reason=reason,
            repairable=repairable,
            decision_source="automatic_demo",
            decision_reason=(
                "Component route and configured operations completed; "
                f"simulated inspection outcome was {outcome.value}."
            ),
            simulated_measurements=measurements,
        )

    @staticmethod
    def _component_measurements(
        pending: PendingComponentInspection,
        operations: tuple[OperationConfiguration, ...],
    ) -> dict[str, object]:
        deviations = (-0.02, 0.0, 0.02)
        component_index = tuple(ComponentType).index(pending.component_type)
        measurements: dict[str, object] = {}
        for index, operation in enumerate(operations):
            target = float(operation.duration_seconds)
            measured = target + deviations[(component_index + index) % len(deviations)]
            tolerance = 0.1
            measurements[operation.name] = {
                "measured_cycle_seconds": measured,
                "target_cycle_seconds": target,
                "tolerance_seconds": tolerance,
                "unit": "seconds",
                "passed": abs(measured - target) <= tolerance,
            }
        measurements["total_cycle_seconds"] = pending.total_elapsed_seconds
        return measurements

    @classmethod
    def _inspect_healthy_component(
        cls,
        pending: PendingComponentInspection,
        operations: tuple[OperationConfiguration, ...],
    ) -> tuple[
        dict[str, object],
        InspectionOutcome,
        str,
        str,
        Optional[bool],
    ]:
        measurements = cls._component_measurements(pending, operations)
        operation_results = [
            result
            for name, result in measurements.items()
            if name != "total_cycle_seconds" and isinstance(result, Mapping)
        ]
        if all(bool(result["passed"]) for result in operation_results):
            return measurements, InspectionOutcome.PASS, "", "", None
        return (
            measurements,
            InspectionOutcome.REWORK_REQUIRED,
            "Simulated process cycle outside tolerance",
            "At least one operation measurement exceeded its configured tolerance.",
            True,
        )

    def _test_lamp(
        self, order_id: str, lamp_id: str, variant: LampVariant
    ) -> None:
        criteria = self.engine.final_testing.get_criteria(variant)
        if not criteria:
            raise ValueError(f"final test criteria are missing for {variant.value}")
        history = self.engine.final_testing.test_history(lamp_id)
        requested_outcome = (
            FinalTestOutcome.PASS
            if self._final_test_decision is None
            else self._final_test_decision(order_id, len(history))
        )
        if not isinstance(requested_outcome, FinalTestOutcome):
            raise ValueError("automatic final-test policy returned an invalid outcome")

        testing_station = self.engine.configuration.station(
            self.engine.configuration.testing_machine_id
        )
        if testing_station is None:
            raise ValueError("final testing station is not configured")
        operations = testing_station.operations
        evaluated: dict[str, tuple[object, bool]] = {}
        measurements: dict[str, object] = {}
        for operation in operations:
            operation_criteria = criteria[operation.name]
            measured_value, passed = self._evaluate_criteria(operation_criteria)
            values = {
                "simulated_value": measured_value,
                "criteria": dict(operation_criteria),
                "unit": operation_criteria.get("unit", "simulated"),
            }
            measurements[operation.name] = values
            evaluated[operation.name] = (values, passed)

        failed_operation = next(
            (operation.name for operation in operations if not evaluated[operation.name][1]),
            None,
        )
        if requested_outcome is not FinalTestOutcome.PASS:
            failed_operation = failed_operation or operations[0].name
        outcome = requested_outcome
        if outcome is FinalTestOutcome.PASS and failed_operation is not None:
            outcome = (
                FinalTestOutcome.REWORK_REQUIRED
                if len(history) < self.max_final_test_retries
                else FinalTestOutcome.SCRAP_REQUIRED
            )
        elif (
            outcome is FinalTestOutcome.REWORK_REQUIRED
            and len(history) >= self.max_final_test_retries
        ):
            outcome = FinalTestOutcome.SCRAP_REQUIRED

        results = {
            operation.name: OperationTestResult(
                evaluated[operation.name][0],
                evaluated[operation.name][1]
                and (
                    outcome is FinalTestOutcome.PASS
                    or operation.name != failed_operation
                ),
                ""
                if (
                    evaluated[operation.name][1]
                    and (
                        outcome is FinalTestOutcome.PASS
                        or operation.name != failed_operation
                    )
                )
                else "Simulated measurement failed configured criteria.",
            )
            for operation in operations
        }

        reason = (
            ""
            if outcome is FinalTestOutcome.PASS
            else (
                "Automatic simulated failure requiring repair."
                if outcome is FinalTestOutcome.REWORK_REQUIRED
                else "Automatic simulated failure requiring scrap."
            )
        )
        self.engine.submit_final_test_results(
            order_id,
            results,
            outcome,
            defect_reason=reason,
            decision_source="automatic_demo",
            decision_reason="Recorded simulated measurements against configured M06 criteria.",
            simulated_measurements=measurements,
        )

    @staticmethod
    def _evaluate_criteria(criteria: Mapping[str, object]) -> tuple[object, bool]:
        """Generate a deterministic measurement and evaluate supported criteria."""

        lower = next(
            (
                float(criteria[key])
                for key in ("minimum", "min", "lower_bound")
                if isinstance(criteria.get(key), (int, float))
                and not isinstance(criteria.get(key), bool)
            ),
            None,
        )
        upper = next(
            (
                float(criteria[key])
                for key in ("maximum", "max", "upper_bound")
                if isinstance(criteria.get(key), (int, float))
                and not isinstance(criteria.get(key), bool)
            ),
            None,
        )
        if lower is not None and upper is not None and lower > upper:
            raise ValueError("final-test criteria have an invalid numeric range")
        expected = criteria.get("expected", criteria.get("target"))
        allowed = criteria.get("allowed_values")
        if allowed is not None:
            if not isinstance(allowed, (list, tuple)) or not allowed:
                raise ValueError("allowed_values criteria must be a non-empty list")
            measured: object = allowed[0]
            passed = measured in allowed
            if isinstance(measured, (int, float)) and not isinstance(measured, bool):
                passed = passed and (lower is None or measured >= lower)
                passed = passed and (upper is None or measured <= upper)
        elif expected is not None:
            measured = expected
            passed = True
            if isinstance(expected, (int, float)) and not isinstance(expected, bool):
                passed = passed and (lower is None or expected >= lower)
                passed = passed and (upper is None or expected <= upper)
        elif lower is not None or upper is not None:
            low = lower if lower is not None else upper - 100
            high = upper if upper is not None else lower + 100
            measured = (low + high) / 2
            passed = (lower is None or measured >= lower) and (
                upper is None or measured <= upper
            )
        else:
            raise ValueError(
                "automatic demo requires numeric bounds, an expected value, "
                "or allowed_values for each final-test operation"
            )
        return measured, passed

    def _lamp_for_order(self, order_id: str) -> str:
        for machine in self.engine.configuration.stations:
            for job in self.engine.machine_jobs(machine.machine_id):
                if (
                    job.order_id == order_id
                    and job.kind is JobKind.ASSEMBLY
                    and job.subject_id is not None
                ):
                    return job.subject_id
        raise ValueError(f"demo order {order_id} has no assembled lamp")
