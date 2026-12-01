"""Operator confirmation and customer-order handoff after MES completion."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, TYPE_CHECKING
from uuid import uuid4

from lampline.core.models import LampVariant
from lampline.mes import CustomerOrder, CustomerOrderStatus, CustomerPriority
from lampline.reporting import MESReportingService
from lampline.work_orders import WorkOrder

if TYPE_CHECKING:
    from lampline.mes import MESService


@dataclass(frozen=True)
class CompletionPrompt:
    customer_order_id: str
    prompted_at: datetime
    decision: str
    message: str
    report_path: Optional[Path]
    next_customer_order_id: Optional[str]


@dataclass(frozen=True)
class NextOrderCreationResult:
    customer_order: CustomerOrder
    work_orders: tuple[WorkOrder, ...]
    queued_work_order_ids: tuple[str, ...]


class NextOrderConfirmationService:
    """Persist one operator decision and idempotently prepare a genuine next order."""

    def __init__(
        self,
        mes_service: MESService,
        reporting: MESReportingService,
        *,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        self.mes = mes_service
        self.database = mes_service.database
        self.reporting = reporting
        self._clock = clock

    def get_completion_prompt(self, customer_order_id: str) -> CompletionPrompt:
        now = self._now()
        with self.database.transaction() as connection:
            order = connection.execute(
                "SELECT status, completion_at FROM mes_customer_orders "
                "WHERE customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
            if order is None:
                raise ValueError(f"unknown customer order: {customer_order_id}")
            if order["status"] != "COMPLETED":
                raise ValueError("next-order confirmation requires a completed customer order")
            prompted_at = order["completion_at"] or now.isoformat()
            connection.execute(
                """
                INSERT OR IGNORE INTO mes_next_order_workflows
                    (completed_customer_order_id, prompted_at)
                VALUES (?, ?)
                """,
                (customer_order_id, prompted_at),
            )
        return self._get_prompt(customer_order_id)

    def list_pending_confirmations(self) -> tuple[CompletionPrompt, ...]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT workflow.completed_customer_order_id
                FROM mes_next_order_workflows AS workflow
                JOIN mes_customer_orders AS order_row
                    ON order_row.customer_order_id =
                        workflow.completed_customer_order_id
                WHERE workflow.decision = 'PENDING'
                    AND order_row.status = 'COMPLETED'
                ORDER BY workflow.prompted_at,
                    workflow.completed_customer_order_id
                """
            ).fetchall()
        return tuple(self._get_prompt(row[0]) for row in rows)

    def confirm_next_order(
        self,
        customer_order_id: str,
        create_another: bool,
        *,
        authorized: bool = False,
    ) -> CompletionPrompt:
        if not authorized:
            raise PermissionError("operator authorization is required")
        if not isinstance(create_another, bool):
            raise ValueError("create_another must be a boolean decision")
        prompt = self.get_completion_prompt(customer_order_id)
        decision = "YES" if create_another else "NO"
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT decision FROM mes_next_order_workflows "
                "WHERE completed_customer_order_id = ?",
                (customer_order_id,),
            ).fetchone()
            if row["decision"] not in ("PENDING", decision):
                raise ValueError("a conflicting next-order decision is already recorded")
            if row["decision"] == "PENDING":
                connection.execute(
                    """
                    UPDATE mes_next_order_workflows
                    SET decision = ?, decided_at = ?
                    WHERE completed_customer_order_id = ? AND decision = 'PENDING'
                    """,
                    (decision, self._now().isoformat(), customer_order_id),
                )
        if decision == "NO":
            return self._get_prompt(customer_order_id)

        prompt = self._get_prompt(customer_order_id)
        report_path = prompt.report_path
        if report_path is None or not report_path.is_file():
            report_path = self.reporting.export_customer_order_report(
                customer_order_id
            )
            with self.database.transaction() as connection:
                connection.execute(
                    """
                    UPDATE mes_next_order_workflows SET report_path = ?
                    WHERE completed_customer_order_id = ? AND decision = 'YES'
                    """,
                    (str(report_path), customer_order_id),
                )
        return self._get_prompt(customer_order_id)

    def create_manual_next_order(
        self,
        completed_customer_order_id: str,
        *,
        customer_id: str,
        requested_delivery_at: datetime,
        lines: list[Mapping[str, object]],
        priority: CustomerPriority | str = CustomerPriority.NORMAL,
        notes: str = "",
        authorized: bool = False,
    ) -> NextOrderCreationResult:
        if not authorized:
            raise PermissionError("operator authorization is required")
        next_order_id = self._reserve_manual_order(
            completed_customer_order_id, customer_id
        )
        existing = self._existing_next_order(
            completed_customer_order_id, next_order_id
        )
        if existing is None:
            order = self.mes.create_customer_order(
                customer_id,
                requested_delivery_at,
                lines,
                priority=priority,
                notes=notes,
                customer_order_id=next_order_id,
            )
        else:
            order = existing
            self._validate_existing_manual_order(
                order,
                customer_id,
                requested_delivery_at,
                lines,
                priority,
                notes,
            )
        return self._confirm_and_queue(order)

    def create_sample_next_order(
        self,
        completed_customer_order_id: str,
        *,
        authorized: bool = False,
    ) -> NextOrderCreationResult:
        if not authorized:
            raise PermissionError("operator authorization is required")
        next_order_id = self._reserve_sample_order(completed_customer_order_id)
        sample_index = self._sample_order_index(next_order_id)
        generated = self.mes.generate_sample_orders(count=sample_index)
        order = next(
            (item for item in generated if item.customer_order_id == next_order_id),
            None,
        )
        if order is None:
            raise RuntimeError("built-in sample generator did not return the reserved order")
        return self._confirm_and_queue(order)

    def _confirm_and_queue(
        self, order: CustomerOrder
    ) -> NextOrderCreationResult:
        if order.status is CustomerOrderStatus.DRAFT:
            order = self.mes.confirm_customer_order(order.customer_order_id)
        elif order.status not in (
            CustomerOrderStatus.CONFIRMED,
            CustomerOrderStatus.COMPLETED,
        ):
            raise ValueError("next customer order is not eligible for confirmation")
        if order.status is CustomerOrderStatus.COMPLETED:
            work_orders = self.mes.work_orders.list_work_orders(
                order.customer_order_id
            )
            return NextOrderCreationResult(order, work_orders, ())
        work_orders = self.mes.generate_work_orders(order.customer_order_id)
        queued: list[str] = []
        if order.status is CustomerOrderStatus.CONFIRMED:
            for work_order in work_orders:
                with self.database.read_connection() as connection:
                    queue_entry = connection.execute(
                        "SELECT status FROM mes_production_queue WHERE work_order_id = ?",
                        (work_order.work_order_id,),
                    ).fetchone()
                if queue_entry is None:
                    self.mes.add_confirmed_work_order_to_queue(
                        work_order.work_order_id, authorized=True
                    )
                    queued.append(work_order.work_order_id)
        return NextOrderCreationResult(order, work_orders, tuple(queued))

    def _reserve_manual_order(
        self, completed_customer_order_id: str, customer_id: str
    ) -> str:
        if not customer_id.strip():
            raise ValueError("a real customer must be selected for manual order entry")
        with self.database.transaction() as connection:
            workflow = self._eligible_workflow(
                connection, completed_customer_order_id
            )
            if workflow["creation_mode"] not in (None, "MANUAL"):
                raise ValueError("this confirmation already selected sample order creation")
            if workflow["next_customer_id"] not in (None, customer_id):
                raise ValueError("manual order retry must use the originally selected customer")
            order_id = workflow["next_customer_order_id"] or str(uuid4())
            connection.execute(
                """
                UPDATE mes_next_order_workflows
                SET creation_mode = 'MANUAL', next_customer_order_id = ?,
                    next_customer_id = ?
                WHERE completed_customer_order_id = ?
                """,
                (order_id, customer_id, completed_customer_order_id),
            )
        return order_id

    def _reserve_sample_order(self, completed_customer_order_id: str) -> str:
        with self.database.transaction() as connection:
            workflow = self._eligible_workflow(
                connection, completed_customer_order_id
            )
            if workflow["creation_mode"] not in (None, "SAMPLE"):
                raise ValueError("this confirmation already selected manual order creation")
            order_id = workflow["next_customer_order_id"]
            if order_id is None:
                ids = connection.execute(
                    """
                    SELECT customer_order_id FROM mes_customer_orders
                    WHERE is_sample = 1
                    """
                ).fetchall()
                index = max(
                    (
                        self._sample_order_index(row[0])
                        for row in ids
                        if re.fullmatch(r"demo-order-\d+", row[0])
                    ),
                    default=0,
                ) + 1
                order_id = f"demo-order-{index}"
            connection.execute(
                """
                UPDATE mes_next_order_workflows
                SET creation_mode = 'SAMPLE', next_customer_order_id = ?
                WHERE completed_customer_order_id = ?
                """,
                (order_id, completed_customer_order_id),
            )
        return order_id

    def _eligible_workflow(self, connection, customer_order_id: str):
        row = connection.execute(
            "SELECT decision, creation_mode, next_customer_order_id, next_customer_id "
            "FROM mes_next_order_workflows "
            "WHERE completed_customer_order_id = ?",
            (customer_order_id,),
        ).fetchone()
        if row is None:
            raise ValueError("completion confirmation has not been recorded")
        if row["decision"] != "YES":
            raise ValueError("operator must confirm another order before creating one")
        return row

    def _existing_next_order(
        self, completed_customer_order_id: str, order_id: str
    ) -> Optional[CustomerOrder]:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT customer_order_id FROM mes_customer_orders "
                "WHERE customer_order_id = ?",
                (order_id,),
            ).fetchone()
        if row is None:
            return None
        prompt = self._get_prompt(completed_customer_order_id)
        if prompt.next_customer_order_id != order_id:
            raise ValueError("next order ID is not associated with this confirmation")
        return self.mes.get_customer_order(order_id)

    @staticmethod
    def _sample_order_index(order_id: str) -> int:
        match = re.fullmatch(r"demo-order-(\d+)", order_id)
        if match is None:
            raise ValueError("stored sample-order ID is invalid")
        return int(match.group(1))

    @staticmethod
    def _validate_existing_manual_order(
        order: CustomerOrder,
        customer_id: str,
        requested_delivery_at: datetime,
        lines: list[Mapping[str, object]],
        priority: CustomerPriority | str,
        notes: str,
    ) -> None:
        requested_lines = []
        for line in lines:
            try:
                variant = (
                    line["variant"]
                    if isinstance(line["variant"], LampVariant)
                    else LampVariant(str(line["variant"]))
                )
                quantity = line["quantity"]
            except (KeyError, ValueError, TypeError) as error:
                raise ValueError("retry must use valid, unchanged customer order lines") from error
            requested_lines.append((variant, quantity))
        if (
            requested_delivery_at.tzinfo is None
            or requested_delivery_at.utcoffset() is None
        ):
            raise ValueError("requested delivery time must be timezone-aware")
        requested_delivery = requested_delivery_at.astimezone(timezone.utc)
        try:
            requested_priority = (
                priority
                if isinstance(priority, CustomerPriority)
                else CustomerPriority(str(priority).upper())
            )
        except ValueError as error:
            raise ValueError("retry must use the original order priority") from error
        if (
            order.customer_id != customer_id
            or order.requested_delivery_at != requested_delivery
            or tuple((line.variant, line.ordered_quantity) for line in order.lines)
            != tuple(requested_lines)
            or order.priority is not requested_priority
            or order.notes != notes.strip()
        ):
            raise ValueError("next-order retry does not match the existing customer order")

    def _get_prompt(self, customer_order_id: str) -> CompletionPrompt:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT workflow.*, order_row.status
                FROM mes_next_order_workflows AS workflow
                JOIN mes_customer_orders AS order_row
                    ON order_row.customer_order_id =
                        workflow.completed_customer_order_id
                WHERE workflow.completed_customer_order_id = ?
                """,
                (customer_order_id,),
            ).fetchone()
        if row is None:
            raise ValueError("completion confirmation is not available")
        report_path = None if row["report_path"] is None else Path(row["report_path"])
        if row["decision"] == "PENDING":
            message = (
                f"Customer order {customer_order_id} is complete. "
                "Would you like to create another customer order?"
            )
        elif row["decision"] == "YES":
            message = (
                "The completed-order PDF is ready. Enter a real customer order "
                "or choose the built-in sample-order generator."
            )
        else:
            message = "Order history is retained; no new customer order was created."
        return CompletionPrompt(
            customer_order_id=customer_order_id,
            prompted_at=datetime.fromisoformat(row["prompted_at"]),
            decision=row["decision"],
            message=message,
            report_path=report_path,
            next_customer_order_id=row["next_customer_order_id"],
        )

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("workflow clock must return a timezone-aware timestamp")
        return value.astimezone(timezone.utc)
