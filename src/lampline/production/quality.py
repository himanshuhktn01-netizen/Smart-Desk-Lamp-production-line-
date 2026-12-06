"""Explicit, traceable quality inspection for manufactured components."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from numbers import Real
from typing import Mapping, Optional
from uuid import uuid4

from lampline.core.models import ComponentType
from lampline.production.components import ComponentBatch
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    ProductionConfiguration,
)
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


class InspectionOutcome(str, Enum):
    """Outcomes explicitly selected by a quality inspector."""

    PASS = "PASS"
    REWORK_REQUIRED = "REWORK_REQUIRED"
    SCRAP_REQUIRED = "SCRAP_REQUIRED"


@dataclass(frozen=True)
class QualityInspection:
    """Immutable quality inspection record."""

    inspection_id: str
    component_batch_id: str
    component_type: ComponentType
    machine_id: str
    timestamp: datetime
    outcome: InspectionOutcome
    defect_description: str = ""
    defect_reason: str = ""
    repairable: Optional[bool] = None


def _timestamp(value: Optional[datetime]) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("inspection timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


class QualityControl:
    """Record inspection decisions and evaluate deterministic demo measurements."""

    def __init__(
        self,
        database: Database,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
        *,
        inspection_criteria: Optional[
            Mapping[ComponentType, Mapping[str, object]]
        ] = None,
    ) -> None:
        self.database = database
        self.configuration = configuration
        if inspection_criteria is None:
            criteria: dict[ComponentType, dict[str, object]] = {}
            for route in configuration.component_routes:
                station = configuration.station(route.machine_id)
                if station is None:
                    raise ValueError(f"missing component station {route.machine_id}")
                criteria[route.component] = {
                    "cycle_time_seconds": {
                        "minimum": station.cycle_time_seconds,
                        "maximum": station.cycle_time_seconds,
                    },
                    "operation_count": {
                        "minimum": len(station.operations),
                        "maximum": len(station.operations),
                    },
                    "repairable": True,
                }
            self._inspection_criteria = criteria
        else:
            self._inspection_criteria = {
                component: dict(criteria)
                for component, criteria in inspection_criteria.items()
            }

    def inspection_criteria(
        self, component: ComponentType
    ) -> dict[str, object]:
        """Return the configured deterministic acceptance criteria."""

        try:
            return dict(self._inspection_criteria[component])
        except KeyError as error:
            raise ValueError(f"inspection criteria are not configured for {component}") from error

    def simulated_measurements(
        self, batch: ComponentBatch, *, repaired: bool = False
    ) -> dict[str, object]:
        """Generate deterministic measurements from the completed machine cycle."""

        measurements: dict[str, object] = {
            "cycle_time_seconds": batch.elapsed_processing_seconds,
            "operation_count": len(batch.completed_operations),
        }
        criteria = self.inspection_criteria(batch.component)
        if repaired:
            repair_values = criteria.get("rework_measurements", {})
            if isinstance(repair_values, Mapping):
                measurements.update(repair_values)
        return measurements

    def evaluate_measurements(
        self,
        component: ComponentType,
        measurements: Mapping[str, object],
        *,
        repaired: bool = False,
    ) -> tuple[InspectionOutcome, str, bool | None]:
        """Derive a QC decision by evaluating measurements against configured limits."""

        criteria = self.inspection_criteria(component)
        failures: list[str] = []
        for name, limits in criteria.items():
            if name in {"repairable", "rework_measurements"}:
                continue
            if isinstance(limits, Mapping):
                measured = measurements.get(name)
                minimum = limits.get("minimum")
                maximum = limits.get("maximum")
                if any(
                    bound is not None
                    and (
                        isinstance(bound, bool)
                        or not isinstance(bound, Real)
                    )
                    for bound in (minimum, maximum)
                ):
                    raise ValueError(f"numeric limits are invalid for {name}")
                if (
                    not isinstance(measured, Real)
                    or isinstance(measured, bool)
                    or (minimum is not None and measured < minimum)
                    or (maximum is not None and measured > maximum)
                ):
                    failures.append(name)
            elif measurements.get(name) != limits:
                failures.append(name)
        if not failures:
            return InspectionOutcome.PASS, "", None

        configured_repairable = criteria.get("repairable", True)
        if not isinstance(configured_repairable, bool):
            raise ValueError("component repairable criterion must be a boolean")
        repairable = configured_repairable
        if repaired or not repairable:
            return (
                InspectionOutcome.SCRAP_REQUIRED,
                "Inspection criteria failed after repair: " + ", ".join(failures),
                False,
            )
        return (
            InspectionOutcome.REWORK_REQUIRED,
            "Inspection criteria failed: " + ", ".join(failures),
            True,
        )

    def inspect(
        self,
        batch: ComponentBatch,
        outcome: InspectionOutcome,
        *,
        defect_description: str = "",
        defect_reason: str = "",
        repairable: Optional[bool] = None,
        inspected_at: Optional[datetime] = None,
    ) -> QualityInspection:
        """Record an explicit inspection result for a completed batch."""

        if not isinstance(batch, ComponentBatch):
            raise ValueError("inspection requires a component batch")
        if not batch.manufactured or not batch.ready_for_quality_inspection:
            raise ValueError("only a manufactured batch can be inspected")
        route = next(
            (
                configured_route
                for configured_route in self.configuration.component_routes
                if configured_route.component is batch.component
            ),
            None,
        )
        station = (
            None
            if route is None
            else self.configuration.station(route.machine_id)
        )
        if (
            station is None
            or batch.machine_id != station.machine_id
            or batch.operations != station.operations
            or batch.completed_operations != station.operations
            or not math.isclose(
                batch.elapsed_processing_seconds,
                station.cycle_time_seconds,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
        ):
            raise ValueError("batch does not match a configured component route")
        if isinstance(outcome, str):
            try:
                outcome = InspectionOutcome(outcome)
            except ValueError as error:
                raise ValueError(f"unsupported inspection outcome: {outcome}") from error
        if not isinstance(outcome, InspectionOutcome):
            raise ValueError("inspection outcome is required")
        self._validate_decision(
            outcome,
            defect_description=defect_description,
            defect_reason=defect_reason,
            repairable=repairable,
        )

        inspection = QualityInspection(
            inspection_id=str(uuid4()),
            component_batch_id=batch.batch_id,
            component_type=batch.component,
            machine_id=batch.machine_id,
            timestamp=_timestamp(inspected_at),
            outcome=outcome,
            defect_description=defect_description.strip(),
            defect_reason=defect_reason.strip(),
            repairable=repairable,
        )
        self._persist(batch, inspection)
        return inspection

    @staticmethod
    def _validate_decision(
        outcome: InspectionOutcome | str,
        *,
        defect_description: str,
        defect_reason: str,
        repairable: Optional[bool],
    ) -> None:
        if outcome is InspectionOutcome.PASS:
            if defect_description or defect_reason or repairable is not None:
                raise ValueError("a passing inspection cannot have defect disposition")
            return
        if not defect_description.strip() or not defect_reason.strip():
            raise ValueError("failed inspections require a defect description and reason")
        if outcome is InspectionOutcome.REWORK_REQUIRED and repairable is not True:
            raise ValueError("REWORK_REQUIRED requires a repairable defect")
        if outcome is InspectionOutcome.SCRAP_REQUIRED and repairable is not False:
            raise ValueError("SCRAP_REQUIRED requires a non-repairable defect")

    def _persist(self, batch: ComponentBatch, inspection: QualityInspection) -> None:
        timestamp = inspection.timestamp.isoformat()
        with self.database.transaction() as connection:
            stored_batch = connection.execute(
                "SELECT component_type, machine_id, status FROM component_batches "
                "WHERE batch_id = ?",
                (batch.batch_id,),
            ).fetchone()
            if stored_batch is None:
                connection.execute(
                    """
                    INSERT INTO component_batches
                        (batch_id, component_type, machine_id, status, registered_at)
                    VALUES (?, ?, ?, 'READY_FOR_QUALITY_INSPECTION', ?)
                    """,
                    (
                        batch.batch_id,
                        batch.component.value,
                        batch.machine_id,
                        timestamp,
                    ),
                )
            elif (
                stored_batch["component_type"] != batch.component.value
                or stored_batch["machine_id"] != batch.machine_id
            ):
                raise ValueError("batch identity conflicts with persisted component record")
            elif stored_batch["status"] != "READY_FOR_QUALITY_INSPECTION":
                raise ValueError(
                    f"component batch cannot be inspected from status {stored_batch['status']}"
                )

            connection.execute(
                """
                INSERT INTO component_quality_inspections
                    (inspection_id, component_batch_id, machine_id, inspected_at,
                     result, defect_description, defect_reason, repairable)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    inspection.inspection_id,
                    inspection.component_batch_id,
                    inspection.machine_id,
                    timestamp,
                    inspection.outcome.value,
                    inspection.defect_description,
                    inspection.defect_reason,
                    None if inspection.repairable is None else int(inspection.repairable),
                ),
            )
            batch_status = {
                InspectionOutcome.PASS: "APPROVED",
                InspectionOutcome.REWORK_REQUIRED: "REWORK_REQUIRED",
                InspectionOutcome.SCRAP_REQUIRED: "SCRAP_REQUIRED",
            }[inspection.outcome]
            connection.execute(
                "UPDATE component_batches SET status = ? WHERE batch_id = ?",
                (batch_status, batch.batch_id),
            )

    def get_inspection(self, inspection_id: str) -> Optional[QualityInspection]:
        """Retrieve an inspection by its unique identifier."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT inspection_id, component_batch_id, machine_id, inspected_at,
                       result, defect_description, defect_reason, repairable,
                       (SELECT component_type FROM component_batches
                        WHERE batch_id = component_batch_id) AS component_type
                FROM component_quality_inspections
                WHERE inspection_id = ?
                """,
                (inspection_id,),
            ).fetchone()
        return None if row is None else self._from_row(row)

    def inspection_history(self, batch_id: str) -> tuple[QualityInspection, ...]:
        """Return every inspection for a batch in recorded order."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT inspection_id, component_batch_id, machine_id, inspected_at,
                       result, defect_description, defect_reason, repairable,
                       (SELECT component_type FROM component_batches
                        WHERE batch_id = component_batch_id) AS component_type
                FROM component_quality_inspections
                WHERE component_batch_id = ?
                ORDER BY inspection_sequence
                """,
                (batch_id,),
            ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    @staticmethod
    def _from_row(row: sqlite3.Row) -> QualityInspection:
        repairable = row["repairable"]
        return QualityInspection(
            inspection_id=row["inspection_id"],
            component_batch_id=row["component_batch_id"],
            component_type=ComponentType(row["component_type"]),
            machine_id=row["machine_id"],
            timestamp=datetime.fromisoformat(row["inspected_at"]),
            outcome=InspectionOutcome(row["result"]),
            defect_description=row["defect_description"],
            defect_reason=row["defect_reason"],
            repairable=None if repairable is None else bool(repairable),
        )