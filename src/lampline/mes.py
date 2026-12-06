"""MES coordination for customer orders, work orders, and the production queue."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Mapping, Optional
from uuid import uuid4

from lampline.core.engine import EngineStatus
from lampline.core.engine_ipc import (
    EngineUnavailableError,
    ProductionEngineInterface,
)
from lampline.core.models import LampVariant
from lampline.production.assembly import assembly_bom_name
from lampline.production.inventory import (
    BOMNotConfiguredError,
    InsufficientMaterialError,
)
from lampline.production.packaging import packaging_bom_name
from lampline.storage.database import Database
from lampline.work_orders import (
    ProductionTrackingService,
    WorkOrder,
    WorkOrderManager,
    WorkOrderStatus,
)


class CustomerOrderStatus(str, Enum):
    DRAFT = "Draft"
    CONFIRMED = "Confirmed"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"


class CustomerPriority(str, Enum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    URGENT = "URGENT"


class QueueStatus(str, Enum):
    QUEUED = "Queued"
    IN_PROGRESS = "In Progress"
    ON_HOLD = "On Hold"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"


@dataclass(frozen=True)
class ProductVariantSpecification:
    variant: LampVariant
    features: tuple[str, ...]


PRODUCT_VARIANTS: Mapping[LampVariant, ProductVariantSpecification] = {
    LampVariant.BASIC: ProductVariantSpecification(
        LampVariant.BASIC,
        (
            "Manual ON/OFF switch",
            "Manual brightness control",
            "Fixed colour temperature",
            "USB-C power input",
        ),
    ),
    LampVariant.SMART: ProductVariantSpecification(
        LampVariant.SMART,
        (
            "Touch ON/OFF",
            "Adjustable brightness",
            "Adjustable colour temperature",
            "USB-C power input",
        ),
    ),
    LampVariant.PREMIUM: ProductVariantSpecification(
        LampVariant.PREMIUM,
        (
            "Touch ON/OFF",
            "Backup manual ON/OFF switch",
            "Adjustable brightness",
            "Adjustable colour temperature",
            "Automatic brightness using ambient light sensor",
            "USB-C charging",
            "Internal rechargeable lithium-ion battery",
            "Battery management and charging circuit",
            "Portable operation",
        ),
    ),
}


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    contact_information: Mapping[str, object]
    created_at: datetime


@dataclass(frozen=True)
class CustomerOrderLine:
    line_number: int
    variant: LampVariant
    ordered_quantity: int


@dataclass(frozen=True)
class CustomerOrder:
    customer_order_id: str
    customer_id: str
    created_at: datetime
    requested_delivery_at: datetime
    priority: CustomerPriority
    status: CustomerOrderStatus
    completion_at: Optional[datetime]
    is_sample: bool
    notes: str
    lines: tuple[CustomerOrderLine, ...]


@dataclass(frozen=True)
class QueueEntry:
    work_order_id: str
    queue_position: int
    planned_start_at: Optional[datetime]
    delivery_at: datetime
    priority: CustomerPriority
    status: QueueStatus


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _append_customer_order_history(
    connection,
    customer_order_id: str,
    from_status: str,
    to_status: str,
    changed_at: datetime,
    details: Mapping[str, object],
) -> None:
    connection.execute(
        """
        INSERT INTO mes_customer_order_status_history
            (history_id, customer_order_id, from_status, to_status,
             changed_at, details_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            str(uuid4()),
            customer_order_id,
            from_status,
            to_status,
            changed_at.isoformat(),
            json.dumps(details, separators=(",", ":"), allow_nan=False),
        ),
    )


