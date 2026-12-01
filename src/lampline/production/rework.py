"""Traceable component rework and scrap workflows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Optional
from uuid import uuid4

from lampline.core.models import ComponentType
from lampline.production.quality import InspectionOutcome, QualityInspection
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


class ReworkStatus(str, Enum):
    """Lifecycle states for a repairable component batch."""

    OPEN = "OPEN"
    AWAITING_REINSPECTION = "AWAITING_REINSPECTION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class ReworkRecord:
    """A repair record tied to its source component batch and inspections."""

    rework_id: str
    component_batch_id: str
    origin_inspection_id: str
    component_type: ComponentType
    defect_reason: str
    repair_actions: str
    assigned_to: str
    created_at: datetime
    repaired_at: Optional[datetime]
    completed_at: Optional[datetime]
    reinspection_id: Optional[str]
    status: ReworkStatus


@dataclass(frozen=True)
class ScrapRecord:
    """A permanent scrap disposition linked to an inspection."""

    scrap_id: str
    component_batch_id: str
    inspection_id: str
    reason: str
    source: str
    scrapped_at: datetime


def _utc_iso(value: Optional[datetime] = None) -> str:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


class ReworkManager:
    """Route defective components to repair or permanent scrap."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def process_inspection(
        self,
        inspection: QualityInspection,
        *,
        assigned_to: str = "",
    ) -> Optional[ReworkRecord | ScrapRecord]:
        """Create rework/scrap records or close a reinspection workflow.

        A non-PASS inspection after repair is treated as a failed reinspection
        and permanently scraps the component, regardless of the new defect's
        nominal repairability.
        """

        if not isinstance(inspection, QualityInspection):
            raise ValueError("inspection must be a persisted quality inspection")
        if assigned_to and not assigned_to.strip():
            raise ValueError("assigned_to must not be blank")

        now = _utc_iso()
        with self.database.transaction() as connection:
            saved = connection.execute(
                """
                SELECT i.component_batch_id, i.result, i.defect_description,
                       i.defect_reason, i.repairable, b.component_type, b.status
                FROM component_quality_inspections AS i
                JOIN component_batches AS b ON b.batch_id = i.component_batch_id
                WHERE i.inspection_id = ?
                """,
                (inspection.inspection_id,),
            ).fetchone()
            if saved is None:
                raise ValueError("inspection must be saved before disposition")
            if (
                saved["component_batch_id"] != inspection.component_batch_id
                or saved["result"] != inspection.outcome.value
            ):
                raise ValueError("inspection details do not match the persisted record")

            existing = connection.execute(
                "SELECT * FROM rework_records WHERE component_batch_id = ?",
                (inspection.component_batch_id,),
            ).fetchone()
            existing_scrap = connection.execute(
                "SELECT scrap_id FROM scrap_records WHERE component_batch_id = ?",
                (inspection.component_batch_id,),
            ).fetchone()
            if existing_scrap is not None:
                raise ValueError("component already has a terminal scrap disposition")

            if saved["result"] == InspectionOutcome.PASS.value:
                if existing is None:
                    return None
                if existing["status"] != ReworkStatus.AWAITING_REINSPECTION.value:
                    raise ValueError("rework record is not awaiting reinspection")
                connection.execute(
                    """
                    UPDATE rework_records
                    SET status = ?, reinspection_id = ?, completed_at = ?
                    WHERE rework_id = ?
                    """,
                    (
                        ReworkStatus.COMPLETED.value,
                        inspection.inspection_id,
                        now,
                        existing["rework_id"],
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM rework_records WHERE rework_id = ?",
                    (existing["rework_id"],),
                ).fetchone()
                return self._rework_from_row(row)

            if existing is not None:
                if inspection.inspection_id == existing["origin_inspection_id"]:
                    raise ValueError("inspection has already been routed to rework")
                if existing["status"] != ReworkStatus.AWAITING_REINSPECTION.value:
                    raise ValueError("component already has a terminal rework disposition")
                reason = self._scrap_reason(
                    saved["defect_reason"], saved["defect_description"]
                )
                scrap_id = self._insert_scrap(
                    connection,
                    inspection.component_batch_id,
                    inspection.inspection_id,
                    reason,
                    "REWORK",
                    now,
                )
                connection.execute(
                    """
                    UPDATE rework_records
                    SET status = ?, reinspection_id = ?, completed_at = ?
                    WHERE rework_id = ?
                    """,
                    (
                        ReworkStatus.FAILED.value,
                        inspection.inspection_id,
                        now,
                        existing["rework_id"],
                    ),
                )
                connection.execute(
                    "UPDATE component_batches SET status = 'SCRAPPED' WHERE batch_id = ?",
                    (inspection.component_batch_id,),
                )
                row = connection.execute(
                    "SELECT * FROM scrap_records WHERE scrap_id = ?", (scrap_id,)
                ).fetchone()
                return self._scrap_from_row(row)

            if saved["result"] == InspectionOutcome.REWORK_REQUIRED.value:
                if saved["repairable"] != 1:
                    raise ValueError("only repairable defects may enter rework")
                rework_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO rework_records
                        (rework_id, component_batch_id, origin_inspection_id,
                         component_type, defect_reason, assigned_to, created_at, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rework_id,
                        inspection.component_batch_id,
                        inspection.inspection_id,
                        saved["component_type"],
                        saved["defect_reason"],
                        assigned_to.strip(),
                        now,
                        ReworkStatus.OPEN.value,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM rework_records WHERE rework_id = ?", (rework_id,)
                ).fetchone()
                return self._rework_from_row(row)

            if saved["result"] == InspectionOutcome.SCRAP_REQUIRED.value:
                if saved["repairable"] != 0:
                    raise ValueError("direct scrap requires a non-repairable defect")
                reason = self._scrap_reason(
                    saved["defect_reason"], saved["defect_description"]
                )
                scrap_id = self._insert_scrap(
                    connection,
                    inspection.component_batch_id,
                    inspection.inspection_id,
                    reason,
                    "QUALITY_CONTROL",
                    now,
                )
                connection.execute(
                    "UPDATE component_batches SET status = 'SCRAPPED' WHERE batch_id = ?",
                    (inspection.component_batch_id,),
                )
                row = connection.execute(
                    "SELECT * FROM scrap_records WHERE scrap_id = ?", (scrap_id,)
                ).fetchone()
                return self._scrap_from_row(row)

            raise ValueError(f"unsupported inspection result: {saved['result']}")

    def complete_repair(
        self,
        rework_id: str,
        repair_actions: str,
        *,
        repaired_at: Optional[datetime] = None,
    ) -> ReworkRecord:
        """Record completed repair and return its batch for QC reinspection."""

        if not repair_actions.strip():
            raise ValueError("repair actions must not be empty")
        timestamp = _utc_iso(repaired_at)
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM rework_records WHERE rework_id = ?", (rework_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown rework record: {rework_id}")
            if row["status"] != ReworkStatus.OPEN.value:
                raise ValueError("only open rework can be completed")
            connection.execute(
                """
                UPDATE rework_records
                SET repair_actions = ?, repaired_at = ?, status = ?
                WHERE rework_id = ?
                """,
                (
                    repair_actions.strip(),
                    timestamp,
                    ReworkStatus.AWAITING_REINSPECTION.value,
                    rework_id,
                ),
            )
            connection.execute(
                """
                UPDATE component_batches SET status = 'READY_FOR_QUALITY_INSPECTION'
                WHERE batch_id = ?
                """,
                (row["component_batch_id"],),
            )
            updated = connection.execute(
                "SELECT * FROM rework_records WHERE rework_id = ?", (rework_id,)
            ).fetchone()
        return self._rework_from_row(updated)

    def get_rework(self, rework_id: str) -> Optional[ReworkRecord]:
        """Retrieve one rework record."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM rework_records WHERE rework_id = ?", (rework_id,)
            ).fetchone()
        return None if row is None else self._rework_from_row(row)

    def rework_history(self, batch_id: str) -> tuple[ReworkRecord, ...]:
        """Return rework history for a component batch."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM rework_records WHERE component_batch_id = ? "
                "ORDER BY created_at, rework_id",
                (batch_id,),
            ).fetchall()
        return tuple(self._rework_from_row(row) for row in rows)

    def get_scrap(self, batch_id: str) -> Optional[ScrapRecord]:
        """Retrieve the permanent scrap record for a batch, if any."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM scrap_records WHERE component_batch_id = ?",
                (batch_id,),
            ).fetchone()
        return None if row is None else self._scrap_from_row(row)

    def scrap_history(self) -> tuple[ScrapRecord, ...]:
        """Return all scrap dispositions in timestamp order."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM scrap_records ORDER BY scrapped_at, scrap_id"
            ).fetchall()
        return tuple(self._scrap_from_row(row) for row in rows)

    @staticmethod
    def _insert_scrap(
        connection: sqlite3.Connection,
        batch_id: str,
        inspection_id: str,
        reason: str,
        source: str,
        timestamp: str,
    ) -> str:
        scrap_id = str(uuid4())
        connection.execute(
            """
            INSERT INTO scrap_records
                (scrap_id, component_batch_id, inspection_id, reason, source, scrapped_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (scrap_id, batch_id, inspection_id, reason, source, timestamp),
        )
        return scrap_id

    @staticmethod
    def _scrap_reason(reason: str, description: str) -> str:
        return f"{reason}: {description}" if description else reason

    @staticmethod
    def _rework_from_row(row: sqlite3.Row) -> ReworkRecord:
        return ReworkRecord(
            rework_id=row["rework_id"],
            component_batch_id=row["component_batch_id"],
            origin_inspection_id=row["origin_inspection_id"],
            component_type=ComponentType(row["component_type"]),
            defect_reason=row["defect_reason"],
            repair_actions=row["repair_actions"],
            assigned_to=row["assigned_to"],
            created_at=datetime.fromisoformat(row["created_at"]),
            repaired_at=(
                None
                if row["repaired_at"] is None
                else datetime.fromisoformat(row["repaired_at"])
            ),
            completed_at=(
                None
                if row["completed_at"] is None
                else datetime.fromisoformat(row["completed_at"])
            ),
            reinspection_id=row["reinspection_id"],
            status=ReworkStatus(row["status"]),
        )

    @staticmethod
    def _scrap_from_row(row: sqlite3.Row) -> ScrapRecord:
        return ScrapRecord(
            scrap_id=row["scrap_id"],
            component_batch_id=row["component_batch_id"],
            inspection_id=row["inspection_id"],
            reason=row["reason"],
            source=row["source"],
            scrapped_at=datetime.fromisoformat(row["scrapped_at"]),
        )