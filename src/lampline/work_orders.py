"""MES work-order operations separated from main production control."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Mapping, Optional, TYPE_CHECKING
from uuid import uuid4

from lampline.core.models import ComponentType, LampVariant
from lampline.production.final_testing import FinalTestRecord
from lampline.production.quality import QualityInspection
from lampline.production.rework import ReworkRecord, ScrapRecord
from lampline.storage.database import Database

if TYPE_CHECKING:
    from lampline.core.engine import ProductionEngine


class WorkOrderStatus(str, Enum):
    DRAFT = "Draft"
    QUEUED = "Queued"
    IN_PROGRESS = "In Progress"
    COMPLETED = "Completed"
    ON_HOLD = "On Hold"
    CANCELLED = "Cancelled"


def _aware(value: datetime, name: str = "timestamp") -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _complete_customer_order_if_ready(
    connection, customer_order_id: str, completed_at: str
) -> bool:
    order = connection.execute(
        "SELECT status FROM mes_customer_orders WHERE customer_order_id = ?",
        (customer_order_id,),
    ).fetchone()
    if order is None or order["status"] != "CONFIRMED":
        return False
    counts = connection.execute(
        """
        SELECT COUNT(*) AS work_order_count,
               SUM(CASE WHEN actual_completed_quantity < ordered_quantity
                   THEN 1 ELSE 0 END) AS incomplete_count
        FROM mes_work_orders WHERE customer_order_id = ?
        """,
        (customer_order_id,),
    ).fetchone()
    if not counts["work_order_count"] or counts["incomplete_count"]:
        return False
    changed = connection.execute(
        """
        UPDATE mes_customer_orders
        SET status = 'COMPLETED', completion_at = ?
        WHERE customer_order_id = ? AND status = 'CONFIRMED'
        """,
        (completed_at, customer_order_id),
    )
    if changed.rowcount:
        connection.execute(
            """
            INSERT INTO mes_customer_order_status_history
                (history_id, customer_order_id, from_status, to_status,
                 changed_at, details_json)
            VALUES (?, ?, 'CONFIRMED', 'COMPLETED', ?, ?)
            """,
            (
                str(uuid4()),
                customer_order_id,
                completed_at,
                json.dumps({"source": "packaged_work_orders"}),
            ),
        )
        connection.execute(
            """
            INSERT OR IGNORE INTO mes_next_order_workflows
                (completed_customer_order_id, prompted_at)
            VALUES (?, ?)
            """,
            (customer_order_id, completed_at),
        )
        return True
    return False


def _complete_work_order_if_ready(
    connection,
    work_order_id: str,
    completed_at: str,
    *,
    details: Optional[Mapping[str, object]] = None,
) -> bool:
    row = connection.execute(
        """
        SELECT work.customer_order_id, work.status, work.ordered_quantity,
               work.actual_completed_quantity
        FROM mes_work_orders AS work WHERE work.work_order_id = ?
        """,
        (work_order_id,),
    ).fetchone()
    if row is None:
        raise ValueError("unknown work order")
    if row["status"] == "COMPLETED":
        return False
    if (
        row["status"] not in ("QUEUED", "IN_PROGRESS", "ON_HOLD")
        or row["actual_completed_quantity"] < row["ordered_quantity"]
    ):
        return False
    changed = connection.execute(
        """
        UPDATE mes_work_orders
        SET status = 'COMPLETED', completion_at = COALESCE(completion_at, ?)
        WHERE work_order_id = ? AND status != 'COMPLETED'
        """,
        (completed_at, work_order_id),
    )
    if not changed.rowcount:
        return False
    connection.execute(
        """
        UPDATE mes_work_order_tracking
        SET current_stage = 'Completed', last_update_at = ?,
            completion_at = COALESCE(completion_at, ?)
        WHERE work_order_id = ?
        """,
        (completed_at, completed_at, work_order_id),
    )
    connection.execute(
        """
        UPDATE mes_production_queue SET status = 'COMPLETED'
        WHERE work_order_id = ? AND status != 'COMPLETED'
        """,
        (work_order_id,),
    )
    connection.execute(
        """
        INSERT INTO mes_work_order_status_history
            (history_id, work_order_id, from_status, to_status, stage,
             changed_at, details_json)
        VALUES (?, ?, ?, 'COMPLETED', 'Completed', ?, ?)
        """,
        (
            str(uuid4()),
            work_order_id,
            row["status"],
            completed_at,
            json.dumps(details or {"source": "packaging_records"}),
        ),
    )
    _complete_customer_order_if_ready(
        connection, row["customer_order_id"], completed_at
    )
    return True


@dataclass(frozen=True)
class WorkOrder:
    work_order_id: str
    customer_order_id: str
    variant: LampVariant
    ordered_quantity: int
    planned_quantity: int
    actual_completed_quantity: int
    created_at: datetime
    start_at: Optional[datetime]
    completion_at: Optional[datetime]
    status: WorkOrderStatus
    engine_order_ids: tuple[str, ...]


@dataclass(frozen=True)
class WorkOrderTracking:
    work_order_id: str
    customer_order_id: str
    engine_order_ids: tuple[str, ...]
    variant: LampVariant
    ordered_quantity: int
    planned_quantity: int
    actual_completed_quantity: int
    remaining_quantity: int
    current_stage: str
    production_start_at: Optional[datetime]
    last_update_at: datetime
    completion_at: Optional[datetime]
    rejected_quantity: int
    reworked_quantity: int
    scrapped_quantity: int
    status: WorkOrderStatus


@dataclass(frozen=True)
class ProductGenealogy:
    lamp_id: str
    customer_order_id: str
    work_order_id: str
    engine_order_id: str
    variant: LampVariant
    component_batch_ids: Mapping[ComponentType, str]
    assembly_record_id: str
    final_test_record_id: str
    packaging_record_id: str
    recorded_at: datetime
    quality_history: tuple[QualityInspection, ...]
    rework_history: tuple[ReworkRecord, ...]
    scrap_history: tuple[ScrapRecord, ...]
    final_test_history: tuple[FinalTestRecord, ...]
    component_history: tuple[ComponentTraceability, ...]


@dataclass(frozen=True)
class ComponentTraceability:
    engine_order_id: str
    component_batch_id: str
    component_type: ComponentType
    quality_history: tuple[QualityInspection, ...]
    rework_history: tuple[ReworkRecord, ...]
    scrap_record: Optional[ScrapRecord]


class WorkOrderManager:
    """Create and transition work orders; it never changes customer quantities."""

    def __init__(self, database: Database, clock=lambda: datetime.now(timezone.utc)):
        self.database = database
        self._clock = clock

    def generate_from_customer_order(
        self, customer_order_id: str, *, now: Optional[datetime] = None
    ) -> tuple[WorkOrder, ...]:
        timestamp = _aware(now or self._clock())
        with self.database.transaction() as connection:
            order = connection.execute(
                "SELECT status FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
            if order is None:
                raise ValueError("unknown customer order")
            if order["status"] != "CONFIRMED":
                raise ValueError("work orders require a confirmed customer order")
            lines = connection.execute(
                """
                SELECT line_number, variant, ordered_quantity
                FROM mes_customer_order_lines
                WHERE customer_order_id = ? ORDER BY line_number
                """,
                (customer_order_id,),
            ).fetchall()
            if not lines:
                raise ValueError("customer order has no order lines")

            work_orders: list[tuple[str, LampVariant, int]] = []
            for line in lines:
                existing = connection.execute(
                    """
                    SELECT work_order_id FROM mes_work_orders
                    WHERE customer_order_id = ? AND variant = ?
                    """,
                    (customer_order_id, line["variant"]),
                ).fetchone()
                if existing is not None:
                    work_orders.append(
                        (
                            existing["work_order_id"],
                            LampVariant(line["variant"]),
                            int(line["ordered_quantity"]),
                        )
                    )
                    continue
                work_order_id = str(uuid4())
                quantity = int(line["ordered_quantity"])
                connection.execute(
                    """
                    INSERT INTO mes_work_orders
                        (work_order_id, customer_order_id, variant, ordered_quantity,
                         planned_quantity, actual_completed_quantity, created_at,
                         start_at, completion_at, status, engine_order_ids_json)
                    VALUES (?, ?, ?, ?, ?, 0, ?, NULL, NULL, 'DRAFT', '[]')
                    """,
                    (
                        work_order_id,
                        customer_order_id,
                        line["variant"],
                        quantity,
                        quantity,
                        timestamp.isoformat(),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO mes_work_order_tracking
                        (work_order_id, customer_order_id, last_update_at)
                    VALUES (?, ?, ?)
                    """,
                    (work_order_id, customer_order_id, timestamp.isoformat()),
                )
                connection.execute(
                    """
                    INSERT INTO mes_work_order_status_history
                        (history_id, work_order_id, from_status, to_status, stage,
                         changed_at, details_json)
                    VALUES (?, ?, '', 'DRAFT', 'Draft', ?, '{}')
                    """,
                    (str(uuid4()), work_order_id, timestamp.isoformat()),
                )
                work_orders.append((work_order_id, LampVariant(line["variant"]), quantity))
        return tuple(self.get_work_order(item[0]) for item in work_orders)

    def set_planned_quantity(
        self, work_order_id: str, planned_quantity: int
    ) -> WorkOrder:
        if (
            isinstance(planned_quantity, bool)
            or not isinstance(planned_quantity, int)
            or planned_quantity < 0
        ):
            raise ValueError("planned quantity must be a non-negative integer")
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status, ordered_quantity, engine_order_ids_json "
                "FROM mes_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown work order")
            released_quantity = len(json.loads(row["engine_order_ids_json"]))
            tracking = connection.execute(
                "SELECT current_stage FROM mes_work_order_tracking "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if tracking["current_stage"] == "Release pending":
                raise ValueError("planned quantity cannot change during production release")
            if row["status"] not in ("DRAFT", "QUEUED", "ON_HOLD", "IN_PROGRESS"):
                raise ValueError("planned quantity cannot change for a completed work order")
            if planned_quantity > row["ordered_quantity"]:
                raise ValueError("planned quantity cannot exceed the customer order quantity")
            if planned_quantity < released_quantity:
                raise ValueError("planned quantity cannot be below the quantity already released")
            connection.execute(
                "UPDATE mes_work_orders SET planned_quantity = ? WHERE work_order_id = ?",
                (planned_quantity, work_order_id),
            )
            connection.execute(
                "UPDATE mes_work_order_tracking SET last_update_at = ? "
                "WHERE work_order_id = ?",
                (_aware(self._clock()).isoformat(), work_order_id),
            )
        return self.get_work_order(work_order_id)

    def transition(
        self,
        work_order_id: str,
        status: WorkOrderStatus | str,
        *,
        timestamp: Optional[datetime] = None,
    ) -> WorkOrder:
        try:
            target = status if isinstance(status, WorkOrderStatus) else WorkOrderStatus(status)
        except ValueError as error:
            raise ValueError(f"unknown work order status: {status}") from error
        now = _aware(timestamp or self._clock())
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT status, customer_order_id FROM mes_work_orders "
                "WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if row is None:
                raise ValueError("unknown work order")
            current = WorkOrderStatus(row["status"].replace("_", " ").title())
            if target is WorkOrderStatus.COMPLETED:
                production = connection.execute(
                    "SELECT ordered_quantity, actual_completed_quantity "
                    "FROM mes_work_orders WHERE work_order_id = ?",
                    (work_order_id,),
                ).fetchone()
                if (
                    production["ordered_quantity"] <= 0
                    or production["actual_completed_quantity"]
                    < production["ordered_quantity"]
                ):
                    raise ValueError(
                        "work orders can only complete after the ordered quantity is packaged"
                    )
            allowed = {
                WorkOrderStatus.DRAFT: {
                    WorkOrderStatus.QUEUED,
                    WorkOrderStatus.CANCELLED,
                    WorkOrderStatus.ON_HOLD,
                },
                WorkOrderStatus.QUEUED: {
                    WorkOrderStatus.IN_PROGRESS,
                    WorkOrderStatus.ON_HOLD,
                    WorkOrderStatus.CANCELLED,
                },
                WorkOrderStatus.ON_HOLD: {
                    WorkOrderStatus.QUEUED,
                    WorkOrderStatus.CANCELLED,
                },
                WorkOrderStatus.IN_PROGRESS: {
                    WorkOrderStatus.COMPLETED,
                    WorkOrderStatus.ON_HOLD,
                    WorkOrderStatus.CANCELLED,
                },
                WorkOrderStatus.COMPLETED: set(),
                WorkOrderStatus.CANCELLED: set(),
            }
            if target not in allowed[current]:
                raise ValueError(f"cannot transition work order from {current.value} to {target.value}")

            start_at = now.isoformat() if target is WorkOrderStatus.IN_PROGRESS else None
            completion_at = now.isoformat() if target is WorkOrderStatus.COMPLETED else None
            if target is WorkOrderStatus.IN_PROGRESS:
                connection.execute(
                    "UPDATE mes_work_orders SET status = 'IN_PROGRESS', start_at = COALESCE(start_at, ?) WHERE work_order_id = ?",
                    (start_at, work_order_id),
                )
            elif target is WorkOrderStatus.COMPLETED:
                connection.execute(
                    "UPDATE mes_work_orders SET status = 'COMPLETED', completion_at = ? WHERE work_order_id = ?",
                    (completion_at, work_order_id),
                )
            else:
                connection.execute(
                    "UPDATE mes_work_orders SET status = ? WHERE work_order_id = ?",
                    (target.value.upper().replace(" ", "_"), work_order_id),
                )
            stage = target.value
            connection.execute(
                """
                UPDATE mes_work_order_tracking
                SET current_stage = ?, last_update_at = ?,
                    production_start_at = CASE
                        WHEN ? = 'IN_PROGRESS'
                        THEN COALESCE(production_start_at, ?)
                        ELSE production_start_at
                    END,
                    completion_at = CASE WHEN ? = 'COMPLETED'
                        THEN ? ELSE completion_at END
                WHERE work_order_id = ?
                """,
                (
                    stage,
                    now.isoformat(),
                    target.value.upper().replace(" ", "_"),
                    now.isoformat(),
                    target.value.upper().replace(" ", "_"),
                    completion_at,
                    work_order_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO mes_work_order_status_history
                    (history_id, work_order_id, from_status, to_status, stage,
                     changed_at, details_json)
                VALUES (?, ?, ?, ?, ?, ?, '{}')
                """,
                (
                    str(uuid4()),
                    work_order_id,
                    current.value.upper().replace(" ", "_"),
                    target.value.upper().replace(" ", "_"),
                    stage,
                    now.isoformat(),
                ),
            )
            if target is WorkOrderStatus.COMPLETED:
                connection.execute(
                    "UPDATE mes_production_queue SET status = 'COMPLETED' "
                    "WHERE work_order_id = ?",
                    (work_order_id,),
                )
                _complete_customer_order_if_ready(
                    connection, row["customer_order_id"], now.isoformat()
                )
        return self.get_work_order(work_order_id)

    def get_work_order(self, work_order_id: str) -> WorkOrder:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM mes_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown work order")
        return self._from_row(row)

    def list_work_orders(self, customer_order_id: Optional[str] = None) -> tuple[WorkOrder, ...]:
        with self.database.read_connection() as connection:
            if customer_order_id is None:
                rows = connection.execute(
                    "SELECT * FROM mes_work_orders ORDER BY created_at, work_order_id"
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM mes_work_orders
                    WHERE customer_order_id = ?
                    ORDER BY created_at, work_order_id
                    """,
                    (customer_order_id,),
                ).fetchall()
        return tuple(self._from_row(row) for row in rows)

    def record_engine_orders(
        self, work_order_id: str, engine_order_ids: tuple[str, ...]
    ) -> None:
        if not engine_order_ids or len(set(engine_order_ids)) != len(engine_order_ids):
            raise ValueError("engine order IDs must be non-empty and unique")
        timestamp = _aware(self._clock())
        with self.database.transaction() as connection:
            work_order = connection.execute(
                "SELECT customer_order_id, variant, planned_quantity, status, "
                "engine_order_ids_json FROM mes_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
            if work_order is None:
                raise ValueError("unknown work order")
            existing_ids = tuple(json.loads(work_order["engine_order_ids_json"]))
            if all(order_id in existing_ids for order_id in engine_order_ids):
                if existing_ids:
                    return
            if work_order["status"] not in ("QUEUED", "IN_PROGRESS"):
                raise ValueError("only unreleased or in-progress work orders can be released")
            if len(existing_ids) + len(engine_order_ids) > work_order["planned_quantity"]:
                raise ValueError("engine order count exceeds the planned work-order quantity")
            if len(existing_ids) + len(engine_order_ids) != work_order["planned_quantity"]:
                raise ValueError("engine order count must complete the current production plan")

            for engine_order_id in engine_order_ids:
                engine_order = connection.execute(
                    "SELECT variant, shipping_information_json FROM production_orders "
                    "WHERE order_id = ?",
                    (engine_order_id,),
                ).fetchone()
                if engine_order is None:
                    raise ValueError(f"unknown engine production order: {engine_order_id}")
                shipping = json.loads(engine_order["shipping_information_json"])
                if (
                    engine_order["variant"] != work_order["variant"]
                    or shipping.get("work_order_id") != work_order_id
                    or shipping.get("customer_order_id") != work_order["customer_order_id"]
                ):
                    raise ValueError("engine order metadata does not match the MES work order")
                connection.execute(
                    """
                    INSERT INTO mes_engine_order_links
                        (engine_order_id, work_order_id, customer_order_id)
                    VALUES (?, ?, ?)
                    """,
                    (
                        engine_order_id,
                        work_order_id,
                        work_order["customer_order_id"],
                    ),
                )
            all_order_ids = existing_ids + engine_order_ids
            encoded_ids = json.dumps(list(all_order_ids))
            connection.execute(
                "UPDATE mes_work_orders SET engine_order_ids_json = ? "
                "WHERE work_order_id = ?",
                (encoded_ids, work_order_id),
            )
            connection.execute(
                """
                UPDATE mes_work_order_tracking
                SET engine_order_ids_json = ?, current_stage = 'Released',
                    last_update_at = ?
                WHERE work_order_id = ?
                """,
                (encoded_ids, timestamp.isoformat(), work_order_id),
            )
            queue_update = connection.execute(
                """
                UPDATE mes_production_queue SET status = 'IN_PROGRESS'
                WHERE work_order_id = ? AND status IN ('QUEUED', 'IN_PROGRESS')
                """,
                (work_order_id,),
            )
            if queue_update.rowcount != 1:
                raise ValueError("work-order queue entry is not eligible for release")
            connection.execute(
                """
                INSERT INTO mes_work_order_status_history
                    (history_id, work_order_id, from_status, to_status, stage,
                     changed_at, details_json)
                VALUES (?, ?, 'QUEUED', 'QUEUED', 'Released', ?, ?)
                """,
                (
                    str(uuid4()),
                    work_order_id,
                    timestamp.isoformat(),
                    json.dumps(
                        {
                            "engine_order_ids": list(engine_order_ids),
                            "total_engine_order_ids": list(all_order_ids),
                        }
                    ),
                ),
            )

    def recover_engine_order_links(self) -> None:
        """Recover committed engine requests if the MES link write was interrupted."""
        with self.database.transaction() as connection:
            work_orders = {
                row["work_order_id"]: row
                for row in connection.execute(
                    "SELECT work_order_id, customer_order_id, variant, "
                    "engine_order_ids_json FROM mes_work_orders"
                ).fetchall()
            }
            orders = connection.execute(
                "SELECT order_id, variant, shipping_information_json "
                "FROM production_orders"
            ).fetchall()
            recovered: set[str] = set()
            for engine_order in orders:
                shipping = json.loads(engine_order["shipping_information_json"])
                work_order_id = shipping.get("work_order_id")
                work_order = work_orders.get(work_order_id)
                if work_order is None:
                    continue
                if (
                    shipping.get("customer_order_id") != work_order["customer_order_id"]
                    or engine_order["variant"] != work_order["variant"]
                ):
                    raise ValueError("persisted engine order conflicts with its MES work order")
                existing_link = connection.execute(
                    "SELECT work_order_id, customer_order_id "
                    "FROM mes_engine_order_links WHERE engine_order_id = ?",
                    (engine_order["order_id"],),
                ).fetchone()
                if existing_link is not None and (
                    existing_link["work_order_id"] != work_order_id
                    or existing_link["customer_order_id"]
                    != work_order["customer_order_id"]
                ):
                    raise ValueError("engine order is linked to a different MES work order")
                connection.execute(
                    """
                    INSERT OR IGNORE INTO mes_engine_order_links
                        (engine_order_id, work_order_id, customer_order_id)
                    VALUES (?, ?, ?)
                    """,
                    (
                        engine_order["order_id"],
                        work_order_id,
                        work_order["customer_order_id"],
                    ),
                )
                recovered.add(work_order_id)
            for work_order_id in recovered:
                linked = tuple(
                    row["engine_order_id"]
                    for row in connection.execute(
                        "SELECT engine_order_id FROM mes_engine_order_links "
                        "WHERE work_order_id = ? ORDER BY engine_order_id",
                        (work_order_id,),
                    ).fetchall()
                )
                encoded = json.dumps(list(linked))
                connection.execute(
                    "UPDATE mes_work_orders SET engine_order_ids_json = ? "
                    "WHERE work_order_id = ?",
                    (encoded, work_order_id),
                )
                connection.execute(
                    """
                    UPDATE mes_work_order_tracking
                    SET engine_order_ids_json = ?,
                        current_stage = CASE
                            WHEN current_stage = 'Queued' THEN 'Released'
                            ELSE current_stage
                        END
                    WHERE work_order_id = ?
                    """,
                    (encoded, work_order_id),
                )
                connection.execute(
                    """
                    UPDATE mes_production_queue
                    SET status = 'IN_PROGRESS'
                    WHERE work_order_id = ? AND status = 'QUEUED'
                    """,
                    (work_order_id,),
                )
            connection.execute(
                """
                UPDATE mes_work_order_tracking
                SET current_stage = 'Queued'
                WHERE current_stage = 'Release pending'
                    AND NOT EXISTS (
                        SELECT 1 FROM mes_engine_order_links AS link
                        WHERE link.work_order_id =
                            mes_work_order_tracking.work_order_id
                    )
                """
            )

    def sync_actual_completed(self, engine, work_order_id: str) -> WorkOrder:
        """Count only finished lamps with persisted packaging records."""
        if engine.database is not self.database:
            raise ValueError("engine and work-order manager must share a database")
        with self.database.transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM mes_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone() is None:
                raise ValueError("unknown work order")
            completed = connection.execute(
                """
                SELECT COUNT(DISTINCT package.lamp_id)
                FROM mes_engine_order_links AS link
                JOIN machine_runtime_jobs AS job
                    ON job.order_id = link.engine_order_id
                    AND job.job_type = 'ASSEMBLY'
                JOIN packaging_records AS package ON package.lamp_id = job.subject_id
                WHERE link.work_order_id = ?
                """,
                (work_order_id,),
            ).fetchone()[0]
            updated_at = _aware(self._clock()).isoformat()
            connection.execute(
                """
                UPDATE mes_work_orders
                SET actual_completed_quantity = ?
                WHERE work_order_id = ?
                """,
                (completed, work_order_id),
            )
            connection.execute(
                """
                UPDATE mes_work_order_tracking
                SET actual_completed_quantity = ?, last_update_at = ?
                WHERE work_order_id = ?
                """,
                (completed, updated_at, work_order_id),
            )
            _complete_work_order_if_ready(
                connection,
                work_order_id,
                updated_at,
                details={"source": "packaging_records"},
            )
        return self.get_work_order(work_order_id)

    def status_history(self, work_order_id: str) -> tuple[dict[str, object], ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT from_status, to_status, stage, changed_at, details_json
                FROM mes_work_order_status_history
                WHERE work_order_id = ? ORDER BY changed_at, history_id
                """,
                (work_order_id,),
            ).fetchall()
        if not rows:
            self.get_work_order(work_order_id)
        return tuple(
            {
                "from_status": row["from_status"],
                "to_status": row["to_status"],
                "stage": row["stage"],
                "changed_at": datetime.fromisoformat(row["changed_at"]),
                "details": json.loads(row["details_json"]),
            }
            for row in rows
        )

    @staticmethod
    def _from_row(row) -> WorkOrder:
        return WorkOrder(
            work_order_id=row["work_order_id"],
            customer_order_id=row["customer_order_id"],
            variant=LampVariant(row["variant"]),
            ordered_quantity=row["ordered_quantity"],
            planned_quantity=row["planned_quantity"],
            actual_completed_quantity=row["actual_completed_quantity"],
            created_at=datetime.fromisoformat(row["created_at"]),
            start_at=None if row["start_at"] is None else datetime.fromisoformat(row["start_at"]),
            completion_at=(
                None
                if row["completion_at"] is None
                else datetime.fromisoformat(row["completion_at"])
            ),
            status=WorkOrderStatus({
                "DRAFT": "Draft",
                "QUEUED": "Queued",
                "IN_PROGRESS": "In Progress",
                "COMPLETED": "Completed",
                "ON_HOLD": "On Hold",
                "CANCELLED": "Cancelled",
            }[row["status"]]),
            engine_order_ids=tuple(json.loads(row["engine_order_ids_json"])),
        )


class ProductionTrackingService:
    """Project persisted factory events and records into MES tracking views."""

    def __init__(
        self,
        database: Database,
        engine: ProductionEngine,
        *,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        if engine.database is not database:
            raise ValueError("tracking and production engine must share a database")
        self.database = database
        self.engine = engine
        self._clock = clock

    def process_factory_events(self) -> int:
        """Apply each stored factory event once and return the applied count."""
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT event.event_id, event.timestamp, event.event_type,
                       event.details_json
                FROM factory_events AS event
                LEFT JOIN mes_processed_factory_events AS processed
                    ON processed.event_id = event.event_id
                WHERE processed.event_id IS NULL
                ORDER BY event.timestamp, event.rowid
                """
            ).fetchall()

        processed_count = 0
        for event in rows:
            timestamp = datetime.fromisoformat(event["timestamp"])
            details = json.loads(event["details_json"])
            with self.database.transaction() as connection:
                already_processed = connection.execute(
                    "SELECT 1 FROM mes_processed_factory_events WHERE event_id = ?",
                    (event["event_id"],),
                ).fetchone()
                if already_processed is not None:
                    continue
                order_id = details.get("order_id")
                link = (
                    None
                    if not isinstance(order_id, str)
                    else connection.execute(
                        """
                        SELECT link.work_order_id, link.customer_order_id,
                               work.status, work.ordered_quantity,
                               work.actual_completed_quantity
                        FROM mes_engine_order_links AS link
                        JOIN mes_work_orders AS work
                            ON work.work_order_id = link.work_order_id
                        WHERE link.engine_order_id = ?
                        """,
                        (order_id,),
                    ).fetchone()
                )
                if link is not None:
                    self._apply_order_event(
                        connection,
                        link,
                        order_id,
                        event["event_id"],
                        event["event_type"],
                        details,
                        timestamp,
                    )
                connection.execute(
                    """
                    INSERT INTO mes_processed_factory_events (event_id, processed_at)
                    VALUES (?, ?)
                    """,
                    (event["event_id"], _aware(self._clock()).isoformat()),
                )
            processed_count += 1
        return processed_count

    def _apply_order_event(
        self,
        connection,
        link,
        engine_order_id: str,
        event_id: str,
        event_type: str,
        details: Mapping[str, object],
        timestamp: datetime,
    ) -> None:
        work_order_id = link["work_order_id"]
        row = connection.execute(
            """
            SELECT work.status, work.planned_quantity, work.actual_completed_quantity,
                   tracking.current_stage, tracking.production_start_at,
                   tracking.rejected_quantity, tracking.reworked_quantity,
                   tracking.scrapped_quantity
            FROM mes_work_orders AS work
            JOIN mes_work_order_tracking AS tracking
                ON tracking.work_order_id = work.work_order_id
            WHERE work.work_order_id = ?
            """,
            (work_order_id,),
        ).fetchone()
        status = row["status"]
        stage = self._event_stage(event_type, details)
        start_at = row["production_start_at"]
        if event_type == "machine.job_started" and start_at is None:
            start_at = timestamp.isoformat()
            if status == WorkOrderStatus.QUEUED.value.upper().replace(" ", "_"):
                status = "IN_PROGRESS"

        rejected = row["rejected_quantity"]
        reworked = row["reworked_quantity"]
        scrapped = row["scrapped_quantity"]
        outcome = details.get("outcome")
        if event_type == "quality.component_inspected" and outcome != "PASS":
            rejected += 1
            if outcome == "SCRAP_REQUIRED":
                scrapped += 1
        elif event_type in (
            "quality.component_repair_completed",
            "production.final_rework_completed",
        ):
            reworked += 1
        elif event_type == "quality.final_test_recorded" and outcome != "PASS":
            rejected += 1
            if outcome == "SCRAP_REQUIRED":
                scrapped += 1

        if event_type == "production.packaging_completed":
            self._record_packaged_lamp(
                connection,
                engine_order_id,
                work_order_id,
                link["customer_order_id"],
                details,
                timestamp,
            )
        actual_completed = connection.execute(
            "SELECT COUNT(*) FROM mes_product_genealogy WHERE work_order_id = ?",
            (work_order_id,),
        ).fetchone()[0]
        completion_at = None
        if event_type == "production.packaging_completed":
            stage = "Partially completed"

        previous_stage = row["current_stage"]
        previous_status = link["status"]
        connection.execute(
            """
            UPDATE mes_work_orders
            SET status = ?, actual_completed_quantity = ?,
                start_at = COALESCE(start_at, ?),
                completion_at = COALESCE(completion_at, ?)
            WHERE work_order_id = ?
            """,
            (status, actual_completed, start_at, completion_at, work_order_id),
        )
        connection.execute(
            """
            UPDATE mes_work_order_tracking
            SET current_stage = ?, production_start_at = ?, last_update_at = ?,
                completion_at = COALESCE(completion_at, ?),
                actual_completed_quantity = ?, rejected_quantity = ?,
                reworked_quantity = ?, scrapped_quantity = ?
            WHERE work_order_id = ?
            """,
            (
                stage,
                start_at,
                timestamp.isoformat(),
                completion_at,
                actual_completed,
                rejected,
                reworked,
                scrapped,
                work_order_id,
            ),
        )
        if stage != previous_stage or status != previous_status:
            connection.execute(
                """
                INSERT INTO mes_work_order_status_history
                    (history_id, work_order_id, from_status, to_status, stage,
                     changed_at, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid4()),
                    work_order_id,
                    previous_status,
                    status,
                    stage,
                    timestamp.isoformat(),
                    json.dumps(
                        {"event_id": event_id, "event_type": event_type, **details},
                        separators=(",", ":"),
                        allow_nan=False,
                    ),
                ),
            )
        _complete_work_order_if_ready(
            connection,
            work_order_id,
            timestamp.isoformat(),
            details={"event_id": event_id, "event_type": event_type, **details},
        )

    @staticmethod
    def _event_stage(event_type: str, details: Mapping[str, object]) -> str:
        if event_type == "machine.work_interrupted":
            return "Interrupted"
        if event_type == "machine.job_started":
            return {
                "COMPONENT": "Component production",
                "ASSEMBLY": "Assembly",
                "FINAL_TEST": "Final testing",
                "PACKAGING": "Packaging",
            }.get(str(details.get("job_type")), "Production")
        if event_type == "machine.operation_completed":
            return {
                "M01": "Aluminium base production",
                "M02": "Adjustable arm production",
                "M03": "Plastic housing production",
                "M04": "LED module production",
                "M05": "Assembly",
                "M06": "Final testing",
                "M07": "Packaging",
            }.get(str(details.get("machine_id")), "Production")
        if event_type == "quality.component_inspected":
            return {
                "PASS": "Quality approved",
                "REWORK_REQUIRED": "Rework",
                "SCRAP_REQUIRED": "Scrap",
            }.get(str(details.get("outcome")), "Quality control")
        if event_type == "quality.final_test_recorded":
            return {
                "PASS": "Final testing passed",
                "REWORK_REQUIRED": "Rework",
                "SCRAP_REQUIRED": "Scrap",
            }.get(str(details.get("outcome")), "Final testing")
        return {
            "production.order_requested": "Released",
            "production.component_manufactured": "Quality control",
            "quality.component_repair_completed": "Rework",
            "production.final_rework_completed": "Rework",
            "production.assembly_started": "Assembly",
            "production.assembly_completed": "Final testing",
            "production.final_test_operations_completed": "Final testing",
            "production.packaging_completed": "Packaged",
            "production.order_aborted": "Aborted / unfinished",
        }.get(event_type, "Production")

    @staticmethod
    def _record_packaged_lamp(
        connection,
        engine_order_id: str,
        work_order_id: str,
        customer_order_id: str,
        details: Mapping[str, object],
        timestamp: datetime,
    ) -> None:
        lamp_id = details.get("lamp_id")
        if not isinstance(lamp_id, str) or not lamp_id:
            raise ValueError("packaging event does not identify a finished lamp")
        order = connection.execute(
            "SELECT variant, shipping_information_json FROM production_orders "
            "WHERE order_id = ?",
            (engine_order_id,),
        ).fetchone()
        if order is None:
            raise ValueError("packaging event references an unknown engine order")
        shipping = json.loads(order["shipping_information_json"])
        if (
            shipping.get("work_order_id") != work_order_id
            or shipping.get("customer_order_id") != customer_order_id
        ):
            raise ValueError("engine order metadata conflicts with MES linkage")
        lamp = connection.execute(
            "SELECT variant, status FROM finished_lamps WHERE lamp_id = ?",
            (lamp_id,),
        ).fetchone()
        package = connection.execute(
            "SELECT package_id, final_test_id FROM packaging_records WHERE lamp_id = ?",
            (lamp_id,),
        ).fetchone()
        assembly = connection.execute(
            "SELECT assembly_id FROM assembly_records WHERE lamp_id = ?",
            (lamp_id,),
        ).fetchone()
        component_rows = connection.execute(
            """
            SELECT component_type, component_batch_id
            FROM assembly_component_genealogy WHERE lamp_id = ?
            """,
            (lamp_id,),
        ).fetchall()
        component_batches = {
            ComponentType(item["component_type"]): item["component_batch_id"]
            for item in component_rows
        }
        if (
            lamp is None
            or lamp["status"] != "PACKAGED"
            or package is None
            or assembly is None
            or lamp["variant"] != order["variant"]
            or set(component_batches) != set(ComponentType)
            or not package["final_test_id"]
        ):
            raise ValueError("packaged lamp is missing consistent production records")
        existing = connection.execute(
            "SELECT engine_order_id, work_order_id, packaging_record_id "
            "FROM mes_product_genealogy WHERE lamp_id = ?",
            (lamp_id,),
        ).fetchone()
        if existing is not None:
            if (
                existing["engine_order_id"] != engine_order_id
                or existing["work_order_id"] != work_order_id
                or existing["packaging_record_id"] != package["package_id"]
            ):
                raise ValueError("finished lamp already has conflicting MES genealogy")
            return
        fields = {
            ComponentType.ALUMINIUM_BASE: "aluminium_base_batch_id",
            ComponentType.ADJUSTABLE_ARM: "adjustable_arm_batch_id",
            ComponentType.PLASTIC_HOUSING: "plastic_housing_batch_id",
            ComponentType.LED_MODULE: "led_module_batch_id",
        }
        connection.execute(
            """
            INSERT INTO mes_product_genealogy
                (lamp_id, customer_order_id, work_order_id, engine_order_id, variant,
                 aluminium_base_batch_id, adjustable_arm_batch_id,
                 plastic_housing_batch_id, led_module_batch_id, assembly_record_id,
                 final_test_record_id, packaging_record_id, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                lamp_id,
                customer_order_id,
                work_order_id,
                engine_order_id,
                lamp["variant"],
                *(component_batches[component] for component in fields),
                assembly["assembly_id"],
                package["final_test_id"],
                package["package_id"],
                timestamp.isoformat(),
            ),
        )

    def get_tracking(self, work_order_id: str) -> WorkOrderTracking:
        self.process_factory_events()
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT work.*, tracking.engine_order_ids_json,
                       tracking.current_stage, tracking.production_start_at,
                       tracking.last_update_at, tracking.completion_at,
                       tracking.actual_completed_quantity AS tracked_completed,
                       tracking.rejected_quantity, tracking.reworked_quantity,
                       tracking.scrapped_quantity
                FROM mes_work_orders AS work
                JOIN mes_work_order_tracking AS tracking
                    ON tracking.work_order_id = work.work_order_id
                WHERE work.work_order_id = ?
                """,
                (work_order_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown work order")
        completed = int(row["tracked_completed"])
        return WorkOrderTracking(
            work_order_id=row["work_order_id"],
            customer_order_id=row["customer_order_id"],
            engine_order_ids=tuple(json.loads(row["engine_order_ids_json"])),
            variant=LampVariant(row["variant"]),
            ordered_quantity=row["ordered_quantity"],
            planned_quantity=row["planned_quantity"],
            actual_completed_quantity=completed,
            remaining_quantity=max(row["ordered_quantity"] - completed, 0),
            current_stage=row["current_stage"],
            production_start_at=(
                None
                if row["production_start_at"] is None
                else datetime.fromisoformat(row["production_start_at"])
            ),
            last_update_at=datetime.fromisoformat(row["last_update_at"]),
            completion_at=(
                None
                if row["completion_at"] is None
                else datetime.fromisoformat(row["completion_at"])
            ),
            rejected_quantity=row["rejected_quantity"],
            reworked_quantity=row["reworked_quantity"],
            scrapped_quantity=row["scrapped_quantity"],
            status=WorkOrderStatus({
                "DRAFT": "Draft",
                "QUEUED": "Queued",
                "IN_PROGRESS": "In Progress",
                "COMPLETED": "Completed",
                "ON_HOLD": "On Hold",
                "CANCELLED": "Cancelled",
            }[row["status"]]),
        )

    def get_genealogy(self, lamp_id: str) -> ProductGenealogy:
        self.process_factory_events()
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM mes_product_genealogy WHERE lamp_id = ?",
                (lamp_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown packaged lamp genealogy")
        batch_ids = {
            ComponentType.ALUMINIUM_BASE: row["aluminium_base_batch_id"],
            ComponentType.ADJUSTABLE_ARM: row["adjustable_arm_batch_id"],
            ComponentType.PLASTIC_HOUSING: row["plastic_housing_batch_id"],
            ComponentType.LED_MODULE: row["led_module_batch_id"],
        }
        quality = tuple(
            inspection
            for batch_id in batch_ids.values()
            for inspection in self.engine.quality.inspection_history(batch_id)
        )
        rework = tuple(
            record
            for batch_id in batch_ids.values()
            for record in self.engine.rework.rework_history(batch_id)
        )
        scrap = tuple(
            record
            for batch_id in batch_ids.values()
            for record in (self.engine.rework.get_scrap(batch_id),)
            if record is not None
        )
        component_history = self._component_traceability_for_engine_order(
            row["engine_order_id"]
        )
        return ProductGenealogy(
            lamp_id=row["lamp_id"],
            customer_order_id=row["customer_order_id"],
            work_order_id=row["work_order_id"],
            engine_order_id=row["engine_order_id"],
            variant=LampVariant(row["variant"]),
            component_batch_ids=batch_ids,
            assembly_record_id=row["assembly_record_id"],
            final_test_record_id=row["final_test_record_id"],
            packaging_record_id=row["packaging_record_id"],
            recorded_at=datetime.fromisoformat(row["recorded_at"]),
            quality_history=quality,
            rework_history=rework,
            scrap_history=scrap,
            final_test_history=self.engine.final_testing.test_history(lamp_id),
            component_history=component_history,
        )

    def get_genealogy_by_work_order(
        self, work_order_id: str
    ) -> tuple[ProductGenealogy, ...]:
        self.process_factory_events()
        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT lamp_id FROM mes_product_genealogy "
                "WHERE work_order_id = ? ORDER BY recorded_at, lamp_id",
                (work_order_id,),
            ).fetchall()
        if not rows:
            self._ensure_work_order_exists(work_order_id)
        return tuple(self.get_genealogy(row["lamp_id"]) for row in rows)

    def get_genealogy_by_customer_order(
        self, customer_order_id: str
    ) -> tuple[ProductGenealogy, ...]:
        self.process_factory_events()
        with self.database.read_connection() as connection:
            rows = connection.execute(
                "SELECT lamp_id FROM mes_product_genealogy "
                "WHERE customer_order_id = ? ORDER BY recorded_at, lamp_id",
                (customer_order_id,),
            ).fetchall()
            exists = connection.execute(
                "SELECT 1 FROM mes_customer_orders WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
        if exists is None:
            raise ValueError("unknown customer order")
        return tuple(self.get_genealogy(row["lamp_id"]) for row in rows)

    def component_traceability(
        self, work_order_id: str
    ) -> tuple[ComponentTraceability, ...]:
        self.process_factory_events()
        self._ensure_work_order_exists(work_order_id)
        with self.database.read_connection() as connection:
            order_ids = connection.execute(
                "SELECT engine_order_id FROM mes_engine_order_links "
                "WHERE work_order_id = ? ORDER BY engine_order_id",
                (work_order_id,),
            ).fetchall()
        return tuple(
            trace
            for order in order_ids
            for trace in self._component_traceability_for_engine_order(
                order["engine_order_id"]
            )
        )

    def _component_traceability_for_engine_order(
        self, engine_order_id: str
    ) -> tuple[ComponentTraceability, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT job.subject_id, job.component_type
                FROM machine_runtime_jobs AS job
                JOIN component_batches AS batch ON batch.batch_id = job.subject_id
                WHERE job.order_id = ? AND job.job_type = 'COMPONENT'
                ORDER BY job.component_type, job.subject_id
                """,
                (engine_order_id,),
            ).fetchall()
        return tuple(
            ComponentTraceability(
                engine_order_id=engine_order_id,
                component_batch_id=row["subject_id"],
                component_type=ComponentType(row["component_type"]),
                quality_history=self.engine.quality.inspection_history(row["subject_id"]),
                rework_history=self.engine.rework.rework_history(row["subject_id"]),
                scrap_record=self.engine.rework.get_scrap(row["subject_id"]),
            )
            for row in rows
        )

    def _ensure_work_order_exists(self, work_order_id: str) -> None:
        with self.database.read_connection() as connection:
            exists = connection.execute(
                "SELECT 1 FROM mes_work_orders WHERE work_order_id = ?",
                (work_order_id,),
            ).fetchone()
        if exists is None:
            raise ValueError("unknown work order")
