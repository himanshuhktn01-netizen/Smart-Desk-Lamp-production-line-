"""Persisted fault lifecycle management, separate from detection and control."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping, Optional, Protocol
from uuid import uuid4

from lampline.core.models import Fault, FaultSeverity
from lampline.storage.database import Database


AuthorizationCheck = Callable[[str, str], bool]


class FaultController(Protocol):
    """Engine operations required to apply and recover machine fault holds."""

    def fault_affected_work(
        self, machine_id: str
    ) -> tuple[Mapping[str, object], ...]: ...

    def apply_critical_fault(
        self, machine_id: str, fault_id: str, reason: str
    ) -> None: ...

    def apply_emergency_fault(
        self,
        machine_id: str,
        fault_id: str,
        reason: str,
        affected_work: tuple[Mapping[str, object], ...],
    ) -> None: ...

    def resume_after_fault(
        self,
        machine_id: str,
        fault_id: str,
        severity: FaultSeverity,
        disposition: str,
    ) -> None: ...


@dataclass(frozen=True)
class FaultRecord:
    """Fault data plus acknowledgement, resolution, and affected-work history."""

    fault_id: str
    severity: FaultSeverity
    description: str
    code: str
    machine_id: Optional[str]
    timestamp: datetime
    condition_key: str
    acknowledged_by: Optional[str]
    acknowledged_at: Optional[datetime]
    notification_closed_at: Optional[datetime]
    resolved_by: Optional[str]
    resolved_at: Optional[datetime]
    resolution_notes: str
    resolution_disposition: str
    affected_work: tuple[Mapping[str, object], ...]
    recovery_completed_at: Optional[datetime]
    requires_maintenance: bool

    @property
    def active(self) -> bool:
        """Whether the fault still needs resolution or machine recovery."""

        if self.resolved_at is None:
            return True
        return (
            self.severity in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY)
            and self.recovery_completed_at is None
        )

    @property
    def requires_operator_recovery(self) -> bool:
        """Whether an administrator resolved the fault but the machine is held."""

        return (
            self.resolved_at is not None
            and self.severity in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY)
            and self.recovery_completed_at is None
        )


@dataclass(frozen=True)
class FaultHistoryEntry:
    """One immutable acknowledgement, closure, resolution, or recovery action."""

    history_id: str
    fault_id: str
    action: str
    actor_id: str
    occurred_at: datetime
    details: Mapping[str, object]


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("fault timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _timestamp(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return _utc_datetime(parsed)


def _required_timestamp(value: str, field_name: str) -> datetime:
    parsed = _timestamp(value)
    if parsed is None:
        raise ValueError(f"stored fault {field_name} timestamp is missing")
    return parsed


def _normalize_condition(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _severity_rank(severity: FaultSeverity) -> int:
    return {
        FaultSeverity.INFORMATION: 0,
        FaultSeverity.WARNING: 1,
        FaultSeverity.CRITICAL: 2,
        FaultSeverity.EMERGENCY: 3,
    }[severity]


def _deny_authorization(actor_id: str, permission: str) -> bool:
    """Deny privileged actions until an application supplies an auth policy."""

    _ = actor_id, permission
    return False


class FaultManager:
    """Record operator-reported faults and delegate machine actions to engine.

    No automatic detection or authentication is provided. Critical and emergency
    resolution requires an injected authorization policy; the default denies it.
    """

    def __init__(
        self,
        database: Database,
        *,
        controller: Optional[FaultController] = None,
        authorize: Optional[AuthorizationCheck] = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        auto_close_information: bool = True,
    ) -> None:
        self.database = database
        self.controller = controller
        self._authorize = authorize or _deny_authorization
        self._clock = clock
        self.auto_close_information = auto_close_information

    def report_fault(
        self,
        severity: FaultSeverity | str,
        description: str,
        *,
        machine_id: Optional[str] = None,
        code: str = "",
        condition_key: str = "",
        requires_maintenance: bool = False,
        affected_components: Iterable[object] = (),
        auto_close_information: Optional[bool] = None,
    ) -> FaultRecord:
        """Record an explicit fault and apply its severity-specific machine action."""

        try:
            fault_severity = (
                severity if isinstance(severity, FaultSeverity) else FaultSeverity(severity)
            )
        except ValueError as error:
            raise ValueError(f"unsupported fault severity: {severity}") from error
        if not isinstance(description, str) or not description.strip():
            raise ValueError("fault description must not be empty")
        if not isinstance(code, str):
            raise ValueError("fault code must be a string")
        if not isinstance(condition_key, str):
            raise ValueError("fault condition key must be a string")
        if not isinstance(requires_maintenance, bool):
            raise ValueError("requires_maintenance must be a bool")
        if fault_severity in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY):
            if not isinstance(machine_id, str) or not machine_id.strip():
                raise ValueError("critical and emergency faults require a machine")
            if self.controller is None:
                raise RuntimeError("machine fault handling requires a production engine")
        if machine_id is not None and (
            not isinstance(machine_id, str) or not machine_id.strip()
        ):
            raise ValueError("machine ID must not be blank")
        if machine_id is not None:
            with self.database.read_connection() as connection:
                machine = connection.execute(
                    "SELECT 1 FROM machines WHERE machine_id = ?", (machine_id,)
                ).fetchone()
            if machine is None:
                raise ValueError(f"unknown machine: {machine_id}")

        normalized_condition = _normalize_condition(condition_key or code or description)
        if not normalized_condition:
            raise ValueError("fault condition key must not be empty")

        now = _utc_datetime(self._clock())
        close_information = (
            self.auto_close_information
            if auto_close_information is None
            else auto_close_information
        )
        if not isinstance(close_information, bool):
            raise ValueError("auto_close_information must be a bool")
        affected_work = self._affected_work(
            machine_id, affected_components=affected_components
        )

        fault_id: str
        with self.database.transaction() as connection:
            existing = connection.execute(
                """
                SELECT * FROM fault_records
                WHERE machine_id IS ? AND condition_key = ? AND (
                    resolved_at IS NULL OR (
                        severity IN (?, ?) AND recovery_completed_at IS NULL
                    )
                )
                ORDER BY timestamp, fault_id LIMIT 1
                """,
                (
                    machine_id,
                    normalized_condition,
                    FaultSeverity.CRITICAL.value,
                    FaultSeverity.EMERGENCY.value,
                ),
            ).fetchone()
            if existing is not None:
                previous_severity = FaultSeverity(existing["severity"])
                if requires_maintenance and not bool(existing["requires_maintenance"]):
                    connection.execute(
                        "UPDATE fault_records SET requires_maintenance = 1 "
                        "WHERE fault_id = ?",
                        (existing["fault_id"],),
                    )
                    self._append_history(
                        connection,
                        existing["fault_id"],
                        "maintenance_required",
                        "system",
                        now,
                        {"reason": normalized_condition},
                    )
                    self._append_event(
                        connection,
                        "fault.maintenance_classified",
                        now,
                        {
                            "fault_id": existing["fault_id"],
                            "machine_id": machine_id,
                            "severity": previous_severity.value,
                            "requires_maintenance": True,
                        },
                    )
                if _severity_rank(fault_severity) <= _severity_rank(previous_severity):
                    return self._record_from_row(
                        self._get_row(connection, existing["fault_id"])
                    )
                previous_work = json.loads(existing["affected_work_json"])
                merged_work: list[Mapping[str, object]] = []
                seen_work: set[str] = set()
                for item in (*previous_work, *affected_work):
                    key = json.dumps(item, sort_keys=True, separators=(",", ":"))
                    if key not in seen_work:
                        seen_work.add(key)
                        merged_work.append(item)
                fault_id = existing["fault_id"]
                connection.execute(
                    """
                    UPDATE fault_records SET severity = ?, description = ?, code = ?,
                        affected_work_json = ?, requires_maintenance = ?
                    WHERE fault_id = ?
                    """,
                    (
                        fault_severity.value,
                        description.strip(),
                        code.strip() or existing["code"],
                        json.dumps(
                            merged_work, separators=(",", ":"), allow_nan=False
                        ),
                        int(
                            requires_maintenance
                            or bool(existing["requires_maintenance"])
                        ),
                        fault_id,
                    ),
                )
                self._append_history(
                    connection,
                    fault_id,
                    "severity_escalated",
                    "system",
                    now,
                    {
                        "previous_severity": previous_severity.value,
                        "severity": fault_severity.value,
                        "description": description.strip(),
                        "requires_maintenance": (
                            requires_maintenance
                            or bool(existing["requires_maintenance"])
                        ),
                    },
                )
                self._append_event(
                    connection,
                    "fault.severity_escalated",
                    now,
                    {
                        "fault_id": fault_id,
                        "previous_severity": previous_severity.value,
                        "severity": fault_severity.value,
                        "machine_id": machine_id,
                        "requires_maintenance": (
                            requires_maintenance
                            or bool(existing["requires_maintenance"])
                        ),
                    },
                )
            else:
                fault = Fault(
                    severity=fault_severity,
                    description=description.strip(),
                    code=code.strip(),
                    machine_id=machine_id,
                    timestamp=now,
                    requires_maintenance=requires_maintenance,
                )
                auto_closed = (
                    fault_severity is FaultSeverity.INFORMATION and close_information
                )
                fault_id = fault.fault_id
                connection.execute(
                    """
                    INSERT INTO fault_records
                        (fault_id, severity, description, code, machine_id, timestamp,
                         requires_maintenance, condition_key, notification_closed_at,
                         resolved_by, resolved_at,
                         resolution_notes, resolution_disposition, affected_work_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fault.fault_id,
                        fault.severity.value,
                        fault.description,
                        fault.code,
                        fault.machine_id,
                        now.isoformat(),
                        int(requires_maintenance),
                        normalized_condition,
                        now.isoformat() if auto_closed else None,
                        "system" if auto_closed else None,
                        now.isoformat() if auto_closed else None,
                        "Information notification automatically closed"
                        if auto_closed
                        else "",
                        "",
                        json.dumps(affected_work, separators=(",", ":"), allow_nan=False),
                    ),
                )
                self._append_history(
                    connection,
                    fault.fault_id,
                    "reported",
                    "system",
                    now,
                    {
                        "severity": fault.severity.value,
                        "machine_id": machine_id,
                        "condition_key": normalized_condition,
                        "description": fault.description,
                        "requires_maintenance": requires_maintenance,
                    },
                )
                if auto_closed:
                    self._append_history(
                        connection,
                        fault.fault_id,
                        "notification_auto_closed",
                        "system",
                        now,
                        {},
                    )
                    self._append_event(
                        connection,
                        "fault.notification_auto_closed",
                        now,
                        {"fault_id": fault.fault_id, "machine_id": machine_id},
                    )
                else:
                    self._append_event(
                        connection,
                        "fault.reported",
                        now,
                        {
                            "fault_id": fault.fault_id,
                            "severity": fault.severity.value,
                            "machine_id": machine_id,
                            "condition_key": normalized_condition,
                            "requires_maintenance": requires_maintenance,
                        },
                    )

        record = self.get_fault(fault_id)
        if record is None:
            raise RuntimeError(f"fault {fault_id} was not persisted")
        if record.severity is FaultSeverity.CRITICAL:
            assert machine_id is not None and self.controller is not None
            self.controller.apply_critical_fault(
                machine_id, record.fault_id, record.description
            )
        elif record.severity is FaultSeverity.EMERGENCY:
            assert machine_id is not None and self.controller is not None
            self.controller.apply_emergency_fault(
                machine_id, record.fault_id, record.description, affected_work
            )
        return record

    def get_fault(self, fault_id: str) -> Optional[FaultRecord]:
        """Retrieve one persisted fault record."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM fault_records WHERE fault_id = ?", (fault_id,)
            ).fetchone()
        return None if row is None else self._record_from_row(row)

    def list_faults(self, *, active_only: bool = False) -> tuple[FaultRecord, ...]:
        """Return persisted fault records in timestamp order."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM fault_records ORDER BY timestamp, fault_id"
            ).fetchall()
        records = tuple(self._record_from_row(row) for row in rows)
        return tuple(record for record in records if record.active) if active_only else records

    def acknowledge_fault(self, fault_id: str, actor_id: str) -> FaultRecord:
        """Record operator acknowledgement without resolving the fault."""

        actor = self._actor(actor_id)
        now = _utc_datetime(self._clock())
        with self.database.transaction() as connection:
            row = self._get_row(connection, fault_id)
            if row["acknowledged_at"] is not None:
                return self._record_from_row(row)
            if row["resolved_at"] is not None:
                raise ValueError("a resolved fault cannot be acknowledged")
            connection.execute(
                "UPDATE fault_records SET acknowledged_by = ?, acknowledged_at = ? "
                "WHERE fault_id = ?",
                (actor, now.isoformat(), fault_id),
            )
            self._append_history(connection, fault_id, "acknowledged", actor, now, {})
            self._append_event(
                connection,
                "fault.acknowledged",
                now,
                {"fault_id": fault_id, "actor_id": actor},
            )
        record = self.get_fault(fault_id)
        if record is None:
            raise RuntimeError(f"fault {fault_id} disappeared after acknowledgement")
        return record

    def close_notification(self, fault_id: str, actor_id: str) -> FaultRecord:
        """Close a notification without clearing unresolved machine-critical faults."""

        actor = self._actor(actor_id)
        now = _utc_datetime(self._clock())
        with self.database.transaction() as connection:
            row = self._get_row(connection, fault_id)
            severity = FaultSeverity(row["severity"])
            if severity in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY):
                if row["resolved_at"] is None or (
                    row["recovery_completed_at"] is None
                ):
                    raise PermissionError(
                        "critical and emergency notifications stay open until recovery"
                    )
            elif severity is FaultSeverity.WARNING and row["resolved_at"] is None:
                raise ValueError("warning faults remain active until resolved")
            if row["notification_closed_at"] is not None:
                return self._record_from_row(row)

            if row["resolved_at"] is None:
                connection.execute(
                    """
                    UPDATE fault_records SET notification_closed_at = ?,
                        resolved_by = ?, resolved_at = ?,
                        resolution_notes = 'Information notification closed'
                    WHERE fault_id = ?
                    """,
                    (now.isoformat(), actor, now.isoformat(), fault_id),
                )
                self._append_history(
                    connection,
                    fault_id,
                    "notification_closed_and_resolved",
                    actor,
                    now,
                    {},
                )
            else:
                connection.execute(
                    "UPDATE fault_records SET notification_closed_at = ? "
                    "WHERE fault_id = ?",
                    (now.isoformat(), fault_id),
                )
                self._append_history(
                    connection, fault_id, "notification_closed", actor, now, {}
                )
            self._append_event(
                connection,
                "fault.notification_closed",
                now,
                {"fault_id": fault_id, "actor_id": actor},
            )
        record = self.get_fault(fault_id)
        if record is None:
            raise RuntimeError(f"fault {fault_id} disappeared after closure")
        return record

    def resolve_fault(
        self,
        fault_id: str,
        actor_id: str,
        *,
        inspection_notes: str = "",
        disposition: str = "",
    ) -> FaultRecord:
        """Resolve a fault; critical and emergency resolution is admin-authorized."""

        actor = self._actor(actor_id)
        notes = inspection_notes.strip()
        disposition = disposition.strip()
        now = _utc_datetime(self._clock())
        with self.database.transaction() as connection:
            row = self._get_row(connection, fault_id)
            severity = FaultSeverity(row["severity"])
            if row["resolved_at"] is not None:
                raise ValueError("fault is already resolved")
            if severity in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY):
                permission = f"fault.resolve.{severity.name.casefold()}"
                if not self._authorize(actor, permission):
                    raise PermissionError(
                        f"administrator authorization is required to resolve {severity.value.lower()} faults"
                    )
                if not notes:
                    raise ValueError("administrator resolution requires inspection notes")
            if severity is FaultSeverity.EMERGENCY:
                if not disposition:
                    raise ValueError("emergency inspection requires a disposition")
                disposition = disposition.casefold()
                if disposition not in ("resume", "quarantine"):
                    raise ValueError(
                        "emergency disposition must be 'resume' or 'quarantine'"
                    )
                connection.execute(
                    """
                    UPDATE machine_interruption_records
                    SET resolved_at = ?, disposition = ?, inspection_notes = ?
                    WHERE fault_id = ? AND resolved_at IS NULL
                    """,
                    (now.isoformat(), disposition, notes, fault_id),
                )

            connection.execute(
                """
                UPDATE fault_records SET resolved_by = ?, resolved_at = ?,
                    resolution_notes = ?, resolution_disposition = ?
                WHERE fault_id = ?
                """,
                (
                    actor,
                    now.isoformat(),
                    notes or disposition,
                    disposition,
                    fault_id,
                ),
            )
            self._append_history(
                connection,
                fault_id,
                "resolved",
                actor,
                now,
                {"inspection_notes": notes, "disposition": disposition},
            )
            self._append_event(
                connection,
                "fault.resolved",
                now,
                {
                    "fault_id": fault_id,
                    "severity": severity.value,
                    "actor_id": actor,
                    "disposition": disposition,
                },
            )
        record = self.get_fault(fault_id)
        if record is None:
            raise RuntimeError(f"fault {fault_id} disappeared after resolution")
        return record

    def resume_after_resolution(self, fault_id: str, actor_id: str) -> FaultRecord:
        """Perform the required operator restart after critical/emergency resolution."""

        actor = self._actor(actor_id)
        record = self.get_fault(fault_id)
        if record is None:
            raise ValueError(f"unknown fault: {fault_id}")
        if record.severity not in (FaultSeverity.CRITICAL, FaultSeverity.EMERGENCY):
            raise ValueError("operator recovery is only required for critical/emergency faults")
        if record.resolved_at is None:
            raise ValueError("fault must be administrator-resolved before recovery")
        if record.recovery_completed_at is not None:
            raise ValueError("fault recovery has already been completed")
        if self.controller is None or record.machine_id is None:
            raise RuntimeError("machine recovery requires a production engine")

        self.controller.resume_after_fault(
            record.machine_id,
            record.fault_id,
            record.severity,
            record.resolution_disposition,
        )
        now = _utc_datetime(self._clock())
        with self.database.transaction() as connection:
            self._get_row(connection, fault_id)
            connection.execute(
                "UPDATE fault_records SET recovery_completed_at = ? WHERE fault_id = ?",
                (now.isoformat(), fault_id),
            )
            self._append_history(
                connection, fault_id, "operator_restarted", actor, now, {}
            )
            self._append_event(
                connection,
                "fault.machine_restarted",
                now,
                {"fault_id": fault_id, "machine_id": record.machine_id, "actor_id": actor},
            )
        updated = self.get_fault(fault_id)
        if updated is None:
            raise RuntimeError(f"fault {fault_id} disappeared after recovery")
        return updated

    def list_history(self, fault_id: str) -> tuple[FaultHistoryEntry, ...]:
        """Return every action for one fault in recorded order."""

        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM fault_action_history
                WHERE fault_id = ? ORDER BY occurred_at, rowid
                """,
                (fault_id,),
            ).fetchall()
        return tuple(
            FaultHistoryEntry(
                history_id=row["history_id"],
                fault_id=row["fault_id"],
                action=row["action"],
                actor_id=row["actor_id"],
                occurred_at=_required_timestamp(row["occurred_at"], "history"),
                details=json.loads(row["details_json"]),
            )
            for row in rows
        )

    def _affected_work(
        self,
        machine_id: Optional[str],
        *,
        affected_components: Iterable[object],
    ) -> tuple[Mapping[str, object], ...]:
        work: list[Mapping[str, object]] = []
        if machine_id is not None and self.controller is not None:
            work.extend(self.controller.fault_affected_work(machine_id))
        for component in affected_components:
            value = getattr(component, "value", component)
            if not isinstance(value, str) or not value.strip():
                raise ValueError("affected component identifiers must be non-empty strings")
            work.append({"component": value.strip()})
        try:
            json.dumps(work, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError("affected work must be JSON serializable") from error
        return tuple(work)

    @staticmethod
    def _actor(actor_id: str) -> str:
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("actor ID must not be empty")
        return actor_id.strip()

    @staticmethod
    def _get_row(connection: sqlite3.Connection, fault_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM fault_records WHERE fault_id = ?", (fault_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"unknown fault: {fault_id}")
        return row

    @staticmethod
    def _append_history(
        connection: sqlite3.Connection,
        fault_id: str,
        action: str,
        actor_id: str,
        occurred_at: datetime,
        details: Mapping[str, object],
    ) -> None:
        connection.execute(
            """
            INSERT INTO fault_action_history
                (history_id, fault_id, action, actor_id, occurred_at, details_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                fault_id,
                action,
                actor_id,
                occurred_at.isoformat(),
                json.dumps(dict(details), separators=(",", ":"), allow_nan=False),
            ),
        )

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        event_type: str,
        occurred_at: datetime,
        details: Mapping[str, object],
    ) -> None:
        connection.execute(
            """
            INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                occurred_at.isoformat(),
                event_type,
                json.dumps(dict(details), separators=(",", ":"), allow_nan=False),
            ),
        )

    @staticmethod
    def _record_from_row(row: sqlite3.Row) -> FaultRecord:
        return FaultRecord(
            fault_id=row["fault_id"],
            severity=FaultSeverity(row["severity"]),
            description=row["description"],
            code=row["code"],
            machine_id=row["machine_id"],
            timestamp=_required_timestamp(row["timestamp"], "created"),
            condition_key=row["condition_key"],
            acknowledged_by=row["acknowledged_by"],
            acknowledged_at=_timestamp(row["acknowledged_at"]),
            notification_closed_at=_timestamp(row["notification_closed_at"]),
            resolved_by=row["resolved_by"],
            resolved_at=_timestamp(row["resolved_at"]),
            resolution_notes=row["resolution_notes"],
            resolution_disposition=row["resolution_disposition"],
            affected_work=tuple(json.loads(row["affected_work_json"])),
            recovery_completed_at=_timestamp(row["recovery_completed_at"]),
            requires_maintenance=bool(row["requires_maintenance"]),
        )
