"""Approved-component BINs and raw/purchased material inventory."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from numbers import Real
from typing import Mapping, Optional
from uuid import uuid4

from lampline.core.models import ComponentType
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


DEFAULT_BIN_CAPACITY = 10
STANDARD_MATERIALS = (
    "Aluminium 6061",
    "Plastic raw material",
    "PCBs",
    "LEDs",
)


class InventoryError(Exception):
    """Base error for inventory operations."""


class BinFullError(InventoryError):
    """Raised when an approved-component BIN has no available capacity."""


class ComponentNotApprovedError(InventoryError):
    """Raised when a component has not passed quality control."""


class DuplicateComponentError(InventoryError):
    """Raised when the same component batch is deposited more than once."""


class InsufficientComponentsError(InventoryError):
    """Raised when a requested component set is not available in full."""


class InsufficientMaterialError(InventoryError):
    """Raised when a material operation would make stock negative."""


class BOMNotConfiguredError(InventoryError):
    """Raised when no caller-supplied BOM exists for an operation."""


@dataclass(frozen=True)
class ComponentBin:
    """Current contents and capacity of one component's independent BIN."""

    component_type: ComponentType
    machine_id: str
    capacity: int
    batch_ids: tuple[str, ...]

    @property
    def quantity(self) -> int:
        """Return the number of unconsumed batches in the BIN."""

        return len(self.batch_ids)

    @property
    def available_capacity(self) -> int:
        """Return the number of additional batches the BIN can accept."""

        return self.capacity - self.quantity

    @property
    def is_full(self) -> bool:
        """Whether the BIN has reached its configured capacity."""

        return self.available_capacity == 0


@dataclass(frozen=True)
class MaterialStock:
    """Current stock and unit for one raw or purchased material."""

    material_name: str
    quantity: float
    unit: str


@dataclass(frozen=True)
class MaterialConsumption:
    """Material quantity and ledger record created by one atomic operation."""

    material_name: str
    quantity: float
    balance_after: float
    unit: str
    transaction_id: str


def _utc_iso(value: Optional[datetime] = None) -> str:
    """Return a timezone-aware timestamp normalized to UTC ISO 8601."""

    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def _positive_quantity(value: Real, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError("quantity must be a finite number")
    quantity = float(value)
    if not math.isfinite(quantity) or quantity < 0 or (quantity == 0 and not allow_zero):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"quantity must be a finite {qualifier} number")
    return quantity


