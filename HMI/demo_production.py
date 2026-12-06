"""Basic Lamp demo-run orchestration over the authoritative production engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4

from lampline.core.engine import EngineStatus, ProductionEngine, ProductionOrder
from lampline.core.models import ComponentType, LampVariant
from lampline.production.assembly import assembly_bom_name
from lampline.production.final_testing import (
    FinalTestOutcome,
    OperationTestResult,
)
from lampline.production.packaging import packaging_bom_name
from lampline.production.quality import InspectionOutcome


DEMO_PROFILE = "e10-basic-lamp-demo"
DEMO_ORDER_COUNT = 10
DEMO_ASSEMBLY_BOM = {"Assembly fastener": 1.0}
DEMO_PACKAGING_BOM = {"Carton": 1.0}


@dataclass
class _DemoOrderGroup:
    order_id: str
    order_number: int
    quantity: int
    engine_orders: list[ProductionOrder] = field(default_factory=list)


class BasicLampDemoProduction:
    """Create, resume, and automatically quality-check Basic Lamp demo runs."""

    def __init__(self, engine: ProductionEngine) -> None:
        self.engine = engine

    def start(self) -> str | None:
        """Create/resume a persisted demo run, then start the same engine."""

        if self.engine.status is EngineStatus.RUNNING:
            run = self._latest_run()
            return None if run is None else run[0]
        if self.engine.status is EngineStatus.RECOVERY_REQUIRED:
            raise RuntimeError(
                "recovery required: inspect and resolve interrupted work before starting the demo"
            )
        if self.engine.status is not EngineStatus.STOPPED:
            self.engine.start(
                completed_order_ids=self._completed_demo_order_ids()
            )

        latest = self._latest_run()
        if latest is None or self._is_complete(latest):
            run_id = str(uuid4())
            groups: dict[int, _DemoOrderGroup] = {}
        else:
            run_id, groups = latest

        self._ensure_demo_configuration()
        self._ensure_material_stock(run_id, groups)
        self._create_missing_orders(run_id, groups)
        self.engine.start(
            completed_order_ids=self._completed_demo_order_ids()
        )
        return run_id

    def tick(self) -> None:
        """Run explicit demo QC/test decisions and stop only after all packages."""

        if self.engine.status is not EngineStatus.RUNNING:
            return
        run = self._latest_run()
        if run is None:
            return
        run_id, groups = run
        self._ensure_material_stock(run_id, groups)
        demo_order_ids = {
            order.order_id
            for group in groups.values()
            for order in group.engine_orders
        }

        for inspection in self.engine.pending_component_inspections():
            if inspection.order_id in demo_order_ids:
                self.engine.submit_component_inspection(
                    inspection.batch_id, InspectionOutcome.PASS
                )

        operations = self.engine.configuration.station(
            self.engine.configuration.testing_machine_id
        )
        if operations is None:
            raise RuntimeError("configured final-testing machine is unavailable")
        passing_results = {
            operation.name: OperationTestResult(
                measured_values={
                    "demo_profile": "Basic Lamp",
                    "operation": operation.name,
                },
                passed=True,
            )
            for operation in operations.operations
        }
        for pending in self.engine.pending_final_tests():
            if pending.order_id in demo_order_ids:
                if pending.variant is not LampVariant.BASIC:
                    raise RuntimeError("E10 demo run contains a non-Basic lamp")
                self.engine.submit_final_test_results(
                    pending.order_id,
                    passing_results,
                    FinalTestOutcome.PASS,
                )

        latest = self._latest_run()
        if latest is not None and latest[0] == run_id and self._is_complete(latest):
            self.engine.stop()

    def snapshot(self) -> dict[str, object]:
        """Return persisted logical demo-order progress for HMI snapshots."""

        run = self._latest_run()
        if run is None:
            return {
                "run_id": None,
                "status": "NOT_STARTED",
                "order_count": 0,
                "completed_order_count": 0,
                "lamp_quantity": 0,
                "completed_lamp_count": 0,
                "orders": [],
            }

        run_id, groups = run
        orders: list[dict[str, object]] = []
        completed_orders = 0
        total_quantity = 0
        completed_lamps = 0
        packaged_counts = self._packaged_counts(groups)
        for order_number in sorted(groups):
            group = groups[order_number]
            packaged_count = packaged_counts[order_number]
            total_quantity += group.quantity
            completed_lamps += packaged_count
            is_complete = (
                len(group.engine_orders) == group.quantity
                and packaged_count == group.quantity
            )
            completed_orders += int(is_complete)
            stages = {order.status.value for order in group.engine_orders}
            status = (
                "Completed"
                if is_complete
                else (next(iter(stages)) if len(stages) == 1 else "Mixed stages")
            )
            orders.append(
                {
                    "order_id": group.order_id,
                    "order_number": order_number,
                    "variant": LampVariant.BASIC.value,
                    "quantity": group.quantity,
                    "completed_quantity": packaged_count,
                    "status": status,
                }
            )

        complete = self._is_complete(run)
        run_status = (
            "COMPLETED"
            if complete
            else self.engine.status.value
        )
        return {
            "run_id": run_id,
            "status": run_status,
            "order_count": len(groups),
            "completed_order_count": completed_orders,
            "lamp_quantity": total_quantity,
            "completed_lamp_count": completed_lamps,
            "orders": orders,
        }

    def _ensure_demo_configuration(self) -> None:
        inventory = self.engine.inventory
        for bom_name, requirements in (
            (assembly_bom_name(LampVariant.BASIC), DEMO_ASSEMBLY_BOM),
            (packaging_bom_name(LampVariant.BASIC), DEMO_PACKAGING_BOM),
        ):
            if not inventory.get_bom_requirements(bom_name):
                inventory.set_bom_requirements(bom_name, requirements)

        test_station = self.engine.configuration.station(
            self.engine.configuration.testing_machine_id
        )
        if test_station is None:
            raise RuntimeError("configured final-testing machine is unavailable")
        criteria = self.engine.final_testing.get_criteria(LampVariant.BASIC)
        operation_names = {operation.name for operation in test_station.operations}
        if not criteria:
            self.engine.final_testing.configure_criteria(
                LampVariant.BASIC,
                {
                    operation.name: {
                        "demo_profile": "Basic Lamp",
                        "operation": operation.name,
                    }
                    for operation in test_station.operations
                },
            )
        elif set(criteria) != operation_names:
            raise RuntimeError(
                "Basic Lamp final-test criteria do not match configured M06 operations"
            )

    def _ensure_material_stock(
        self, run_id: str, groups: dict[int, _DemoOrderGroup]
    ) -> None:
        order_ids = [
            order.order_id
            for group in groups.values()
            for order in group.engine_orders
        ]
        consumed = self._run_material_consumption(order_ids)
        planned_lamps = sum(
            groups[number].quantity
            if number in groups
            else self._quantity_for_order(number)
            for number in range(1, DEMO_ORDER_COUNT + 1)
        )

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
                    planned_lamps * per_lamp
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
        self, order_ids: list[str]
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
                    consumed[(operation, row["material_name"])] = float(row["quantity"])
        return consumed

    def _create_missing_orders(
        self, run_id: str, groups: dict[int, _DemoOrderGroup]
    ) -> None:
        for order_number in range(1, DEMO_ORDER_COUNT + 1):
            existing = groups.get(order_number)
            quantity = (
                self._quantity_for_order(order_number)
                if existing is None
                else existing.quantity
            )
            if existing is not None:
                if len(existing.engine_orders) != quantity:
                    raise RuntimeError(
                        f"demo order {existing.order_id} has an incomplete persisted unit set"
                    )
                continue

            order_id = f"{run_id}-order-{order_number:02d}"
            shipping_information = {
                "carrier": "E10 Basic Lamp Demo",
                "demo_profile": DEMO_PROFILE,
                "demo_run_id": run_id,
                "demo_order_id": order_id,
                "demo_order_number": order_number,
                "demo_order_quantity": quantity,
            }
            self.engine.request_production(
                LampVariant.BASIC,
                quantity,
                shipping_information=shipping_information,
            )

    def _latest_run(
        self,
    ) -> tuple[str, dict[int, _DemoOrderGroup]] | None:
        runs, run_timestamps = self._load_demo_runs()
        if not runs:
            return None
        latest_run_id = max(runs, key=lambda run_id: run_timestamps[run_id])
        return latest_run_id, runs[latest_run_id]

    def _completed_demo_order_ids(self) -> set[str]:
        runs, _ = self._load_demo_runs()
        return {
            order.order_id
            for run_id, groups in runs.items()
            if self._is_complete((run_id, groups))
            for group in groups.values()
            for order in group.engine_orders
        }

    def _load_demo_runs(
        self,
    ) -> tuple[dict[str, dict[int, _DemoOrderGroup]], dict[str, datetime]]:
        runs: dict[str, dict[int, _DemoOrderGroup]] = {}
        run_timestamps: dict[str, datetime] = {}
        for order in self.engine.list_orders():
            shipping = order.shipping_information
            if shipping.get("demo_profile") != DEMO_PROFILE:
                continue
            run_id = shipping.get("demo_run_id")
            order_id = shipping.get("demo_order_id")
            order_number = shipping.get("demo_order_number")
            quantity = shipping.get("demo_order_quantity")
            if (
                not isinstance(run_id, str)
                or not run_id
                or not isinstance(order_id, str)
                or not order_id
                or isinstance(order_number, bool)
                or not isinstance(order_number, int)
                or not 1 <= order_number <= DEMO_ORDER_COUNT
                or isinstance(quantity, bool)
                or not isinstance(quantity, int)
                or quantity not in (2, 3)
                or order.variant is not LampVariant.BASIC
            ):
                raise RuntimeError("persisted Basic Lamp demo order metadata is invalid")
            groups = runs.setdefault(run_id, {})
            group = groups.get(order_number)
            if group is None:
                group = _DemoOrderGroup(order_id, order_number, quantity)
                groups[order_number] = group
            elif group.order_id != order_id or group.quantity != quantity:
                raise RuntimeError("persisted demo order group metadata conflicts")
            group.engine_orders.append(order)
            run_timestamps[run_id] = order.requested_at

        return runs, run_timestamps

    def _is_complete(self, run: tuple[str, dict[int, _DemoOrderGroup]]) -> bool:
        _, groups = run
        if set(groups) != set(range(1, DEMO_ORDER_COUNT + 1)):
            return False
        if any(
            len(group.engine_orders) != group.quantity
            or group.quantity != self._quantity_for_order(order_number)
            for order_number, group in groups.items()
        ):
            return False

        order_ids = [
            order.order_id
            for group in groups.values()
            for order in group.engine_orders
        ]
        placeholders = ",".join("?" for _ in order_ids)
        expected_lamps = sum(group.quantity for group in groups.values())
        expected_component_types = {component.value for component in ComponentType}
        expected_jobs = {
            ("COMPONENT", component_type): expected_lamps
            for component_type in expected_component_types
        }
        expected_jobs.update(
            {
                ("ASSEMBLY", None): expected_lamps,
                ("FINAL_TEST", None): expected_lamps,
                ("PACKAGING", None): expected_lamps,
            }
        )

        with self.engine.database.read_connection() as connection:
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
            if len(packaged_lamps) != expected_lamps:
                return False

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
            for key, expected_count in expected_jobs.items():
                row = actual_jobs[key]
                if (
                    row["job_count"] != expected_count
                    or row["subject_count"] != expected_count
                    or row["unfinished_count"] != 0
                ):
                    return False

            approved_components = {
                row["component_type"]: int(row["batch_count"])
                for row in connection.execute(
                    f"""
                    SELECT job.component_type,
                        COUNT(DISTINCT job.subject_id) AS batch_count
                    FROM machine_runtime_jobs AS job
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
                component_type: expected_lamps
                for component_type in expected_component_types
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
            genealogy_rows = connection.execute(
                f"""
                SELECT assembly.lamp_id,
                    COUNT(DISTINCT genealogy.component_type) AS component_count,
                    COUNT(DISTINCT CASE WHEN inspection.result = 'PASS'
                        THEN genealogy.component_type END) AS approved_count
                FROM assembly_records AS assembly
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = assembly.lamp_id
                    AND job.job_type = 'ASSEMBLY'
                    AND job.status = 'COMPLETED'
                LEFT JOIN assembly_component_genealogy AS genealogy
                    ON genealogy.assembly_id = assembly.assembly_id
                LEFT JOIN component_quality_inspections AS inspection
                    ON inspection.component_batch_id = genealogy.component_batch_id
                WHERE job.order_id IN ({placeholders})
                GROUP BY assembly.lamp_id
                """,
                order_ids,
            ).fetchall()
            has_complete_genealogy = {
                row["lamp_id"]
                for row in genealogy_rows
                if row["component_count"] == len(ComponentType)
                and row["approved_count"] == len(ComponentType)
            }

        return (
            assembly_lamps == passing_test_lamps
            and passing_test_lamps == packaged_lamps
            and has_complete_genealogy == packaged_lamps
        )

    def _packaged_counts(
        self, groups: dict[int, _DemoOrderGroup]
    ) -> dict[int, int]:
        order_to_group = {
            order.order_id: number
            for number, group in groups.items()
            for order in group.engine_orders
        }
        order_ids = list(order_to_group)
        if not order_ids:
            return {number: 0 for number in groups}
        placeholders = ",".join("?" for _ in order_ids)
        with self.engine.database.read_connection() as connection:
            rows = connection.execute(
                f"""
                SELECT job.order_id, COUNT(DISTINCT package.lamp_id) AS count
                FROM packaging_records AS package
                JOIN machine_runtime_jobs AS job
                    ON job.subject_id = package.lamp_id
                    AND job.job_type = 'PACKAGING'
                WHERE job.order_id IN ({placeholders})
                GROUP BY job.order_id
                """,
                order_ids,
            ).fetchall()
        packaged_by_group = {number: 0 for number in groups}
        for row in rows:
            packaged_by_group[order_to_group[row["order_id"]]] += int(row["count"])
        return packaged_by_group

    @staticmethod
    def _quantity_for_order(order_number: int) -> int:
        return 2 if order_number % 2 else 3
