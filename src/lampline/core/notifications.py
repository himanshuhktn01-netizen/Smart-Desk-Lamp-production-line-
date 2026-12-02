"""Shared factory notification service backed by persisted SQLite events."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional
from uuid import uuid4

from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


class NotificationSeverity(str, Enum):
    INFO = "INFO"
    SUCCESS = "SUCCESS"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class FactoryNotification:
    """One persisted, deduplicated notification shown in both HMIs."""

    notification_id: str
    dedup_key: str
    timestamp: datetime
    event_type: str
    severity: NotificationSeverity
    message: str
    machine_id: Optional[str] = None
    order_id: Optional[str] = None
    component_id: Optional[str] = None
    acknowledged: bool = False


def _format_event(
    event_type: str,
    details: Mapping[str, Any],
) -> Optional[tuple[NotificationSeverity, str, Optional[str], Optional[str], Optional[str]]]:
    """Map a persisted factory_events row to a user-facing notification."""

    machine_id = (
        str(details["machine_id"]) if details.get("machine_id") is not None else None
    )
    order_id = (
        str(details.get("customer_order_id") or details.get("work_order_id") or details.get("order_id"))
        if (
            details.get("customer_order_id") is not None
            or details.get("work_order_id") is not None
            or details.get("order_id") is not None
        )
        else None
    )
    component_id = (
        str(details.get("batch_id") or details.get("lamp_id") or details.get("component_id"))
        if (
            details.get("batch_id") is not None
            or details.get("lamp_id") is not None
            or details.get("component_id") is not None
        )
        else None
    )

    if event_type == "mes.demo_order_created":
        if details.get("run_order_number") is not None:
            message = (
                f"Demo run order {details.get('run_order_number')}/10 "
                f"({details.get('customer_order_id', '')}) created."
            )
        else:
            message = f"Demo customer order {details.get('customer_order_id', '')} created."
        return (
            NotificationSeverity.INFO,
            message,
            None,
            str(details.get("customer_order_id", "")) or order_id,
            None,
        )
    if event_type == "mes.next_demo_order_created":
        return (
            NotificationSeverity.INFO,
            f"Demo run order {details.get('run_order_number', '')}/10 "
            f"({details.get('customer_order_id', '')}) created automatically.",
            None,
            str(details.get("customer_order_id", "")) or order_id,
            None,
        )
    if event_type in {"mes.demo_run_started", "mes.next_demo_run_started"}:
        profile = str(details.get("profile", "")).replace("_", " ").title()
        action = "New" if event_type == "mes.next_demo_run_started" else "Automatic"
        return (
            NotificationSeverity.INFO,
            f"{action} {profile} demo run {details.get('run_id', '')} started "
            f"(0/10 orders).",
            None,
            str(details.get("run_id", "")) or None,
            None,
        )
    if event_type == "mes.demo_run_limit_reached":
        return (
            NotificationSeverity.INFO,
            f"Demo run {details.get('run_id', '')} reached its 10/10 order limit; "
            "remaining production will finish before the line stops.",
            None,
            str(details.get("run_id", "")) or None,
            None,
        )
    if event_type == "mes.demo_run_completed":
        return (
            NotificationSeverity.SUCCESS,
            f"Demo run {details.get('run_id', '')} completed: 10/10 orders and "
            f"{details.get('packaged_quantity', 0)} lamps packaged.",
            None,
            str(details.get("run_id", "")) or None,
            None,
        )
    if event_type == "mes.demo_run_stopped":
        return (
            NotificationSeverity.WARNING,
            f"Demo run {details.get('run_id', '')} stopped after "
            f"{details.get('completed_order_count', 0)}/"
            f"{details.get('generated_order_count', 0)} generated orders completed.",
            None,
            str(details.get("run_id", "")) or None,
            None,
        )
    if event_type == "mes.work_order_created":
        return (
            NotificationSeverity.INFO,
            f"Work order {details.get('work_order_id', '')} ({details.get('variant', '')}) created.",
            None,
            str(details.get("work_order_id", "")) or order_id,
            None,
        )
    if event_type == "production.started":
        return (
            NotificationSeverity.SUCCESS,
            "Production line started.",
            None,
            None,
            None,
        )
    if event_type == "inventory.initially_loaded":
        return (
            NotificationSeverity.INFO,
            "Initial simulation raw materials and purchased components loaded.",
            None,
            None,
            None,
        )
    if event_type == "inventory.raw_material_replenished":
        return (
            NotificationSeverity.INFO,
            f"Raw material '{details.get('material_name', '')}' replenished (+{details.get('added_quantity', 0):g} {details.get('unit', '')}).",
            None,
            None,
            str(details.get("material_name", "")) or None,
        )
    if event_type == "inventory.purchased_component_replenished":
        return (
            NotificationSeverity.INFO,
            f"Purchased component '{details.get('material_name', '')}' replenished (+{details.get('added_quantity', 0):g} {details.get('unit', '')}).",
            None,
            None,
            str(details.get("material_name", "")) or None,
        )
    if event_type == "production.component_manufactured":
        return (
            NotificationSeverity.INFO,
            f"Component {details.get('component_type', '')} manufactured on {machine_id or ''}.",
            machine_id,
            order_id,
            component_id,
        )
    if event_type == "quality.component_inspected":
        outcome = str(details.get("outcome", ""))
        if outcome == "PASS":
            return (
                NotificationSeverity.SUCCESS,
                f"QC passed for {details.get('component_type', 'component')} ({component_id or ''}).",
                machine_id,
                order_id,
                component_id,
            )
        return (
            NotificationSeverity.WARNING,
            f"QC {outcome} for {details.get('component_type', 'component')} ({component_id or ''}).",
            machine_id,
            order_id,
            component_id,
        )
    if event_type == "inventory.component_deposited":
        return (
            NotificationSeverity.INFO,
            f"Approved {details.get('component_type', 'component')} added to BIN ({details.get('bin_quantity', '?')}/{details.get('bin_capacity', '?')}).",
            machine_id,
            order_id,
            component_id,
        )
    if event_type == "inventory.bin_full":
        return (
            NotificationSeverity.WARNING,
            f"Approved BIN for {details.get('component_type', 'component')} is full.",
            machine_id,
            order_id,
            component_id,
        )
    if event_type == "inventory.component_consumed":
        return (
            NotificationSeverity.INFO,
            f"Components consumed from approved BINs for lamp {details.get('lamp_id', '')}.",
            machine_id or "M05",
            order_id,
            component_id,
        )
    if event_type == "machine.blocked":
        return (
            NotificationSeverity.WARNING,
            f"Machine {machine_id or ''} blocked: {details.get('reason', 'downstream or material wait')}.",
            machine_id,
            order_id,
            component_id,
        )
    if event_type == "machine.resumed":
        return (
            NotificationSeverity.INFO,
            f"Machine {machine_id or ''} resumed.",
            machine_id,
            order_id,
            component_id,
        )
    if event_type == "production.resumed":
        return (
            NotificationSeverity.INFO,
            f"Production resumed{f' on {machine_id}' if machine_id else ''}.",
            machine_id,
            None,
            None,
        )
    if event_type == "quality.final_test_recorded":
        outcome = str(details.get("outcome", ""))
        if outcome == "PASS":
            return (
                NotificationSeverity.SUCCESS,
                f"Final testing passed for lamp {details.get('lamp_id', '')}.",
                "M06",
                order_id,
                component_id,
            )
        return (
            NotificationSeverity.WARNING,
            f"Final testing {outcome} for lamp {details.get('lamp_id', '')}.",
            "M06",
            order_id,
            component_id,
        )
    if event_type == "production.packaging_completed":
        return (
            NotificationSeverity.SUCCESS,
            f"Lamp {details.get('lamp_id', '')} packaged ({details.get('package_id', '')}).",
            "M07",
            order_id,
            component_id,
        )
    if event_type == "mes.customer_order_completed":
        return (
            NotificationSeverity.SUCCESS,
            f"Customer order {details.get('customer_order_id', '')} completed.",
            None,
            str(details.get("customer_order_id", "")) or order_id,
            None,
        )
    return None


class FactoryNotificationService:
    """Persist, deduplicate, and serve notifications from SQLite factory events."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def sync_from_events(self) -> int:
        """Convert persisted factory_events into deduplicated notifications."""

        with self.database.read_connection() as connection:
            events = connection.execute(
                """
                SELECT event_id, timestamp, event_type, details_json
                FROM factory_events
                WHERE NOT EXISTS (
                    SELECT 1 FROM factory_notifications
                    WHERE dedup_key = 'event:' || factory_events.event_id
                )
                ORDER BY timestamp ASC, event_id ASC
                """
            ).fetchall()

        if not events:
            return 0

        now_iso = datetime.now(timezone.utc).isoformat()
        inserted = 0
        with self.database.transaction() as connection:
            for row in events:
                event_id = row["event_id"]
                event_type = row["event_type"]
                details = json.loads(row["details_json"])
                formatted = _format_event(event_type, details)
                if formatted is None:
                    continue
                severity, message, machine_id, order_id, component_id = formatted
                dedup_key = f"event:{event_id}"
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO factory_notifications
                        (notification_id, dedup_key, timestamp, event_type,
                         severity, message, machine_id, order_id, component_id,
                         acknowledged, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        str(uuid4()),
                        dedup_key,
                        row["timestamp"],
                        event_type,
                        severity.value,
                        message,
                        machine_id,
                        order_id,
                        component_id,
                        now_iso,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def publish(
        self,
        *,
        dedup_key: str,
        event_type: str,
        severity: NotificationSeverity,
        message: str,
        timestamp: Optional[datetime] = None,
        machine_id: Optional[str] = None,
        order_id: Optional[str] = None,
        component_id: Optional[str] = None,
    ) -> bool:
        """Persist one notification idempotently using dedup_key."""

        ts = (timestamp or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO factory_notifications
                    (notification_id, dedup_key, timestamp, event_type,
                     severity, message, machine_id, order_id, component_id,
                     acknowledged, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    str(uuid4()),
                    dedup_key,
                    ts,
                    event_type,
                    severity.value,
                    message,
                    machine_id,
                    order_id,
                    component_id,
                    now_iso,
                ),
            )
            return cursor.rowcount > 0

    def list_notifications(
        self,
        *,
        limit: int = 100,
        unacknowledged_only: bool = False,
    ) -> tuple[FactoryNotification, ...]:
        """Return recent notifications ordered newest-first."""

        self.sync_from_events()
        where = "WHERE acknowledged = 0" if unacknowledged_only else ""
        with self.database.read_connection() as connection:
            rows = connection.execute(
                f"""
                SELECT notification_id, dedup_key, timestamp, event_type,
                       severity, message, machine_id, order_id, component_id,
                       acknowledged
                FROM factory_notifications
                {where}
                ORDER BY sequence DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return tuple(
            FactoryNotification(
                notification_id=row["notification_id"],
                dedup_key=row["dedup_key"],
                timestamp=datetime.fromisoformat(row["timestamp"]),
                event_type=row["event_type"],
                severity=NotificationSeverity(row["severity"]),
                message=row["message"],
                machine_id=row["machine_id"],
                order_id=row["order_id"],
                component_id=row["component_id"],
                acknowledged=bool(row["acknowledged"]),
            )
            for row in rows
        )

    def acknowledge_all(self) -> int:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE factory_notifications SET acknowledged = 1 WHERE acknowledged = 0"
            )
            return cursor.rowcount
