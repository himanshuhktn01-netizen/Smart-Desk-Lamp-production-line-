"""M05 final assembly and product component genealogy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Optional
from uuid import uuid4

from lampline.core.models import ComponentType, LampVariant, ProductionItem
from lampline.production.inventory import InventoryManager
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    OperationConfiguration,
    ProductionConfiguration,
)
from lampline.storage.database import Database


def assembly_bom_name(variant: LampVariant | str) -> str:
    """Return the inventory BOM key for one lamp variant's assembly materials."""

    lamp_variant = variant if isinstance(variant, LampVariant) else LampVariant(variant)
    return f"assembly:{lamp_variant.value}"


@dataclass(frozen=True)
class AssemblyStep:
    """One configured M05 operation and its nominal cycle duration."""

    index: int
    name: str
    duration_seconds: int


@dataclass(frozen=True)
class AssemblyRecord:
    """Finished lamp data, assembly steps, and component batch genealogy."""

    assembly_id: str
    lamp: ProductionItem
    component_batch_ids: Mapping[ComponentType, str]
    steps: tuple[AssemblyStep, ...]

    @property
    def lamp_id(self) -> str:
        """Return the unique finished lamp identifier."""

        return self.lamp.item_id

    @property
    def variant(self) -> LampVariant:
        """Return the finished lamp variant."""

        return self.lamp.variant

    @property
    def assembled_at(self) -> datetime:
        """Return the timezone-aware assembly timestamp."""

        return self.lamp.created_at

    @property
    def cycle_time_seconds(self) -> int:
        """Return the configured M05 cycle time."""

        return sum(step.duration_seconds for step in self.steps)


class FinalAssembly:
    """Assemble a lamp atomically from four approved BIN components."""

    def __init__(
        self,
        database: Database,
        inventory: InventoryManager,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
    ) -> None:
        if inventory.database is not database:
            raise ValueError("assembly and inventory must use the same database")
        self.database = database
        self.inventory = inventory
        self.configuration = configuration
        station = configuration.station(configuration.assembly_machine_id)
        if station is None:
            raise ValueError("assembly station is not configured")
        self._station = station

    def assemble(
        self,
        variant: LampVariant | str,
        *,
        assembled_at: Optional[datetime] = None,
    ) -> AssemblyRecord:
        """Create and persist a finished lamp using its configured material BOM."""

        lamp_variant = variant if isinstance(variant, LampVariant) else LampVariant(variant)
        timestamp = assembled_at or datetime.now(timezone.utc)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("assembly timestamp must be timezone-aware")
        assembly_id = str(uuid4())
        lamp_id = str(uuid4())
        bom_name = assembly_bom_name(lamp_variant)
        steps = tuple(
            AssemblyStep(index, operation.name, operation.duration_seconds)
            for index, operation in enumerate(self._station.operations, start=1)
        )

        with self.database.transaction() as connection:
            component_batches, material_usage = (
                self.inventory.consume_assembly_inputs_in_transaction(
                    connection,
                    bom_name,
                    reference=f"assembly:{assembly_id}",
                )
            )
            connection.execute(
                """
                INSERT INTO finished_lamps (lamp_id, variant, assembled_at, status)
                VALUES (?, ?, ?, 'ASSEMBLED')
                """,
                (lamp_id, lamp_variant.value, timestamp.isoformat()),
            )
            connection.execute(
                """
                INSERT INTO assembly_records
                    (assembly_id, lamp_id, machine_id, assembled_at, cycle_time_seconds)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    assembly_id,
                    lamp_id,
                    self._station.machine_id,
                    timestamp.isoformat(),
                    self._station.cycle_time_seconds,
                ),
            )
            connection.executemany(
                """
                INSERT INTO assembly_component_genealogy
                    (assembly_id, lamp_id, component_type, component_batch_id)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (assembly_id, lamp_id, component.value, batch_id)
                    for component, batch_id in component_batches.items()
                ],
            )
            connection.executemany(
                """
                INSERT INTO assembly_operation_records
                    (assembly_id, operation_index, operation_name, duration_seconds)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (assembly_id, step.index, step.name, step.duration_seconds)
                    for step in steps
                ],
            )
            connection.executemany(
                """
                INSERT INTO assembly_material_usage
                    (assembly_id, material_name, quantity, transaction_id)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        assembly_id,
                        usage.material_name,
                        usage.quantity,
                        usage.transaction_id,
                    )
                    for usage in material_usage.values()
                ],
            )

        lamp = ProductionItem(
            item_id=lamp_id,
            variant=lamp_variant,
            components=tuple(ComponentType),
            created_at=timestamp,
        )
        return AssemblyRecord(assembly_id, lamp, component_batches, steps)

    def get_assembly(self, lamp_id: str) -> Optional[AssemblyRecord]:
        """Retrieve an assembly and its complete component genealogy."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT a.assembly_id, a.lamp_id, l.variant, a.assembled_at
                FROM assembly_records AS a
                JOIN finished_lamps AS l ON l.lamp_id = a.lamp_id
                WHERE a.lamp_id = ?
                """,
                (lamp_id,),
            ).fetchone()
            if row is None:
                return None
            genealogy = connection.execute(
                """
                SELECT component_type, component_batch_id
                FROM assembly_component_genealogy
                WHERE assembly_id = ?
                ORDER BY component_type
                """,
                (row["assembly_id"],),
            ).fetchall()
            operation_rows = connection.execute(
                """
                SELECT operation_index, operation_name, duration_seconds
                FROM assembly_operation_records
                WHERE assembly_id = ? ORDER BY operation_index
                """,
                (row["assembly_id"],),
            ).fetchall()

        assembled_at = datetime.fromisoformat(row["assembled_at"])
        lamp = ProductionItem(
            item_id=row["lamp_id"],
            variant=LampVariant(row["variant"]),
            components=tuple(ComponentType),
            created_at=assembled_at,
        )
        return AssemblyRecord(
            assembly_id=row["assembly_id"],
            lamp=lamp,
            component_batch_ids={
                ComponentType(item["component_type"]): item["component_batch_id"]
                for item in genealogy
            },
            steps=tuple(
                AssemblyStep(
                    operation["operation_index"],
                    operation["operation_name"],
                    operation["duration_seconds"],
                )
                for operation in operation_rows
            ),
        )
