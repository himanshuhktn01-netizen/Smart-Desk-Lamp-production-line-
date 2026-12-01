"""M06 final test records and configurable variant test criteria."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Mapping, Optional
from uuid import uuid4

from lampline.core.models import LampVariant
from lampline.production.stations import (
    PRODUCTION_CONFIGURATION,
    OperationConfiguration,
    ProductionConfiguration,
)
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


class FinalTestOutcome(str, Enum):
    """Explicit M06 overall test outcomes."""

    PASS = "PASS"
    REWORK_REQUIRED = "REWORK_REQUIRED"
    SCRAP_REQUIRED = "SCRAP_REQUIRED"


@dataclass(frozen=True)
class OperationTestResult:
    """Inspector/equipment-provided result for one configured M06 operation."""

    measured_values: Mapping[str, object]
    passed: bool
    defect_reason: str = ""


@dataclass(frozen=True)
class FinalTestOperationRecord:
    """Recorded result, measurements, and configured duration of one test."""

    index: int
    operation_name: str
    duration_seconds: int
    passed: bool
    measured_values: Mapping[str, object]
    defect_reason: str


@dataclass(frozen=True)
class FinalTestRecord:
    """Persistent final test result for a finished lamp."""

    test_id: str
    lamp_id: str
    variant: LampVariant
    outcome: FinalTestOutcome
    tested_at: datetime
    defect_reason: str
    criteria: Mapping[str, Mapping[str, object]]
    operations: tuple[FinalTestOperationRecord, ...]

    @property
    def cycle_time_seconds(self) -> int:
        """Return the configured M06 cycle time."""

        return sum(operation.duration_seconds for operation in self.operations)


def _utc_datetime(value: Optional[datetime]) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("test timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


class FinalTesting:
    """Record final test outcomes against explicit, variant-specific criteria."""

    def __init__(
        self,
        database: Database,
        configuration: ProductionConfiguration = PRODUCTION_CONFIGURATION,
    ) -> None:
        self.database = database
        self.configuration = configuration
        station = configuration.station(configuration.testing_machine_id)
        if station is None:
            raise ValueError("final testing station is not configured")
        self._station = station

    def configure_criteria(
        self,
        variant: LampVariant | str,
        criteria: Mapping[str, Mapping[str, object]],
    ) -> None:
        """Persist caller-defined criteria for every M06 operation of a variant.

        Criteria are stored as supplied and are not interpreted as acceptance
        limits; each operation outcome remains an explicit input to ``run_tests``.
        """

        lamp_variant = self._variant(variant)
        expected_names = tuple(operation.name for operation in self._station.operations)
        if set(criteria) != set(expected_names):
            raise ValueError("criteria must be provided for every configured test operation")

        normalized: dict[str, str] = {}
        for operation_name in expected_names:
            operation_criteria = criteria[operation_name]
            if not isinstance(operation_criteria, Mapping) or not operation_criteria:
                raise ValueError(f"criteria for {operation_name} must not be empty")
            try:
                normalized[operation_name] = json.dumps(
                    dict(operation_criteria), separators=(",", ":"), allow_nan=False
                )
            except (TypeError, ValueError) as error:
                raise ValueError(f"criteria for {operation_name} must be JSON serializable") from error

        with self.database.transaction() as connection:
            connection.execute(
                "DELETE FROM final_test_criteria WHERE variant = ?",
                (lamp_variant.value,),
            )
            connection.executemany(
                """
                INSERT INTO final_test_criteria (variant, operation_name, criteria_json)
                VALUES (?, ?, ?)
                """,
                [
                    (lamp_variant.value, operation_name, criteria_json)
                    for operation_name, criteria_json in normalized.items()
                ],
            )

    def get_criteria(
        self, variant: LampVariant | str
    ) -> dict[str, dict[str, object]]:
        """Retrieve the configured criteria for one lamp variant."""

        lamp_variant = self._variant(variant)
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT operation_name, criteria_json FROM final_test_criteria
                WHERE variant = ? ORDER BY rowid
                """,
                (lamp_variant.value,),
            ).fetchall()
        return {
            row["operation_name"]: json.loads(row["criteria_json"])
            for row in rows
        }

    def run_tests(
        self,
        lamp_id: str,
        operation_results: Mapping[str, OperationTestResult],
        outcome: FinalTestOutcome | str,
        *,
        defect_reason: str = "",
        tested_at: Optional[datetime] = None,
    ) -> FinalTestRecord:
        """Record all configured M06 tests and update the lamp's test status."""

        if isinstance(outcome, str):
            try:
                outcome = FinalTestOutcome(outcome)
            except ValueError as error:
                raise ValueError(f"unsupported final test outcome: {outcome}") from error
        if not isinstance(outcome, FinalTestOutcome):
            raise ValueError("final test outcome is required")
        operation_records = self._validate_results(
            operation_results, outcome, defect_reason
        )
        timestamp = _utc_datetime(tested_at)
        test_id = str(uuid4())

        with self.database.transaction() as connection:
            lamp = connection.execute(
                "SELECT variant, status FROM finished_lamps WHERE lamp_id = ?",
                (lamp_id,),
            ).fetchone()
            if lamp is None:
                raise ValueError(f"unknown finished lamp: {lamp_id}")
            if lamp["status"] == "PACKAGED":
                raise ValueError("a packaged lamp cannot be tested again")
            variant = LampVariant(lamp["variant"])
            criteria_rows = connection.execute(
                """
                SELECT operation_name, criteria_json
                FROM final_test_criteria WHERE variant = ?
                """,
                (variant.value,),
            ).fetchall()
            criteria = {
                row["operation_name"]: json.loads(row["criteria_json"])
                for row in criteria_rows
            }
            if set(criteria) != {operation.name for operation in self._station.operations}:
                raise ValueError(f"final test criteria are not configured for {variant.value}")

            criteria_json = json.dumps(criteria, separators=(",", ":"), allow_nan=False)
            connection.execute(
                """
                INSERT INTO final_test_records
                    (test_id, lamp_id, variant, outcome, tested_at,
                     defect_reason, criteria_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    test_id,
                    lamp_id,
                    variant.value,
                    outcome.value,
                    timestamp.isoformat(),
                    defect_reason.strip(),
                    criteria_json,
                ),
            )
            connection.executemany(
                """
                INSERT INTO final_test_operation_records
                    (test_id, operation_index, operation_name, duration_seconds,
                     passed, measured_values_json, defect_reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        test_id,
                        record.index,
                        record.operation_name,
                        record.duration_seconds,
                        int(record.passed),
                        json.dumps(
                            dict(record.measured_values),
                            separators=(",", ":"),
                            allow_nan=False,
                        ),
                        record.defect_reason,
                    )
                    for record in operation_records
                ],
            )
            status = {
                FinalTestOutcome.PASS: "TESTED_PASS",
                FinalTestOutcome.REWORK_REQUIRED: "REWORK_REQUIRED",
                FinalTestOutcome.SCRAP_REQUIRED: "SCRAP_REQUIRED",
            }[outcome]
            connection.execute(
                "UPDATE finished_lamps SET status = ? WHERE lamp_id = ?",
                (status, lamp_id),
            )

        return FinalTestRecord(
            test_id=test_id,
            lamp_id=lamp_id,
            variant=variant,
            outcome=outcome,
            tested_at=timestamp,
            defect_reason=defect_reason.strip(),
            criteria=criteria,
            operations=operation_records,
        )

    def test_history(self, lamp_id: str) -> tuple[FinalTestRecord, ...]:
        """Return complete final test history for a finished lamp."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM final_test_records
                WHERE lamp_id = ? ORDER BY test_sequence
                """,
                (lamp_id,),
            ).fetchall()
            result = tuple(self._record_from_row(connection, row) for row in rows)
        return result

    def _validate_results(
        self,
        results: Mapping[str, OperationTestResult],
        outcome: FinalTestOutcome,
        defect_reason: str,
    ) -> tuple[FinalTestOperationRecord, ...]:
        expected_names = tuple(operation.name for operation in self._station.operations)
        if set(results) != set(expected_names):
            raise ValueError("results must be provided for every configured test operation")

        records: list[FinalTestOperationRecord] = []
        for index, operation in enumerate(self._station.operations, start=1):
            result = results[operation.name]
            if not isinstance(result, OperationTestResult):
                raise ValueError(f"missing result for {operation.name}")
            if not isinstance(result.passed, bool):
                raise ValueError(f"passed must be a bool for {operation.name}")
            if not isinstance(result.measured_values, Mapping) or not result.measured_values:
                raise ValueError(f"measured values are required for {operation.name}")
            if not result.passed and not result.defect_reason.strip():
                raise ValueError(f"failed test {operation.name} requires a defect reason")
            try:
                json.dumps(dict(result.measured_values), allow_nan=False)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    f"measurements for {operation.name} must be JSON serializable"
                ) from error
            records.append(
                FinalTestOperationRecord(
                    index,
                    operation.name,
                    operation.duration_seconds,
                    result.passed,
                    dict(result.measured_values),
                    result.defect_reason.strip(),
                )
            )

        all_passed = all(record.passed for record in records)
        if outcome is FinalTestOutcome.PASS:
            if not all_passed or defect_reason:
                raise ValueError("PASS requires all test operations to pass")
        elif all_passed or not defect_reason.strip():
            raise ValueError(
                "failed overall outcomes require a failing operation and defect reason"
            )
        return tuple(records)

    @staticmethod
    def _variant(value: LampVariant | str) -> LampVariant:
        try:
            return value if isinstance(value, LampVariant) else LampVariant(value)
        except ValueError as error:
            raise ValueError(f"unknown lamp variant: {value}") from error

    def _record_from_row(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> FinalTestRecord:
        operations = connection.execute(
            """
            SELECT operation_index, operation_name, duration_seconds, passed,
                   measured_values_json, defect_reason
            FROM final_test_operation_records
            WHERE test_id = ? ORDER BY operation_index
            """,
            (row["test_id"],),
        ).fetchall()
        return FinalTestRecord(
            test_id=row["test_id"],
            lamp_id=row["lamp_id"],
            variant=LampVariant(row["variant"]),
            outcome=FinalTestOutcome(row["outcome"]),
            tested_at=datetime.fromisoformat(row["tested_at"]),
            defect_reason=row["defect_reason"],
            criteria=json.loads(row["criteria_json"]),
            operations=tuple(
                FinalTestOperationRecord(
                    operation["operation_index"],
                    operation["operation_name"],
                    operation["duration_seconds"],
                    bool(operation["passed"]),
                    json.loads(operation["measured_values_json"]),
                    operation["defect_reason"],
                )
                for operation in operations
            ),
        )
