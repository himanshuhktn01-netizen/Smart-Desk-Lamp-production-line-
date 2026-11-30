"""M07 packaging workflow for final-test-approved lamps."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional
from uuid import uuid4

from lampline.core.models import LampVariant
from lampline.production.final_testing import FinalTestOutcome
from lampline.production.inventory import (
    InventoryManager,
    MaterialConsumption,
)
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)
from lampline.storage.database import Database


def packaging_bom_name(variant: LampVariant | str) -> str:
    """Return the inventory BOM key for one variant's package materials."""

    lamp_variant = variant if isinstance(variant, LampVariant) else LampVariant(variant)
    return f"packaging:{lamp_variant.value}"


@dataclass(frozen=True)
class PackagingOperation:
    """One configured M07 packaging operation."""

    index: int
    name: str
    duration_seconds: int


@dataclass(frozen=True)
class PackageRecord:
    """Package, lamp, shipping, operations, and consumed-material genealogy."""

    package_id: str
    lamp_id: str
    final_test_id: str
    variant: LampVariant
    packaged_at: datetime
    shipping_information: Mapping[str, object]
    operations: tuple[PackagingOperation, ...]
    material_usage: Mapping[str, MaterialConsumption]

    @property
    def cycle_time_seconds(self) -> int:
        """Return the configured M07 cycle time."""

        return sum(operation.duration_seconds for operation in self.operations)


class DuplicatePackagingError(ValueError):
    """Raised when a finished lamp already has a package record."""


class FinalTestNotPassedError(ValueError):
    """Raised when packaging is attempted without a passing final test."""


def _utc_datetime(value: Optional[datetime]) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("packaging timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


class Packaging:
    """Package an approved finished lamp and consume its configured BOM."""

    def __init__(
        self,
        database: Database,
        inventory: InventoryManager,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
    ) -> None:
        if inventory.database is not database:
            raise ValueError("packaging and inventory must use the same database")
        self.database = database
        self.inventory = inventory
        self.configuration = configuration
        station = configuration.station(configuration.packaging_machine_id)
        if station is None:
            raise ValueError("packaging station is not configured")
        self._station = station

    def package(
        self,
        lamp_id: str,
        shipping_information: Mapping[str, object],
        *,
        packaged_at: Optional[datetime] = None,
    ) -> PackageRecord:
        """Create a package only after the lamp's latest M06 result passes."""

        if not isinstance(shipping_information, Mapping) or not shipping_information:
            raise ValueError("shipping information must be a non-empty mapping")
        try:
            shipping_json = json.dumps(
                dict(shipping_information), separators=(",", ":"), allow_nan=False
            )
        except (TypeError, ValueError) as error:
            raise ValueError("shipping information must be JSON serializable") from error

        timestamp = _utc_datetime(packaged_at)
        package_id = str(uuid4())
        operations = tuple(
            PackagingOperation(index, operation.name, operation.duration_seconds)
            for index, operation in enumerate(self._station.operations, start=1)
        )

        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT package_id FROM packaging_records WHERE lamp_id = ?",
                (lamp_id,),
            ).fetchone()
            if existing is not None:
                raise DuplicatePackagingError(
                    f"finished lamp {lamp_id} already has a package"
                )

            lamp = connection.execute(
                "SELECT variant, status FROM finished_lamps WHERE lamp_id = ?",
                (lamp_id,),
            ).fetchone()
            if lamp is None:
                raise ValueError(f"unknown finished lamp: {lamp_id}")
            if lamp["status"] != "TESTED_PASS":
                raise FinalTestNotPassedError(
                    f"finished lamp {lamp_id} has not passed final testing"
                )

            latest_test = connection.execute(
                """
                SELECT test_id, outcome FROM final_test_records
                WHERE lamp_id = ? ORDER BY test_sequence DESC LIMIT 1
                """,
                (lamp_id,),
            ).fetchone()
            if (
                latest_test is None
                or latest_test["outcome"] != FinalTestOutcome.PASS.value
            ):
                raise FinalTestNotPassedError(
                    f"finished lamp {lamp_id} has no passing latest test"
                )

            variant = LampVariant(lamp["variant"])
            material_usage = self.inventory.consume_bom_in_transaction(
                connection,
                packaging_bom_name(variant),
                reference=f"package:{package_id}",
            )
            connection.execute(
                """
                INSERT INTO packaging_records
                    (package_id, lamp_id, final_test_id, variant, packaged_at,
                     shipping_information_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    package_id,
                    lamp_id,
                    latest_test["test_id"],
                    variant.value,
                    timestamp.isoformat(),
                    shipping_json,
                ),
            )
            connection.executemany(
                """
                INSERT INTO packaging_operation_records
                    (package_id, operation_index, operation_name, duration_seconds)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (package_id, op.index, op.name, op.duration_seconds)
                    for op in operations
                ],
            )
            connection.executemany(
                """
                INSERT INTO packaging_material_usage
                    (package_id, material_name, quantity, transaction_id)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (package_id, usage.material_name, usage.quantity, usage.transaction_id)
                    for usage in material_usage.values()
                ],
            )
            connection.execute(
                "UPDATE finished_lamps SET status = 'PACKAGED' WHERE lamp_id = ?",
                (lamp_id,),
            )

        return PackageRecord(
            package_id=package_id,
            lamp_id=lamp_id,
            final_test_id=latest_test["test_id"],
            variant=variant,
            packaged_at=timestamp,
            shipping_information=dict(shipping_information),
            operations=operations,
            material_usage=material_usage,
        )

    def get_package(self, lamp_id: str) -> Optional[PackageRecord]:
        """Retrieve a package record by finished lamp ID."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM packaging_records WHERE lamp_id = ?",
                (lamp_id,),
            ).fetchone()
            if row is None:
                return None
            operation_rows = connection.execute(
                """
                SELECT operation_index, operation_name, duration_seconds
                FROM packaging_operation_records
                WHERE package_id = ? ORDER BY operation_index
                """,
                (row["package_id"],),
            ).fetchall()
            usage_rows = connection.execute(
                """
                SELECT usage.material_name, usage.quantity, usage.transaction_id,
                       tx.balance_after, material.unit
                FROM packaging_material_usage AS usage
                JOIN material_transactions AS tx
                    ON tx.transaction_id = usage.transaction_id
                JOIN raw_material_inventory AS material
                    ON material.material_name = usage.material_name
                WHERE usage.package_id = ?
                """,
                (row["package_id"],),
            ).fetchall()
        return PackageRecord(
            package_id=row["package_id"],
            lamp_id=row["lamp_id"],
            final_test_id=row["final_test_id"],
            variant=LampVariant(row["variant"]),
            packaged_at=datetime.fromisoformat(row["packaged_at"]),
            shipping_information=json.loads(row["shipping_information_json"]),
            operations=tuple(
                PackagingOperation(
                    op["operation_index"], op["operation_name"], op["duration_seconds"]
                )
                for op in operation_rows
            ),
            material_usage={
                usage["material_name"]: MaterialConsumption(
                    usage["material_name"],
                    usage["quantity"],
                    usage["balance_after"],
                    usage["unit"],
                    usage["transaction_id"],
                )
                for usage in usage_rows
            },
        )