class InventoryManager:
    """Manage approved-component BINs and material stock using SQLite."""

    def __init__(
        self,
        database: Database,
        *,
        bin_capacity: int = DEFAULT_BIN_CAPACITY,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
    ) -> None:
        if isinstance(bin_capacity, bool) or not isinstance(bin_capacity, int):
            raise ValueError("bin_capacity must be a positive integer")
        if bin_capacity <= 0:
            raise ValueError("bin_capacity must be a positive integer")
        self.database = database
        self.configuration = configuration
        self._initialize_inventory(bin_capacity)

    def _initialize_inventory(self, bin_capacity: int) -> None:
        with self.database.transaction() as connection:
            for route in self.configuration.component_routes:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO component_bins
                        (component_type, machine_id, capacity)
                    VALUES (?, ?, ?)
                    """,
                    (route.component.value, route.machine_id, bin_capacity),
                )
                row = connection.execute(
                    "SELECT machine_id FROM component_bins WHERE component_type = ?",
                    (route.component.value,),
                ).fetchone()
                if row["machine_id"] != route.machine_id:
                    raise ValueError("stored component BIN route conflicts with configuration")

            for material_name in STANDARD_MATERIALS:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO raw_material_inventory
                        (material_name, quantity, unit)
                    VALUES (?, 0, '')
                    """,
                    (material_name,),
                )

    @staticmethod
    def _component(value: ComponentType | str) -> ComponentType:
        try:
            if isinstance(value, ComponentType):
                return value
            if isinstance(value, str) and value in ComponentType.__members__:
                return ComponentType.__members__[value]
            return ComponentType(value)
        except ValueError as error:
            raise ValueError(f"unknown component type: {value}") from error

    def get_bin(self, component: ComponentType | str) -> ComponentBin:
        """Return current contents and capacity for one approved BIN."""

        component_type = self._component(component)
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT machine_id, capacity FROM component_bins WHERE component_type = ?",
                (component_type.value,),
            ).fetchone()
            if row is None:
                raise ValueError(f"no BIN configured for {component_type.value}")
            items = connection.execute(
                """
                SELECT batch_id FROM component_bin_items
                WHERE component_type = ? AND consumed_at IS NULL
                ORDER BY sequence
                """,
                (component_type.value,),
            ).fetchall()
        return ComponentBin(
            component_type=component_type,
            machine_id=row["machine_id"],
            capacity=row["capacity"],
            batch_ids=tuple(item["batch_id"] for item in items),
        )

    def list_bins(self) -> tuple[ComponentBin, ...]:
        """Return all four independent component BINs."""

        return tuple(self.get_bin(component) for component in ComponentType)

    def set_bin_capacity(self, component: ComponentType | str, capacity: int) -> None:
        """Set a BIN's capacity without reducing it below current contents."""

        component_type = self._component(component)
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
            raise ValueError("capacity must be a positive integer")
        with self.database.transaction() as connection:
            row = connection.execute(
                """
                SELECT capacity,
                    (SELECT COUNT(*) FROM component_bin_items
                     WHERE component_type = ? AND consumed_at IS NULL) AS quantity
                FROM component_bins WHERE component_type = ?
                """,
                (component_type.value, component_type.value),
            ).fetchone()
            if row is None:
                raise ValueError(f"no BIN configured for {component_type.value}")
            if capacity < row["quantity"]:
                raise ValueError("capacity cannot be less than current BIN quantity")
            connection.execute(
                "UPDATE component_bins SET capacity = ? WHERE component_type = ?",
                (capacity, component_type.value),
            )

    def deposit(self, batch_id: str, component: ComponentType | str) -> ComponentBin:
        """Deposit an approved batch and return the updated matching BIN."""

        component_type = self._component(component)
        timestamp = _utc_iso()
        with self.database.transaction() as connection:
            batch = connection.execute(
                """
                SELECT component_type, status FROM component_batches
                WHERE batch_id = ?
                """,
                (batch_id,),
            ).fetchone()
            if batch is None or batch["status"] != "APPROVED":
                raise ComponentNotApprovedError(
                    f"component batch {batch_id} has not passed quality control"
                )
            if batch["component_type"] != component_type.value:
                raise ValueError("component batch does not match the selected BIN")

            existing = connection.execute(
                "SELECT 1 FROM component_bin_items WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if existing is not None:
                raise DuplicateComponentError(f"component batch {batch_id} was already deposited")

            bin_row = connection.execute(
                "SELECT capacity FROM component_bins WHERE component_type = ?",
                (component_type.value,),
            ).fetchone()
            quantity = connection.execute(
                """
                SELECT COUNT(*) FROM component_bin_items
                WHERE component_type = ? AND consumed_at IS NULL
                """,
                (component_type.value,),
            ).fetchone()[0]
            if quantity >= bin_row["capacity"]:
                raise BinFullError(f"approved BIN for {component_type.value} is full")

            latest_inspection = connection.execute(
                """
                SELECT result FROM component_quality_inspections
                WHERE component_batch_id = ?
                ORDER BY inspection_sequence DESC LIMIT 1
                """,
                (batch_id,),
            ).fetchone()
            if latest_inspection is None or latest_inspection["result"] != "PASS":
                raise ComponentNotApprovedError(
                    f"component batch {batch_id} has no passing inspection"
                )

            connection.execute(
                """
                INSERT INTO component_bin_items
                    (batch_id, component_type, deposited_at)
                VALUES (?, ?, ?)
                """,
                (batch_id, component_type.value, timestamp),
            )
        return self.get_bin(component_type)

    def is_station_blocked(self, machine_id: str) -> bool:
        """Return whether the component BIN for this upstream station is full."""

        route = next(
            (
                route
                for route in self.configuration.component_routes
                if route.machine_id == machine_id
            ),
            None,
        )
        return False if route is None else self.get_bin(route.component).is_full

    def consume_component(self, component: ComponentType | str) -> str:
        """Consume and return the oldest available batch ID for a component."""

        component_type = self._component(component)
        timestamp = _utc_iso()
        with self.database.transaction() as connection:
            item = connection.execute(
                """
                SELECT batch_id FROM component_bin_items
                WHERE component_type = ? AND consumed_at IS NULL
                ORDER BY sequence LIMIT 1
                """,
                (component_type.value,),
            ).fetchone()
            if item is None:
                raise InsufficientComponentsError(
                    f"no approved {component_type.value} is available"
                )
            connection.execute(
                "UPDATE component_bin_items SET consumed_at = ? WHERE batch_id = ?",
                (timestamp, item["batch_id"]),
            )
        return item["batch_id"]

    def retrieve_components_for_assembly(self) -> dict[ComponentType, str]:
        """Atomically consume one approved batch of each component for M05."""

        timestamp = _utc_iso()
        with self.database.transaction() as connection:
            selected = self._select_assembly_components(connection)
            for batch_id in selected.values():
                connection.execute(
                    "UPDATE component_bin_items SET consumed_at = ? WHERE batch_id = ?",
                    (timestamp, batch_id),
                )
        return selected

    def consume_assembly_inputs_in_transaction(
        self,
        connection: sqlite3.Connection,
        bom_name: str,
        reference: str,
    ) -> tuple[dict[ComponentType, str], dict[str, MaterialConsumption]]:
        """Consume the four FIFO components and BOM inside a caller transaction."""

        selected = self._select_assembly_components(connection)
        material_usage = self.consume_bom_in_transaction(
            connection,
            bom_name,
            reference=reference,
        )
        consumed_at = _utc_iso()
        for batch_id in selected.values():
            connection.execute(
                "UPDATE component_bin_items SET consumed_at = ? WHERE batch_id = ?",
                (consumed_at, batch_id),
            )
        return selected, material_usage

    def _select_assembly_components(
        self, connection: sqlite3.Connection
    ) -> dict[ComponentType, str]:
        selected: dict[ComponentType, str] = {}
        for component_type in ComponentType:
            row = connection.execute(
                """
                SELECT item.batch_id
                FROM component_bin_items AS item
                JOIN component_batches AS batch ON batch.batch_id = item.batch_id
                WHERE item.component_type = ?
                    AND item.consumed_at IS NULL
                    AND batch.component_type = ?
                    AND batch.status = 'APPROVED'
                    AND (
                        SELECT inspection.result
                        FROM component_quality_inspections AS inspection
                        WHERE inspection.component_batch_id = item.batch_id
                        ORDER BY inspection.inspection_sequence DESC LIMIT 1
                    ) = 'PASS'
                ORDER BY item.sequence LIMIT 1
                """,
                (component_type.value, component_type.value),
            ).fetchone()
            if row is None:
                raise InsufficientComponentsError(
                    f"no approved {component_type.value} is available"
                )
            selected[component_type] = row["batch_id"]
        return selected

    def receive_material(
        self,
        material_name: str,
        quantity: Real,
        *,
        unit: str = "",
        reason: str = "",
    ) -> MaterialStock:
        """Receive material stock and record the receipt in the ledger."""

        material_name = self._validate_material_name(material_name)
        amount = _positive_quantity(quantity)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT quantity, unit FROM raw_material_inventory WHERE material_name = ?",
                (material_name,),
            ).fetchone()
            if row is None:
                balance = amount
                stored_unit = unit
                connection.execute(
                    """
                    INSERT INTO raw_material_inventory (material_name, quantity, unit)
                    VALUES (?, ?, ?)
                    """,
                    (material_name, balance, stored_unit),
                )
            else:
                if unit and row["unit"] and unit != row["unit"]:
                    raise ValueError("material unit cannot change once configured")
                stored_unit = unit or row["unit"]
                balance = row["quantity"] + amount
                connection.execute(
                    """
                    UPDATE raw_material_inventory SET quantity = ?, unit = ?
                    WHERE material_name = ?
                    """,
                    (balance, stored_unit, material_name),
                )
            self._record_material_transaction(
                connection, material_name, "RECEIPT", amount, balance, reason
            )
        return MaterialStock(material_name, balance, stored_unit)

    def consume_material(
        self,
        material_name: str,
        quantity: Real,
        *,
        reason: str = "",
    ) -> MaterialStock:
        """Consume material if sufficient stock is available."""

        material_name = self._validate_material_name(material_name)
        amount = _positive_quantity(quantity)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT quantity, unit FROM raw_material_inventory WHERE material_name = ?",
                (material_name,),
            ).fetchone()
            if row is None or row["quantity"] < amount:
                raise InsufficientMaterialError(
                    f"insufficient stock of {material_name}"
                )
            balance = row["quantity"] - amount
            connection.execute(
                "UPDATE raw_material_inventory SET quantity = ? WHERE material_name = ?",
                (balance, material_name),
            )
            self._record_material_transaction(
                connection, material_name, "CONSUMPTION", amount, balance, reason
            )
        return MaterialStock(material_name, balance, row["unit"])

    def adjust_material(
        self,
        material_name: str,
        quantity_delta: Real,
        *,
        reason: str,
    ) -> MaterialStock:
        """Apply a signed stock adjustment and record the resulting balance."""

        material_name = self._validate_material_name(material_name)
        if isinstance(quantity_delta, bool) or not isinstance(quantity_delta, Real):
            raise ValueError("adjustment must be a finite non-zero number")
        delta = float(quantity_delta)
        if not math.isfinite(delta) or delta == 0:
            raise ValueError("adjustment must be a finite non-zero number")
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT quantity, unit FROM raw_material_inventory WHERE material_name = ?",
                (material_name,),
            ).fetchone()
            current = 0.0 if row is None else row["quantity"]
            unit = "" if row is None else row["unit"]
            balance = current + delta
            if balance < 0:
                raise InsufficientMaterialError(
                    f"adjustment would make stock negative for {material_name}"
                )
            connection.execute(
                """
                INSERT INTO raw_material_inventory (material_name, quantity, unit)
                VALUES (?, ?, ?)
                ON CONFLICT(material_name) DO UPDATE SET quantity = excluded.quantity
                """,
                (material_name, balance, unit),
            )
            self._record_material_transaction(
                connection, material_name, "ADJUSTMENT", delta, balance, reason
            )
        return MaterialStock(material_name, balance, unit)

    def get_material_stock(self, material_name: str) -> Optional[MaterialStock]:
        """Retrieve stock for a material name."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT material_name, quantity, unit FROM raw_material_inventory "
                "WHERE material_name = ?",
                (material_name,),
            ).fetchone()
        if row is None:
            return None
        return MaterialStock(row["material_name"], row["quantity"], row["unit"])

    def list_material_stock(self) -> tuple[MaterialStock, ...]:
        """Retrieve all raw and purchased material stock records."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT material_name, quantity, unit FROM raw_material_inventory "
                "ORDER BY material_name"
            ).fetchall()
        return tuple(MaterialStock(row["material_name"], row["quantity"], row["unit"]) for row in rows)

    def list_material_transactions(
        self, material_name: Optional[str] = None
    ) -> list[dict[str, object]]:
        """Retrieve a material's transaction history, or the complete ledger."""

        query = "SELECT * FROM material_transactions"
        parameters: tuple[object, ...] = ()
        if material_name is not None:
            query += " WHERE material_name = ?"
            parameters = (material_name,)
        query += " ORDER BY sequence"
        with self.database.read_connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [
            {
                "transaction_id": row["transaction_id"],
                "material_name": row["material_name"],
                "transaction_type": row["transaction_type"],
                "quantity": row["quantity"],
                "balance_after": row["balance_after"],
                "reason": row["reason"],
                "occurred_at": datetime.fromisoformat(row["occurred_at"]),
            }
            for row in rows
        ]

    def set_bom_requirements(
        self, bom_name: str, requirements: Mapping[str, Real]
    ) -> None:
        """Persist caller-supplied material quantities per finished lamp.

        No material quantities are assumed or provided by default.
        """

        if not bom_name.strip():
            raise ValueError("BOM name must not be empty")
        if not requirements:
            raise ValueError("BOM requirements must not be empty")
        normalized = {
            self._validate_material_name(name): _positive_quantity(quantity)
            for name, quantity in requirements.items()
        }
        with self.database.transaction() as connection:
            for material_name in normalized:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO raw_material_inventory
                        (material_name, quantity, unit)
                    VALUES (?, 0, '')
                    """,
                    (material_name,),
                )
            connection.execute(
                "DELETE FROM bill_of_material_requirements WHERE bom_name = ?",
                (bom_name,),
            )
            connection.executemany(
                """
                INSERT INTO bill_of_material_requirements
                    (bom_name, material_name, quantity_per_lamp)
                VALUES (?, ?, ?)
                """,
                [
                    (bom_name, material_name, quantity)
                    for material_name, quantity in normalized.items()
                ],
            )

    def get_bom_requirements(self, bom_name: str) -> dict[str, float]:
        """Retrieve configured material quantities per lamp."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT material_name, quantity_per_lamp
                FROM bill_of_material_requirements
                WHERE bom_name = ? ORDER BY material_name
                """,
                (bom_name,),
            ).fetchall()
        return {row["material_name"]: row["quantity_per_lamp"] for row in rows}

    def consume_bom(self, bom_name: str, lamp_count: int = 1) -> dict[str, MaterialStock]:
        """Atomically consume configured BOM quantities for the requested lamps."""

        if isinstance(lamp_count, bool) or not isinstance(lamp_count, int) or lamp_count <= 0:
            raise ValueError("lamp_count must be a positive integer")
        with self.database.transaction() as connection:
            consumptions = self.consume_bom_in_transaction(
                connection,
                bom_name,
                quantity_multiplier=lamp_count,
                reference=f"BOM {bom_name} for {lamp_count} lamp(s)",
            )
        return {
            name: MaterialStock(name, usage.balance_after, usage.unit)
            for name, usage in consumptions.items()
        }

    def consume_bom_in_transaction(
        self,
        connection: sqlite3.Connection,
        bom_name: str,
        *,
        quantity_multiplier: int = 1,
        reference: str,
    ) -> dict[str, MaterialConsumption]:
        """Validate and consume a configured BOM within the caller's transaction."""

        if (
            isinstance(quantity_multiplier, bool)
            or not isinstance(quantity_multiplier, int)
            or quantity_multiplier <= 0
        ):
            raise ValueError("quantity_multiplier must be a positive integer")
        requirements = connection.execute(
            """
            SELECT material_name, quantity_per_lamp
            FROM bill_of_material_requirements WHERE bom_name = ?
            ORDER BY material_name
            """,
            (bom_name,),
        ).fetchall()
        if not requirements:
            raise BOMNotConfiguredError(f"no material BOM configured for {bom_name}")

        pending: list[tuple[str, float, float, str]] = []
        for requirement in requirements:
            material_name = requirement["material_name"]
            amount = requirement["quantity_per_lamp"] * quantity_multiplier
            stock = connection.execute(
                "SELECT quantity, unit FROM raw_material_inventory "
                "WHERE material_name = ?",
                (material_name,),
            ).fetchone()
            if stock is None or stock["quantity"] < amount:
                raise InsufficientMaterialError(
                    f"insufficient stock of {material_name} for BOM {bom_name}"
                )
            pending.append(
                (material_name, amount, stock["quantity"] - amount, stock["unit"])
            )

        consumptions: dict[str, MaterialConsumption] = {}
        for material_name, amount, balance, unit in pending:
            connection.execute(
                "UPDATE raw_material_inventory SET quantity = ? "
                "WHERE material_name = ?",
                (balance, material_name),
            )
            transaction_id = self._record_material_transaction(
                connection,
                material_name,
                "CONSUMPTION",
                amount,
                balance,
                reference,
            )
            consumptions[material_name] = MaterialConsumption(
                material_name,
                amount,
                balance,
                unit,
                transaction_id,
            )
        return consumptions

    @staticmethod
    def _validate_material_name(material_name: str) -> str:
        if not isinstance(material_name, str) or not material_name.strip():
            raise ValueError("material name must not be empty")
        return material_name.strip()

    @staticmethod
    def _record_material_transaction(
        connection: sqlite3.Connection,
        material_name: str,
        transaction_type: str,
        quantity: float,
        balance_after: float,
        reason: str,
    ) -> str:
        transaction_id = str(uuid4())
        connection.execute(
            """
            INSERT INTO material_transactions
                (transaction_id, material_name, transaction_type, quantity,
                 balance_after, reason, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                transaction_id,
                material_name,
                transaction_type,
                quantity,
                balance_after,
                reason,
                _utc_iso(),
            ),
        )
        return transaction_id