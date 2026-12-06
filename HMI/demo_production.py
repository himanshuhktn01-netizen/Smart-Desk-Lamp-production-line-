"""Automatic Basic Lamp demo orders coordinated through the production engine."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from lampline.core.engine import (
    EngineStatus,
    ProductionEngine,
    ProductionOrder,
    ProductionOrderStatus,
)
from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import assembly_bom_name
from lampline.production.final_testing import (
    FinalTestOutcome,
    OperationTestResult,
)
from lampline.production.packaging import packaging_bom_name
from lampline.production.quality import InspectionOutcome


DEMO_PROFILE = "basic-lamp-demo"
DEMO_TARGET_QUANTITY = 25
DEMO_ASSEMBLY_BOM = {"Assembly fastener": 1.0}
DEMO_PACKAGING_BOM = {"Carton": 1.0}


@dataclass(frozen=True)
class _DemoRun:
    run_id: str
    order_id: str
    target_quantity: int
    orders: tuple[ProductionOrder, ...]

    @property
    def unit_order_ids(self) -> tuple[str, ...]:
        return tuple(order.order_id for order in self.orders)


class BasicLampDemoProduction:
    """Generate, monitor, and complete demo demand using one ProductionEngine."""

    def __init__(self, engine: ProductionEngine) -> None:
        self.engine = engine

    def start(self) -> str:
        """Create a fresh run after completion or resume an unfinished run."""

        if self.engine.status is EngineStatus.RUNNING:
            run = self._latest_run()
            if run is None:
                raise RuntimeError(
                    "production is running without a demo order; stop it before starting a demo"
                )
            return run.run_id
        if self.engine.status is not EngineStatus.STOPPED:
            raise RuntimeError(
                f"cannot start a demo while production is {self.engine.status.value}"
            )
        if self.engine.interruptions(unresolved_only=True):
            raise RuntimeError(
                "interrupted production work requires explicit recovery before starting a demo"
            )

        latest = self._latest_run()
        create_new_run = latest is None or self._is_complete(latest)
        if create_new_run:
            run_id = str(uuid4())
            order_id = str(uuid4())
            existing_order_ids: tuple[str, ...] = ()
        else:
            run_id = latest.run_id
            order_id = latest.order_id
            existing_order_ids = latest.unit_order_ids

        self._ensure_demo_configuration()
        self._ensure_material_stock(run_id, existing_order_ids)
        if create_new_run:
            shipping_information = {
                "carrier": "Basic Lamp Demo",
                "demo_profile": DEMO_PROFILE,
                "demo_run_id": run_id,
                "demo_order_id": order_id,
                "demo_order_quantity": DEMO_TARGET_QUANTITY,
            }
            self.engine.request_production(
                LampVariant.BASIC,
                DEMO_TARGET_QUANTITY,
                shipping_information=shipping_information,
            )
        self.engine.start()
        return run_id

    def tick(self) -> None:
        """Submit explicit demo QC/test results and stop after verified completion."""

        if self.engine.status is not EngineStatus.RUNNING:
            return
        run = self._latest_run()
        if run is None:
            return
        self._ensure_material_stock(run.run_id, run.unit_order_ids)
        order_ids = set(run.unit_order_ids)

        for inspection in self.engine.pending_component_inspections():
            if inspection.order_id in order_ids:
                self.engine.submit_component_inspection(
                    inspection.batch_id, InspectionOutcome.PASS
                )

        station = self.engine.configuration.station(
            self.engine.configuration.testing_machine_id
        )
        if station is None:
            raise RuntimeError("configured final-testing machine is unavailable")
        passing_results = {
            operation.name: OperationTestResult(
                measured_values={
                    "demo_profile": "Basic Lamp",
                    "operation": operation.name,
                },
                passed=True,
            )
            for operation in station.operations
        }
        for pending in self.engine.pending_final_tests():
            if pending.order_id in order_ids:
                if pending.variant is not LampVariant.BASIC:
                    raise RuntimeError("Basic Lamp demo contains a non-Basic lamp")
                self.engine.submit_final_test_results(
                    pending.order_id,
                    passing_results,
                    FinalTestOutcome.PASS,
                )

        if self._is_complete(run):
            self.engine.stop()

    def snapshot(self) -> dict[str, object]:
        """Return the latest demo run's identity, target, output, and state."""

        run = self._latest_run()
        if run is None:
            state = (
                "READY"
                if self.engine.status is EngineStatus.STOPPED
                else self._engine_state()
            )
            return {
                "run_id": None,
                "order_id": None,
                "target_quantity": DEMO_TARGET_QUANTITY,
                "packaged_quantity": 0,
                "production_state": state,
            }

        packaged_quantity = len(self._packaged_lamps(run))
        complete = (
            packaged_quantity == run.target_quantity and self._is_complete(run)
        )
        return {
            "run_id": run.run_id,
            "order_id": run.order_id,
            "target_quantity": run.target_quantity,
            "packaged_quantity": packaged_quantity,
            "production_state": (
                "COMPLETED" if complete else self._engine_state()
            ),
        }

    def _engine_state(self) -> str:
        return {
            EngineStatus.RUNNING: "RUNNING",
            EngineStatus.STOPPING: "STOPPING",
            EngineStatus.HELD: "PAUSED",
            EngineStatus.STOPPED: "STOPPED",
        }[self.engine.status]

    def _latest_run(self) -> _DemoRun | None:
        runs: dict[str, list[ProductionOrder]] = {}
        metadata: dict[str, tuple[str, int]] = {}
        for order in self.engine.list_orders():
            shipping = order.shipping_information
            if shipping.get("demo_profile") != DEMO_PROFILE:
                continue
            run_id = shipping.get("demo_run_id")
            order_id = shipping.get("demo_order_id")
            quantity = shipping.get("demo_order_quantity")
            if (
                not isinstance(run_id, str)
                or not run_id
                or not isinstance(order_id, str)
                or not order_id
                or isinstance(quantity, bool)
                or not isinstance(quantity, int)
                or quantity != DEMO_TARGET_QUANTITY
                or order.variant is not LampVariant.BASIC
            ):
                raise RuntimeError("persisted Basic Lamp demo metadata is invalid")
            existing = metadata.get(run_id)
            if existing is not None and existing != (order_id, quantity):
                raise RuntimeError("persisted Basic Lamp demo metadata conflicts")
            metadata[run_id] = (order_id, quantity)
            runs.setdefault(run_id, []).append(order)

        if not runs:
            return None
        latest_run_id = max(
            runs,
            key=lambda run_id: max(
                order.requested_at for order in runs[run_id]
            ),
        )
        orders = tuple(runs[latest_run_id])
        order_id, quantity = metadata[latest_run_id]
        if len(orders) != quantity:
            raise RuntimeError(
                f"demo order {order_id} has {len(orders)} of {quantity} unit orders"
            )
        return _DemoRun(latest_run_id, order_id, quantity, orders)

    def _ensure_demo_configuration(self) -> None:
        inventory = self.engine.inventory
        for bom_name, requirements in (
            (assembly_bom_name(LampVariant.BASIC), DEMO_ASSEMBLY_BOM),
            (packaging_bom_name(LampVariant.BASIC), DEMO_PACKAGING_BOM),
        ):
            if not inventory.get_bom_requirements(bom_name):
                inventory.set_bom_requirements(bom_name, requirements)

        station = self.engine.configuration.station(
            self.engine.configuration.testing_machine_id
        )
        if station is None:
            raise RuntimeError("configured final-testing machine is unavailable")
        operation_names = {operation.name for operation in station.operations}
        criteria = self.engine.final_testing.get_criteria(LampVariant.BASIC)
        if not criteria:
            self.engine.final_testing.configure_criteria(
                LampVariant.BASIC,
                {
                    operation.name: {
                        "demo_profile": "Basic Lamp",
                        "operation": operation.name,
                    }
                    for operation in station.operations
                },
            )
        elif set(criteria) != operation_names:
            raise RuntimeError(
                "Basic Lamp final-test criteria do not match configured M06 operations"
            )

    def _ensure_material_stock(
        self, run_id: str, order_ids: tuple[str, ...]
    ) -> None:
        consumed = self._run_material_consumption(order_ids)
        targets: dict[str, float] = {}
        for operation, bom_name in (
            ("assembly", assembly_bom_name(LampVariant.BASIC)),
            ("packaging", packaging_bom_name(LampVariant.BASIC)),
        ):
            for material, per_lamp in self.engine.inventory.get_bom_requirements(
                bom_name
            ).items():
                remaining = max(
                    0.0,
                    DEMO_TARGET_QUANTITY * per_lamp
                    - consumed.get((operation, material), 0.0),
                )
                targets[material] = targets.get(material, 0.0) + remaining

        for material_name, target in targets.items():
            stock = self.engine.inventory.get_material_stock(material_name)
            current = 0.0 if stock is None else stock.quantity
            shortage = target - current
            if shortage > 1e-12:
                self.engine.inventory.receive_material(
                    material_name,
                    shortage,
                    unit="piece" if stock is None or not stock.unit else stock.unit,
                    reason=f"Automatic Basic Lamp demo replenishment for run {run_id}",
                )

    def _run_material_consumption(
        self, order_ids: tuple[str, ...]
    ) -> dict[tuple[str, str], float]:
        if not order_ids:
            return {}
        placeholders = ",".join("?" for _ in order_ids)
        queries = {
            "assembly": f"""
                SELECT usage.material_name, SUM(usage.quantity) AS quantity
                FROM assembly_material_usage AS usage
                JOIN assembly_records AS assembly
                    ON assembly.assembly_id = usage.assembly_id
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = assembly.lamp_id
                    AND job.job_type = 'ASSEMBLY'
                WHERE job.order_id IN ({placeholders})
                GROUP BY usage.material_name
            """,
            "packaging": f"""
                SELECT usage.material_name, SUM(usage.quantity) AS quantity
                FROM packaging_material_usage AS usage
                JOIN packaging_records AS package
                    ON package.package_id = usage.package_id
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = package.lamp_id
                    AND job.job_type = 'PACKAGING'
                WHERE job.order_id IN ({placeholders})
                GROUP BY usage.material_name
            """,
        }
        consumed: dict[tuple[str, str], float] = {}
        with self.engine.database.read_connection() as connection:
            for operation, query in queries.items():
                for row in connection.execute(query, order_ids).fetchall():
                    consumed[(operation, row["material_name"])] = float(
                        row["quantity"]
                    )
        return consumed

    def _is_complete(self, run: _DemoRun) -> bool:
        if any(order.status is not ProductionOrderStatus.PACKAGED for order in run.orders):
            return False
        order_ids = run.unit_order_ids
        placeholders = ",".join("?" for _ in order_ids)
        expected_jobs = {
            ("COMPONENT", component.value): run.target_quantity
            for component in ComponentType
        }
        expected_jobs.update(
            {
                ("ASSEMBLY", None): run.target_quantity,
                ("FINAL_TEST", None): run.target_quantity,
                ("PACKAGING", None): run.target_quantity,
            }
        )
        with self.engine.database.read_connection() as connection:
            job_rows = connection.execute(
                f"""
                SELECT job_type, component_type, COUNT(*) AS job_count,
                    COUNT(DISTINCT subject_id) AS subject_count,
                    SUM(CASE WHEN status != 'COMPLETED' THEN 1 ELSE 0 END)
                        AS unfinished_count
                FROM machine_runtime_jobs
                WHERE order_id IN ({placeholders})
                GROUP BY job_type, component_type
                """,
                order_ids,
            ).fetchall()
            actual_jobs = {
                (row["job_type"], row["component_type"]): row
                for row in job_rows
            }
            if set(actual_jobs) != set(expected_jobs):
                return False
            if any(
                actual_jobs[key]["job_count"] != count
                or actual_jobs[key]["subject_count"] != count
                or actual_jobs[key]["unfinished_count"] != 0
                for key, count in expected_jobs.items()
            ):
                return False

            approved_components = {
                row["component_type"]: int(row["batch_count"])
                for row in connection.execute(
                    f"""
                    SELECT job.component_type,
                        COUNT(DISTINCT job.subject_id) AS batch_count
                    FROM machine_runtime_jobs AS job
                    JOIN component_batches AS batch
                        ON batch.batch_id = job.subject_id
                        AND batch.component_type = job.component_type
                        AND batch.status = 'APPROVED'
                    JOIN component_bin_items AS bin_item
                        ON bin_item.batch_id = job.subject_id
                        AND bin_item.component_type = job.component_type
                    JOIN component_quality_inspections AS inspection
                        ON inspection.component_batch_id = job.subject_id
                        AND inspection.result = 'PASS'
                    WHERE job.order_id IN ({placeholders})
                        AND job.job_type = 'COMPONENT'
                        AND job.status = 'COMPLETED'
                    GROUP BY job.component_type
                    """,
                    order_ids,
                ).fetchall()
            }
            if approved_components != {
                component.value: run.target_quantity for component in ComponentType
            }:
                return False

            assembly_lamps = {
                row["subject_id"]
                for row in connection.execute(
                    f"""
                    SELECT DISTINCT job.subject_id
                    FROM machine_runtime_jobs AS job
                    JOIN assembly_records AS assembly
                        ON assembly.lamp_id = job.subject_id
                    WHERE job.order_id IN ({placeholders})
                        AND job.job_type = 'ASSEMBLY'
                        AND job.status = 'COMPLETED'
                    """,
                    order_ids,
                ).fetchall()
            }
            passing_test_lamps = {
                row["subject_id"]
                for row in connection.execute(
                    f"""
                    SELECT DISTINCT job.subject_id
                    FROM machine_runtime_jobs AS job
                    JOIN final_test_records AS test
                        ON test.lamp_id = job.subject_id
                        AND test.outcome = 'PASS'
                    WHERE job.order_id IN ({placeholders})
                        AND job.job_type = 'FINAL_TEST'
                        AND job.status = 'COMPLETED'
                    """,
                    order_ids,
                ).fetchall()
            }
            packaged_lamps = {
                row["subject_id"]
                for row in connection.execute(
                    f"""
                    SELECT DISTINCT job.subject_id
                    FROM machine_runtime_jobs AS job
                    JOIN packaging_records AS package
                        ON package.lamp_id = job.subject_id
                    WHERE job.order_id IN ({placeholders})
                        AND job.job_type = 'PACKAGING'
                        AND job.status = 'COMPLETED'
                    """,
                    order_ids,
                ).fetchall()
            }
            genealogy_rows = connection.execute(
                f"""
                SELECT assembly.lamp_id,
                    COUNT(DISTINCT genealogy.component_type) AS component_count,
                    COUNT(DISTINCT CASE
                        WHEN batch.status = 'APPROVED'
                            AND bin_item.batch_id IS NOT NULL
                            AND inspection.result = 'PASS'
                        THEN genealogy.component_type
                    END) AS approved_count
                FROM assembly_records AS assembly
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = assembly.lamp_id
                    AND job.job_type = 'ASSEMBLY'
                    AND job.status = 'COMPLETED'
                LEFT JOIN assembly_component_genealogy AS genealogy
                    ON genealogy.assembly_id = assembly.assembly_id
                LEFT JOIN component_batches AS batch
                    ON batch.batch_id = genealogy.component_batch_id
                    AND batch.component_type = genealogy.component_type
                LEFT JOIN component_bin_items AS bin_item
                    ON bin_item.batch_id = genealogy.component_batch_id
                    AND bin_item.component_type = genealogy.component_type
                LEFT JOIN component_quality_inspections AS inspection
                    ON inspection.component_batch_id = genealogy.component_batch_id
                WHERE job.order_id IN ({placeholders})
                GROUP BY assembly.lamp_id
                """,
                order_ids,
            ).fetchall()
            complete_genealogy = {
                row["lamp_id"]
                for row in genealogy_rows
                if row["component_count"] == len(ComponentType)
                and row["approved_count"] == len(ComponentType)
            }

        return (
            len(packaged_lamps) == run.target_quantity
            and assembly_lamps == passing_test_lamps
            and passing_test_lamps == packaged_lamps
            and complete_genealogy == packaged_lamps
        )

    def _packaged_lamps(self, run: _DemoRun) -> set[str]:
        order_ids = run.unit_order_ids
        if not order_ids:
            return set()
        placeholders = ",".join("?" for _ in order_ids)
        with self.engine.database.read_connection() as connection:
            return {
                row["lamp_id"]
                for row in connection.execute(
                    f"""
                    SELECT DISTINCT package.lamp_id
                    FROM packaging_records AS package
                    JOIN machine_runtime_jobs AS job
                        ON job.subject_id = package.lamp_id
                        AND job.job_type = 'PACKAGING'
                    WHERE job.order_id IN ({placeholders})
                    """,
                    order_ids,
                ).fetchall()
            }
