"""One-time demo inventory/BOM bootstrap and automatic supplier replenishment."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

from lampline.core.models import LampVariant
from lampline.core.settings import (
    DEFAULT_ASSEMBLY_BOMS,
    DEFAULT_MATERIALS,
    DEFAULT_PACKAGING_BOMS,
    DEFAULT_FINAL_TEST_CRITERIA,
)
from lampline.production.assembly import assembly_bom_name
from lampline.production.final_testing import FinalTesting
from lampline.production.inventory import InventoryManager
from lampline.production.packaging import packaging_bom_name
from lampline.storage.database import Database


class DemoInventoryService:
    """Initialize simulation stock once and replenish low stock automatically."""

    def __init__(
        self,
        database: Database,
        inventory: InventoryManager,
        final_testing: FinalTesting,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.database = database
        self.inventory = inventory
        self.final_testing = final_testing
        self._clock = clock

    def ensure_initialized(self) -> bool:
        """Initialize demo stock, BOMs, and test criteria once without overwriting."""

        now = self._clock().astimezone(timezone.utc)
        now_iso = now.isoformat()
        newly_initialized = False

        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT initialized FROM inventory_bootstrap_state WHERE singleton_id = 1"
            ).fetchone()
            already_done = row is not None and bool(row["initialized"])

            for material in DEFAULT_MATERIALS:
                existing_stock = connection.execute(
                    "SELECT quantity, unit FROM raw_material_inventory WHERE material_name = ?",
                    (material.material_name,),
                ).fetchone()
                if not already_done:
                    if existing_stock is None:
                        connection.execute(
                            """
                            INSERT INTO raw_material_inventory (material_name, quantity, unit)
                            VALUES (?, ?, ?)
                            """,
                            (material.material_name, material.initial_quantity, material.unit),
                        )
                        connection.execute(
                            """
                            INSERT INTO material_transactions
                                (transaction_id, material_name, transaction_type,
                                 quantity, balance_after, reason, occurred_at)
                            VALUES (?, ?, 'RECEIPT', ?, ?, ?, ?)
                            """,
                            (
                                str(uuid4()),
                                material.material_name,
                                material.initial_quantity,
                                material.initial_quantity,
                                "initial demo inventory load",
                                now_iso,
                            ),
                        )
                    elif float(existing_stock["quantity"]) == 0.0:
                        connection.execute(
                            """
                            UPDATE raw_material_inventory
                            SET quantity = ?, unit = ?
                            WHERE material_name = ?
                            """,
                            (material.initial_quantity, material.unit, material.material_name),
                        )
                        connection.execute(
                            """
                            INSERT INTO material_transactions
                                (transaction_id, material_name, transaction_type,
                                 quantity, balance_after, reason, occurred_at)
                            VALUES (?, ?, 'RECEIPT', ?, ?, ?, ?)
                            """,
                            (
                                str(uuid4()),
                                material.material_name,
                                material.initial_quantity,
                                material.initial_quantity,
                                "initial demo inventory load",
                                now_iso,
                            ),
                        )
                connection.execute(
                    """
                    INSERT OR IGNORE INTO inventory_replenishment_rules
                        (material_name, category, reorder_threshold, target_level)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        material.material_name,
                        material.category,
                        material.reorder_threshold,
                        material.target_level,
                    ),
                )

            if not already_done:
                connection.execute(
                    """
                    INSERT INTO inventory_bootstrap_state
                        (singleton_id, initialized, initialized_at)
                    VALUES (1, 1, ?)
                    ON CONFLICT(singleton_id) DO UPDATE SET
                        initialized = 1,
                        initialized_at = COALESCE(inventory_bootstrap_state.initialized_at, excluded.initialized_at)
                    """,
                    (now_iso,),
                )
                connection.execute(
                    """
                    INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
                    VALUES (?, ?, 'inventory.initially_loaded', ?)
                    """,
                    (
                        str(uuid4()),
                        now_iso,
                        json.dumps(
                            {"materials_count": len(DEFAULT_MATERIALS), "unit_mode": "simulation"},
                            separators=(",", ":"),
                        ),
                    ),
                )
                newly_initialized = True

        # Configure default BOMs only when not already configured
        for variant, bom in DEFAULT_ASSEMBLY_BOMS.items():
            bom_name = assembly_bom_name(variant)
            if not self.inventory.get_bom_requirements(bom_name):
                self.inventory.set_bom_requirements(bom_name, bom)
        for variant, bom in DEFAULT_PACKAGING_BOMS.items():
            bom_name = packaging_bom_name(variant)
            if not self.inventory.get_bom_requirements(bom_name):
                self.inventory.set_bom_requirements(bom_name, bom)

        # Configure default M06 final test criteria only when not already configured
        for variant, criteria in DEFAULT_FINAL_TEST_CRITERIA.items():
            if not self.final_testing.get_criteria(variant):
                self.final_testing.configure_criteria(variant, criteria)

        return newly_initialized

    def replenish_low_stock(self) -> list[dict[str, object]]:
        """Detect low stock and atomically record supplier replenishment receipts."""

        now = self._clock().astimezone(timezone.utc)
        now_iso = now.isoformat()
        replenished: list[dict[str, object]] = []

        with self.database.transaction() as connection:
            rows = connection.execute(
                """
                SELECT rules.material_name, rules.category,
                       rules.reorder_threshold, rules.target_level,
                       stock.quantity, stock.unit
                FROM inventory_replenishment_rules AS rules
                JOIN raw_material_inventory AS stock
                    ON stock.material_name = rules.material_name
                WHERE stock.quantity <= rules.reorder_threshold
                  AND rules.target_level > stock.quantity
                ORDER BY rules.material_name
                """
            ).fetchall()

            for row in rows:
                material_name = row["material_name"]
                category = row["category"]
                current_qty = float(row["quantity"])
                target_level = float(row["target_level"])
                unit = row["unit"] or "sim-units (demo)"
                added = target_level - current_qty
                if added <= 0:
                    continue

                connection.execute(
                    """
                    UPDATE raw_material_inventory
                    SET quantity = ?, unit = ?
                    WHERE material_name = ?
                    """,
                    (target_level, unit, material_name),
                )
                tx_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO material_transactions
                        (transaction_id, material_name, transaction_type,
                         quantity, balance_after, reason, occurred_at)
                    VALUES (?, ?, 'RECEIPT', ?, ?, ?, ?)
                    """,
                    (
                        tx_id,
                        material_name,
                        added,
                        target_level,
                        f"auto supplier replenishment ({category})",
                        now_iso,
                    ),
                )
                connection.execute(
                    """
                    UPDATE inventory_replenishment_rules
                    SET last_replenished_at = ?
                    WHERE material_name = ?
                    """,
                    (now_iso, material_name),
                )
                event_type = (
                    "inventory.raw_material_replenished"
                    if category == "raw"
                    else "inventory.purchased_component_replenished"
                )
                payload = {
                    "material_name": material_name,
                    "category": category,
                    "added_quantity": added,
                    "balance_after": target_level,
                    "unit": unit,
                    "transaction_id": tx_id,
                }
                connection.execute(
                    """
                    INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (str(uuid4()), now_iso, event_type, json.dumps(payload, separators=(",", ":"))),
                )
                replenished.append(payload)

        return replenished