class MESService:
    """Coordinate MES records and schedule work through ProductionEngine."""

    def __init__(
        self,
        database: Database,
        engine: ProductionEngineInterface,
        *,
        clock=lambda: datetime.now(timezone.utc),
        reports_directory: str | Path = Path("reports"),
    ) -> None:
        if engine.database is not database:
            raise ValueError("MES and production engine must use the same database")
        self.database = database
        self.engine = engine
        self._clock = clock
        self.work_orders = WorkOrderManager(database, clock=clock)
        self.work_orders.recover_engine_order_links()
        self.tracking = ProductionTrackingService(database, engine, clock=clock)
        from lampline.mes_workflow import NextOrderConfirmationService
        from lampline.reporting import MESReportingService

        self.reporting = MESReportingService(
            database, output_directory=reports_directory, clock=clock
        )
        self.next_order_workflow = NextOrderConfirmationService(
            self, self.reporting, clock=clock
        )

    @staticmethod
    def variant_specification(
        variant: LampVariant | str,
    ) -> ProductVariantSpecification:
        try:
            lamp_variant = (
                variant if isinstance(variant, LampVariant) else LampVariant(variant)
            )
        except ValueError as error:
            raise ValueError(f"unknown lamp variant: {variant}") from error
        return PRODUCT_VARIANTS[lamp_variant]

    def manufacturing_material_requirements(
        self, variant: LampVariant | str
    ) -> Mapping[str, Mapping[str, float]]:
        """Return the configured assembly and packaging BOMs for one variant."""
        specification = self.variant_specification(variant)
        assembly_bom = assembly_bom_name(specification.variant)
        packaging_bom = packaging_bom_name(specification.variant)
        assembly_requirements = self.engine.inventory.get_bom_requirements(assembly_bom)
        packaging_requirements = self.engine.inventory.get_bom_requirements(packaging_bom)
        if not assembly_requirements or not packaging_requirements:
            missing = [
                bom_name
                for bom_name, requirements in (
                    (assembly_bom, assembly_requirements),
                    (packaging_bom, packaging_requirements),
                )
                if not requirements
            ]
            raise BOMNotConfiguredError(
                f"product configuration is missing material BOM(s): {', '.join(missing)}"
            )
        return {
            assembly_bom: assembly_requirements,
            packaging_bom: packaging_requirements,
        }

    def _validate_manufacturing_configuration(
        self, variant: LampVariant, quantity: int
    ) -> None:
        configuration = self.engine.configuration
        required_components = dict(configuration.required_components)
        if set(route.component for route in configuration.component_routes) != set(
            required_components
        ):
            raise ValueError("product variant is incompatible with configured component routes")
        if any(
            count != 1
            for count in required_components.values()
        ):
            raise ValueError("product variant has incompatible required component quantities")

        for bom_name, requirements in self.manufacturing_material_requirements(
            variant
        ).items():
            for material_name, quantity_per_lamp in requirements.items():
                stock = self.engine.inventory.get_material_stock(material_name)
                required = quantity_per_lamp * quantity
                if stock is None or stock.quantity < required:
                    raise InsufficientMaterialError(
                        f"insufficient stock of {material_name} for BOM {bom_name}"
                    )

    def create_customer(
        self,
        name: str,
        contact_information: Mapping[str, object],
        *,
        customer_id: Optional[str] = None,
        created_at: Optional[datetime] = None,
    ) -> Customer:
        if not name.strip():
            raise ValueError("customer name is required")
        if not isinstance(contact_information, Mapping) or not contact_information:
            raise ValueError("customer contact information is required")
        timestamp = _aware(created_at or self._clock(), "creation date")
        try:
            contact_json = json.dumps(dict(contact_information), allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("customer contact information must be JSON serializable") from error
        identifier = customer_id or str(uuid4())
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO mes_customers
                    (customer_id, name, contact_information, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (identifier, name.strip(), contact_json, timestamp.isoformat()),
            )
        return self.get_customer(identifier)

    def get_customer(self, customer_id: str) -> Customer:
        import json

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM mes_customers WHERE customer_id = ?",
                (customer_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown customer")
        return Customer(
            customer_id=row["customer_id"],
            name=row["name"],
            contact_information=json.loads(row["contact_information"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )

    def create_customer_order(
        self,
        customer_id: str,
        requested_delivery_at: datetime,
        lines: list[Mapping[str, object]],
        *,
        priority: CustomerPriority | str = CustomerPriority.NORMAL,
        is_sample: bool = False,
        notes: str = "",
        customer_order_id: Optional[str] = None,
        created_at: Optional[datetime] = None,
        demo_run_id: Optional[str] = None,
        replacement_order_number: Optional[int] = None,
    ) -> CustomerOrder:
        delivery = _aware(requested_delivery_at, "requested delivery date")
        created = _aware(created_at or self._clock(), "order creation date")
        if delivery < created:
            raise ValueError("requested delivery date cannot precede creation date")
        if not isinstance(lines, list) or not lines:
            raise ValueError("customer order requires at least one order line")
        try:
            priority_value = (
                priority
                if isinstance(priority, CustomerPriority)
                else CustomerPriority(priority.upper())
            )
        except ValueError as error:
            raise ValueError(f"unknown customer priority: {priority}") from error
        if not isinstance(is_sample, bool):
            raise ValueError("is_sample must be boolean")
        if demo_run_id is not None and not is_sample:
            raise ValueError("only a demo order can belong to a demo production run")
        if replacement_order_number is not None and demo_run_id is None:
            raise ValueError("a replacement order must belong to a demo production run")

        normalized: list[tuple[int, LampVariant, int]] = []
        seen: set[LampVariant] = set()
        for line_number, line in enumerate(lines, start=1):
            if not isinstance(line, Mapping):
                raise ValueError("order lines must be mappings")
            try:
                variant_value = line["variant"]
                quantity = line["quantity"]
            except KeyError as error:
                raise ValueError("order lines require variant and quantity") from error
            try:
                variant = (
                    variant_value
                    if isinstance(variant_value, LampVariant)
                    else LampVariant(str(variant_value))
                )
            except ValueError as error:
                raise ValueError(f"unknown lamp variant: {variant_value}") from error
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
                raise ValueError("ordered quantity must be a positive integer")
            if variant in seen:
                raise ValueError("one variant may appear once per customer order")
            seen.add(variant)
            normalized.append((line_number, variant, quantity))

        identifier = customer_order_id or str(uuid4())
        with self.database.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM mes_customers WHERE customer_id = ?",
                (customer_id,),
            ).fetchone() is None:
                raise ValueError("unknown customer")
            demo_order_number: Optional[int] = None
            if demo_run_id is not None:
                run = connection.execute(
                    """
                    SELECT profile, status, generated_order_count
                    FROM demo_production_runs WHERE run_id = ?
                    """,
                    (demo_run_id,),
                ).fetchone()
                if run is None or run["status"] != "ACTIVE":
                    raise ValueError("demo production run is not active")
                if run["profile"] == "BASIC_ONLY" and any(
                    variant is not LampVariant.BASIC for _, variant, _ in normalized
                ):
                    raise ValueError(
                        "Basic-only demo runs can contain only Basic Lamp orders"
                    )
                quantity_total = sum(quantity for _, _, quantity in normalized)
                if replacement_order_number is not None:
                    if (
                        isinstance(replacement_order_number, bool)
                        or not isinstance(replacement_order_number, int)
                        or not 1 <= replacement_order_number <= 10
                    ):
                        raise ValueError(
                            "replacement order number must be between 1 and 10"
                        )
                    if not 1 <= quantity_total <= 3:
                        raise ValueError(
                            "replacement demo orders must contain one to three lamps"
                        )
                    occupied_slot = connection.execute(
                        """
                        SELECT 1 FROM mes_customer_orders
                        WHERE demo_run_id = ? AND demo_order_number = ?
                        """,
                        (demo_run_id, replacement_order_number),
                    ).fetchone()
                    if occupied_slot is not None:
                        raise ValueError(
                            "replacement demo order slot is already assigned"
                        )
                    demo_order_number = replacement_order_number
                else:
                    if quantity_total not in (2, 3):
                        raise ValueError(
                            "automatic demo run orders must contain two or three lamps"
                        )
                    if run["generated_order_count"] >= 10:
                        raise ValueError("demo production run has reached its 10-order limit")
                    demo_order_number = int(run["generated_order_count"]) + 1
            connection.execute(
                """
                INSERT INTO mes_customer_orders
                    (customer_order_id, customer_id, created_at,
                     requested_delivery_at, priority, status, is_sample, notes,
                     demo_run_id, demo_order_number)
                VALUES (?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?)
                """,
                (
                    identifier,
                    customer_id,
                    created.isoformat(),
                    delivery.isoformat(),
                    priority_value.value,
                    int(is_sample),
                    notes.strip(),
                    demo_run_id,
                    demo_order_number,
                ),
            )
            connection.executemany(
                """
                INSERT INTO mes_customer_order_lines
                    (customer_order_id, line_number, variant, ordered_quantity)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (identifier, line_number, variant.value, quantity)
                    for line_number, variant, quantity in normalized
                ],
            )
            _append_customer_order_history(
                connection,
                identifier,
                "",
                "DRAFT",
                created,
                {"source": "customer_order_created"},
            )
            if demo_run_id is not None and demo_order_number is not None:
                if replacement_order_number is None:
                    connection.execute(
                        """
                        UPDATE demo_production_runs
                        SET generated_order_count = ?, updated_at = ?
                        WHERE run_id = ? AND status = 'ACTIVE'
                        """,
                        (demo_order_number, created.isoformat(), demo_run_id),
                    )
                event_type = (
                    "mes.demo_replacement_order_created"
                    if replacement_order_number is not None
                    else (
                        "mes.demo_order_created"
                        if demo_order_number == 1
                        else "mes.next_demo_order_created"
                    )
                )
                connection.execute(
                    """
                    INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        str(uuid4()),
                        created.isoformat(),
                        event_type,
                        json.dumps(
                            {
                                "customer_order_id": identifier,
                                "run_id": demo_run_id,
                                "run_order_number": demo_order_number,
                                "generated_order_count": int(
                                    run["generated_order_count"]
                                    if replacement_order_number is not None
                                    else demo_order_number
                                ),
                                "order_limit": 10,
                                "lamp_quantity": sum(
                                    quantity for _, _, quantity in normalized
                                ),
                                "variants": [variant.value for _, variant, _ in normalized],
                            },
                            separators=(",", ":"),
                            allow_nan=False,
                        ),
                    ),
                )
                if (
                    replacement_order_number is None
                    and demo_order_number == 10
                ):
                    connection.execute(
                        """
                        INSERT INTO factory_events
                            (event_id, timestamp, event_type, details_json)
                        VALUES (?, ?, 'mes.demo_run_limit_reached', ?)
                        """,
                        (
                            str(uuid4()),
                            created.isoformat(),
                            json.dumps(
                                {
                                    "run_id": demo_run_id,
                                    "generated_order_count": 10,
                                    "order_limit": 10,
                                },
                                separators=(",", ":"),
                            ),
                        ),
                    )
        return self.get_customer_order(identifier)

    def edit_customer_order(
        self,
        customer_order_id: str,
        *,
        requested_delivery_at: Optional[datetime] = None,
        lines: Optional[list[Mapping[str, object]]] = None,
        notes: Optional[str] = None,
        priority: Optional[CustomerPriority | str] = None,
    ) -> CustomerOrder:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT status FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown customer order")
        if row["status"] != "DRAFT":
            raise ValueError("only draft customer orders can be edited")

        delivery = (
            _aware(requested_delivery_at, "requested delivery date")
            if requested_delivery_at is not None
            else None
        )
        priority_value = None
        if priority is not None:
            try:
                priority_value = (
                    priority
                    if isinstance(priority, CustomerPriority)
                    else CustomerPriority(str(priority).upper())
                )
            except ValueError as error:
                raise ValueError(f"unknown customer priority: {priority}") from error

        normalized = None
        if lines is not None:
            if not lines:
                raise ValueError("customer order requires at least one order line")
            normalized = []
            seen: set[LampVariant] = set()
            for line_number, line in enumerate(lines, start=1):
                if not isinstance(line, Mapping) or "variant" not in line or "quantity" not in line:
                    raise ValueError("order lines require variant and quantity")
                try:
                    variant_value = line["variant"]
                    variant = (
                        variant_value
                        if isinstance(variant_value, LampVariant)
                        else LampVariant(str(variant_value))
                    )
                except ValueError as error:
                    raise ValueError(f"unknown lamp variant: {line['variant']}") from error
                quantity = line["quantity"]
                if (
                    isinstance(quantity, bool)
                    or not isinstance(quantity, int)
                    or quantity <= 0
                ):
                    raise ValueError("ordered quantity must be a positive integer")
                if variant in seen:
                    raise ValueError("one variant may appear once per customer order")
                seen.add(variant)
                normalized.append((line_number, variant, quantity))

        with self.database.transaction() as connection:
            if delivery is not None:
                connection.execute(
                    "UPDATE mes_customer_orders SET requested_delivery_at = ? WHERE customer_order_id = ?",
                    (delivery.isoformat(), customer_order_id),
                )
            if priority_value is not None:
                connection.execute(
                    "UPDATE mes_customer_orders SET priority = ? WHERE customer_order_id = ?",
                    (priority_value.value, customer_order_id),
                )
            if notes is not None:
                connection.execute(
                    "UPDATE mes_customer_orders SET notes = ? WHERE customer_order_id = ?",
                    (notes.strip(), customer_order_id),
                )
            if normalized is not None:
                connection.execute(
                    "DELETE FROM mes_customer_order_lines WHERE customer_order_id = ?",
                    (customer_order_id,),
                )
                connection.executemany(
                    """
                    INSERT INTO mes_customer_order_lines
                        (customer_order_id, line_number, variant, ordered_quantity)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (customer_order_id, line_number, variant.value, quantity)
                        for line_number, variant, quantity in normalized
                    ],
                )
            changes = {}
            if delivery is not None:
                changes["requested_delivery_at"] = delivery.isoformat()
            if priority_value is not None:
                changes["priority"] = priority_value.value
            if notes is not None:
                changes["notes"] = notes.strip()
            if normalized is not None:
                changes["lines"] = [
                    {"variant": variant.value, "quantity": quantity}
                    for _, variant, quantity in normalized
                ]
            if changes:
                _append_customer_order_history(
                    connection,
                    customer_order_id,
                    "DRAFT",
                    "DRAFT",
                    _aware(self._clock(), "edit date"),
                    {"source": "customer_order_edited", "changes": changes},
                )
        return self.get_customer_order(customer_order_id)

    def confirm_customer_order(self, customer_order_id: str) -> CustomerOrder:
        changed_at = _aware(self._clock(), "confirmation date")
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown customer order")
            if row["status"] != "DRAFT":
                raise ValueError("only draft customer orders can be confirmed")
            line_count = connection.execute(
                "SELECT COUNT(*) FROM mes_customer_order_lines WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()[0]
            if line_count == 0:
                raise ValueError("customer order has no order lines")
            connection.execute(
                "UPDATE mes_customer_orders SET status = 'CONFIRMED' WHERE customer_order_id = ?",
                (customer_order_id,),
            )
            _append_customer_order_history(
                connection,
                customer_order_id,
                "DRAFT",
                "CONFIRMED",
                changed_at,
                {"source": "customer_order_confirmed"},
            )
        return self.get_customer_order(customer_order_id)

    def cancel_customer_order(self, customer_order_id: str) -> CustomerOrder:
        timestamp = _aware(self._clock(), "cancellation date")
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown customer order")
            if row["status"] in ("COMPLETED", "CANCELLED"):
                raise ValueError("customer order is already terminal")
            releasing = connection.execute(
                """
                SELECT 1 FROM mes_work_orders AS work
                JOIN mes_work_order_tracking AS tracking
                    ON tracking.work_order_id = work.work_order_id
                WHERE work.customer_order_id = ?
                    AND tracking.current_stage = 'Release pending'
                LIMIT 1
                """,
                (customer_order_id,),
            ).fetchone()
            if releasing is not None:
                raise ValueError("customer order cannot be cancelled during production release")
            connection.execute(
                "UPDATE mes_customer_orders SET status = 'CANCELLED' WHERE customer_order_id = ?",
                (customer_order_id,),
            )
            _append_customer_order_history(
                connection,
                customer_order_id,
                row["status"],
                "CANCELLED",
                timestamp,
                {"source": "customer_order_cancelled"},
            )
            work_orders = connection.execute(
                "SELECT work_order_id, status FROM mes_work_orders "
                "WHERE customer_order_id = ? AND status NOT IN ('COMPLETED', 'CANCELLED')",
                (customer_order_id,),
            ).fetchall()
            for work_order in work_orders:
                connection.execute(
                    "UPDATE mes_work_orders SET status = 'CANCELLED' "
                    "WHERE work_order_id = ?",
                    (work_order["work_order_id"],),
                )
                connection.execute(
                    """
                    UPDATE mes_work_order_tracking
                    SET current_stage = 'Cancelled', last_update_at = ?
                    WHERE work_order_id = ?
                    """,
                    (timestamp.isoformat(), work_order["work_order_id"]),
                )
                connection.execute(
                    """
                    INSERT INTO mes_work_order_status_history
                        (history_id, work_order_id, from_status, to_status, stage,
                         changed_at, details_json)
                    VALUES (?, ?, ?, 'CANCELLED', 'Cancelled', ?, '{}')
                    """,
                    (
                        str(uuid4()),
                        work_order["work_order_id"],
                        work_order["status"],
                        timestamp.isoformat(),
                    ),
                )
            connection.execute(
                "UPDATE mes_production_queue SET status = 'CANCELLED' "
                "WHERE work_order_id IN ("
                "SELECT work_order_id FROM mes_work_orders WHERE customer_order_id = ?)",
                (customer_order_id,),
            )
        return self.get_customer_order(customer_order_id)

    def customer_order_history(
        self, customer_order_id: str
    ) -> tuple[dict[str, object], ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT from_status, to_status, changed_at, details_json
                FROM mes_customer_order_status_history
                WHERE customer_order_id = ? ORDER BY changed_at, rowid
                """,
                (customer_order_id,),
            ).fetchall()
            exists = connection.execute(
                "SELECT 1 FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
        if exists is None:
            raise ValueError("unknown customer order")
        return tuple(
            {
                "from_status": row["from_status"],
                "to_status": row["to_status"],
                "changed_at": datetime.fromisoformat(row["changed_at"]),
                "details": json.loads(row["details_json"]),
            }
            for row in rows
        )

    def generate_sample_orders(self, count: int = 3) -> tuple[CustomerOrder, ...]:
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError("sample order count must be a positive integer")
        now = _aware(self._clock(), "sample creation date")
        generated: list[CustomerOrder] = []
        for index in range(count):
            customer_id = f"demo-customer-{index + 1}"
            with self.database.read_connection() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM mes_customers WHERE customer_id = ?",
                    (customer_id,),
                ).fetchone()
            if exists is None:
                self.create_customer(
                    f"Demo Customer {index + 1}",
                    {"email": f"demo{index + 1}@example.invalid"},
                    customer_id=customer_id,
                    created_at=now,
                )
            variants = (LampVariant.BASIC, LampVariant.SMART, LampVariant.PREMIUM)
            variant = variants[index % len(variants)]
            order_id = f"demo-order-{index + 1}"
            with self.database.read_connection() as connection:
                existing_order = connection.execute(
                    "SELECT 1 FROM mes_customer_orders WHERE customer_order_id = ?",
                    (order_id,),
                ).fetchone()
            if existing_order is not None:
                generated.append(self.get_customer_order(order_id))
                continue
            order = self.create_customer_order(
                customer_id,
                now.replace(day=min(now.day + 7, 28)),
                [{"variant": variant, "quantity": index + 1}],
                priority=CustomerPriority.NORMAL,
                is_sample=True,
                notes="Built-in demonstration order",
                customer_order_id=order_id,
                created_at=now,
            )
            generated.append(order)
        return tuple(generated)

    def get_customer_order(self, customer_order_id: str) -> CustomerOrder:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown customer order")
            lines = connection.execute(
                """
                SELECT line_number, variant, ordered_quantity
                FROM mes_customer_order_lines
                WHERE customer_order_id = ? ORDER BY line_number
                """,
                (customer_order_id,),
            ).fetchall()
        return CustomerOrder(
            customer_order_id=row["customer_order_id"],
            customer_id=row["customer_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            requested_delivery_at=datetime.fromisoformat(row["requested_delivery_at"]),
            priority=CustomerPriority(row["priority"]),
            status=CustomerOrderStatus({
                "DRAFT": "Draft",
                "CONFIRMED": "Confirmed",
                "COMPLETED": "Completed",
                "CANCELLED": "Cancelled",
            }[row["status"]]),
            completion_at=(
                None
                if row["completion_at"] is None
                else datetime.fromisoformat(row["completion_at"])
            ),
            is_sample=bool(row["is_sample"]),
            notes=row["notes"],
            lines=tuple(
                CustomerOrderLine(
                    line_number=line["line_number"],
                    variant=LampVariant(line["variant"]),
                    ordered_quantity=line["ordered_quantity"],
                )
                for line in lines
            ),
        )

    def list_customer_orders(self, *, include_samples: bool = True) -> tuple[CustomerOrder, ...]:
        with self.database.read_connection() as connection:
            if include_samples:
                rows = connection.execute(
                    "SELECT customer_order_id FROM mes_customer_orders "
                    "ORDER BY created_at, customer_order_id"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT customer_order_id FROM mes_customer_orders "
                    "WHERE is_sample = 0 ORDER BY created_at, customer_order_id"
                ).fetchall()
        return tuple(self.get_customer_order(row["customer_order_id"]) for row in rows)

    def delete_demo_order(self, customer_order_id: str) -> str:
        """Delete an unlinked draft or cancelled sample order, never production data."""

        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT is_sample, status, demo_run_id FROM mes_customer_orders
                WHERE customer_order_id = ?
                """,
                (customer_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown customer order")
            if not row["is_sample"]:
                raise PermissionError("genuine customer orders cannot be deleted")
            if row["status"] not in ("DRAFT", "CANCELLED"):
                raise ValueError("only draft or cancelled demo orders can be deleted")
            if row["demo_run_id"] is not None:
                raise ValueError("demo orders recorded in a production run cannot be deleted")
            if self._demo_order_has_production_history(connection, customer_order_id):
                raise ValueError(
                    "demo order has linked work or production history and cannot be deleted"
                )
            deleted = connection.execute(
                "DELETE FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            )
            if deleted.rowcount != 1:
                raise RuntimeError("demo order was not deleted")
        return customer_order_id

    def clear_cancelled_demo_orders(self) -> tuple[str, ...]:
        """Delete only cancelled demo orders with no work or production records."""

        with self.database.transaction() as connection:
            candidates = connection.execute(
                """
                SELECT customer_order_id FROM mes_customer_orders
                WHERE is_sample = 1 AND status = 'CANCELLED'
                ORDER BY created_at, customer_order_id
                """
            ).fetchall()
            deleted: list[str] = []
            for candidate in candidates:
                customer_order_id = candidate["customer_order_id"]
                if self._demo_order_has_production_history(
                    connection, customer_order_id
                ):
                    continue
                connection.execute(
                    "DELETE FROM mes_customer_orders WHERE customer_order_id = ?",
                    (customer_order_id,),
                )
                deleted.append(customer_order_id)
        return tuple(deleted)

    @staticmethod
    def _demo_order_has_production_history(connection, customer_order_id: str) -> bool:
        linked_records = (
            (
                "SELECT 1 FROM mes_customer_orders "
                "WHERE customer_order_id = ? AND demo_run_id IS NOT NULL LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM mes_work_orders WHERE customer_order_id = ? LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM mes_production_queue AS queue "
                "JOIN mes_work_orders AS work USING (work_order_id) "
                "WHERE work.customer_order_id = ? LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM mes_engine_order_links "
                "WHERE customer_order_id = ? LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM production_orders "
                "WHERE json_extract(shipping_information_json, '$.customer_order_id') = ? "
                "LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM engine_release_requests "
                "WHERE json_extract(payload_json, '$.shipping_information.customer_order_id') = ? "
                "LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM packaging_records "
                "WHERE json_extract(shipping_information_json, '$.customer_order_id') = ? "
                "LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM mes_product_genealogy "
                "WHERE customer_order_id = ? LIMIT 1",
                (customer_order_id,),
            ),
            (
                "SELECT 1 FROM mes_next_order_workflows "
                "WHERE completed_customer_order_id = ? "
                   "OR next_customer_order_id = ? LIMIT 1",
                (customer_order_id, customer_order_id),
            ),
        )
        return any(
            connection.execute(query, parameters).fetchone() is not None
            for query, parameters in linked_records
        )

    def generate_work_orders(
        self, customer_order_id: str
    ) -> tuple[WorkOrder, ...]:
        return self.work_orders.generate_from_customer_order(customer_order_id)

    def add_confirmed_work_order_to_queue(
        self,
        work_order_id: str,
        *,
        planned_start_at: Optional[datetime] = None,
        authorized: bool = False,
    ) -> QueueEntry:
        if not authorized:
            raise PermissionError("authorized scheduling access is required")
        work_order = self.work_orders.get_work_order(work_order_id)
        if work_order.status is WorkOrderStatus.CANCELLED:
            raise ValueError("cancelled work orders cannot be queued")
        with self.database.read_connection() as connection:
            order = connection.execute(
                "SELECT requested_delivery_at, priority, status "
                "FROM mes_customer_orders WHERE customer_order_id = ?",
                (work_order.customer_order_id,),
            ).fetchone()
        if order is None or order["status"] != "CONFIRMED":
            raise ValueError("work order's customer order must be confirmed")
        planned_start = (
            _aware(planned_start_at, "planned start date")
            if planned_start_at is not None
            else None
        )
        delivery = datetime.fromisoformat(order["requested_delivery_at"])
        priority = CustomerPriority(order["priority"])

        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT 1 FROM mes_production_queue WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if existing is not None:
                raise ValueError("work order is already in the production queue")
            position = connection.execute(
                "SELECT COALESCE(MAX(queue_position), 0) + 1 FROM mes_production_queue"
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO mes_production_queue
                    (work_order_id, queue_position, planned_start_at, delivery_at,
                     priority, status)
                VALUES (?, ?, ?, ?, ?, 'QUEUED')
                """,
                (
                    work_order_id,
                    position,
                    None if planned_start is None else planned_start.isoformat(),
                    delivery.isoformat(),
                    priority.value,
                ),
            )
        self.work_orders.transition(work_order_id, WorkOrderStatus.QUEUED)
        return self.get_queue_entry(work_order_id)

    def get_queue_entry(self, work_order_id: str) -> QueueEntry:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM mes_production_queue WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
        if row is None:
            raise ValueError("work order is not in the production queue")
        return QueueEntry(
            work_order_id=row["work_order_id"],
            queue_position=row["queue_position"],
            planned_start_at=(
                None
                if row["planned_start_at"] is None
                else datetime.fromisoformat(row["planned_start_at"])
            ),
            delivery_at=datetime.fromisoformat(row["delivery_at"]),
            priority=CustomerPriority(row["priority"]),
            status=QueueStatus({
                "QUEUED": "Queued",
                "IN_PROGRESS": "In Progress",
                "ON_HOLD": "On Hold",
                "COMPLETED": "Completed",
                "CANCELLED": "Cancelled",
            }[row["status"]]),
        )

    def list_queue(self) -> tuple[QueueEntry, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT work_order_id FROM mes_production_queue "
                "ORDER BY queue_position"
            ).fetchall()
        return tuple(self.get_queue_entry(row["work_order_id"]) for row in rows)

    def hold_queue_entry(
        self, work_order_id: str, *, authorized: bool = False
    ) -> QueueEntry:
        if not authorized:
            raise PermissionError("authorized scheduling access is required")
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM mes_production_queue WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("work order is not in the production queue")
            if row["status"] != "QUEUED":
                raise ValueError("only unreleased queued work can be held")
            if connection.execute(
                "SELECT 1 FROM mes_engine_order_links WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone() is not None:
                raise ValueError("released work cannot be held by the MES")
            tracking = connection.execute(
                "SELECT current_stage FROM mes_work_order_tracking "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if tracking["current_stage"] == "Release pending":
                raise ValueError("work order cannot be held during production release")
            connection.execute(
                "UPDATE mes_production_queue SET status = 'ON_HOLD' WHERE work_order_id = ?",
                (work_order_id,),
            )
        self.work_orders.transition(work_order_id, WorkOrderStatus.ON_HOLD)
        return self.get_queue_entry(work_order_id)

    def release_queue_entry(
        self, work_order_id: str, *, authorized: bool = False
    ) -> QueueEntry:
        if not authorized:
            raise PermissionError("authorized scheduling access is required")
        entry = self.get_queue_entry(work_order_id)
        if entry.status is not QueueStatus.ON_HOLD:
            raise ValueError("only held queue entries can be released")
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE mes_production_queue SET status = 'QUEUED' WHERE work_order_id = ?",
                (work_order_id,),
            )
        self.work_orders.transition(work_order_id, WorkOrderStatus.QUEUED)
        return self.get_queue_entry(work_order_id)

    def release_work_order(
        self, work_order_id: str, *, authorized: bool = False
    ) -> tuple[str, ...]:
        """Explicitly create engine orders without starting or controlling the line."""
        if not authorized:
            raise PermissionError("authorized production release is required")
        try:
            engine_status = self.engine.status
        except EngineUnavailableError:
            engine_status = None
        if engine_status in (EngineStatus.HELD, EngineStatus.STOPPING):
            raise RuntimeError("production cannot be released while the engine is held or stopping")
        entry = self.get_queue_entry(work_order_id)
        work_order = self.work_orders.get_work_order(work_order_id)
        if entry.status not in (QueueStatus.QUEUED, QueueStatus.IN_PROGRESS):
            raise ValueError("work order is not eligible for production release")
        if work_order.status not in (
            WorkOrderStatus.QUEUED,
            WorkOrderStatus.IN_PROGRESS,
        ):
            raise ValueError("work order must be queued or in progress before release")
        if work_order.planned_quantity <= 0:
            raise ValueError("planned quantity must be positive before production release")
        released_quantity = len(work_order.engine_order_ids)
        release_quantity = work_order.planned_quantity - released_quantity
        if release_quantity <= 0:
            raise ValueError("the current planned quantity has already been released")
        with self.database.read_connection() as connection:
            tracking_row = connection.execute(
                "SELECT current_stage FROM mes_work_order_tracking "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
        previous_stage = tracking_row["current_stage"]

        self._validate_manufacturing_configuration(
            work_order.variant, release_quantity
        )
        with self.database.transaction() as connection:
            claimed = connection.execute(
                """
                UPDATE mes_work_order_tracking
                SET current_stage = 'Release pending', last_update_at = ?
                WHERE work_order_id = ?
                    AND current_stage != 'Completed'
                    AND EXISTS (
                        SELECT 1 FROM mes_work_orders AS work
                        JOIN mes_production_queue AS queue
                            ON queue.work_order_id = work.work_order_id
                        WHERE work.work_order_id = ?
                            AND work.status IN ('QUEUED', 'IN_PROGRESS')
                            AND work.planned_quantity = ?
                            AND work.engine_order_ids_json = ?
                            AND queue.status IN ('QUEUED', 'IN_PROGRESS')
                    )
                """,
                (
                    _aware(self._clock(), "release time").isoformat(),
                    work_order_id,
                    work_order_id,
                    work_order.planned_quantity,
                    json.dumps(list(work_order.engine_order_ids)),
                ),
            )
            if claimed.rowcount != 1:
                raise ValueError("work order is no longer eligible for production release")
        try:
            engine_order_ids = self.engine.request_production(
                work_order.variant,
                release_quantity,
                shipping_information={
                    "customer_order_id": work_order.customer_order_id,
                    "work_order_id": work_order.work_order_id,
                },
                request_key=f"{work_order.work_order_id}:plan:{work_order.planned_quantity}",
            )
            self.work_orders.record_engine_orders(work_order_id, engine_order_ids)
        except Exception:
            self.work_orders.recover_engine_order_links()
            with self.database.transaction() as connection:
                connection.execute(
                    """
                    UPDATE mes_work_order_tracking
                    SET current_stage = ?, last_update_at = ?
                    WHERE work_order_id = ?
                        AND current_stage = 'Release pending'
                    """,
                    (
                        previous_stage,
                        _aware(self._clock(), "release time").isoformat(),
                        work_order_id,
                    ),
                )
            raise
        self.tracking.process_factory_events()
        return engine_order_ids

    def change_schedule(
        self,
        work_order_id: str,
        planned_start_at: datetime,
        *,
        authorized: bool = False,
    ) -> QueueEntry:
        """Authorised scheduling change; customer priority and delivery stay unchanged."""
        if not authorized:
            raise PermissionError("authorized scheduling access is required")
        planned_start = _aware(planned_start_at, "planned start date")
        entry = self.get_queue_entry(work_order_id)
        if entry.status is QueueStatus.IN_PROGRESS:
            raise ValueError("an in-progress queue entry cannot be rescheduled")
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE mes_production_queue SET planned_start_at = ? "
                "WHERE work_order_id = ?",
                (planned_start.isoformat(), work_order_id),
            )
        return self.get_queue_entry(work_order_id)

    def schedule_due_queue(
        self, *, now: Optional[datetime] = None, authorized: bool = False
    ) -> tuple[str, ...]:
        """Request due work through the existing engine; never start or control it."""
        if not authorized:
            raise PermissionError("authorized scheduling access is required")
        if self.engine.status not in (EngineStatus.RUNNING, EngineStatus.STOPPED):
            return ()
        if self.engine.status is not EngineStatus.RUNNING:
            return ()

        timestamp = _aware(now or self._clock(), "schedule time")
        scheduled: list[str] = []
        for entry in self.list_queue():
            if entry.status is not QueueStatus.QUEUED:
                continue
            if entry.planned_start_at is not None and entry.planned_start_at > timestamp:
                continue
            work_order = self.work_orders.get_work_order(entry.work_order_id)
            if work_order.status is not WorkOrderStatus.QUEUED:
                continue
            self.release_work_order(entry.work_order_id, authorized=True)
            scheduled.append(entry.work_order_id)
        return tuple(scheduled)

    def sync_completed_work_orders(self) -> tuple[WorkOrder, ...]:
        self.tracking.process_factory_events()
        completed: list[WorkOrder] = []
        for work_order in self.work_orders.list_work_orders():
            synced = self.work_orders.sync_actual_completed(
                self.engine, work_order.work_order_id
            )
            if synced.status is WorkOrderStatus.COMPLETED:
                completed.append(synced)
        return tuple(completed)

    # Short coordination aliases for operators and external MES callers.
    create_order = create_customer_order
    confirm_order = confirm_customer_order
    cancel_order = cancel_customer_order
