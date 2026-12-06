"""Profiled automatic demo runs and order release orchestration."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional
from uuid import uuid4

from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.models import LampVariant
from lampline.core.notifications import FactoryNotificationService
from lampline.core.settings import SimulationSettingsStore
from lampline.mes import CustomerOrder, CustomerPriority, MESService
from lampline.work_orders import WorkOrderStatus


DEMO_CUSTOMER_ID = "DEMO-CUSTOMER"
DEMO_CUSTOMER_NAME = "Demo Production Customer"
DEMO_RUN_ORDER_LIMIT = 10
MULTI_VARIANT_ORDER_SEQUENCE = (
    LampVariant.BASIC,
    LampVariant.SMART,
    LampVariant.PREMIUM,
)


class ProductionProfile(str, Enum):
    BASIC_ONLY = "BASIC_ONLY"
    MULTI_VARIANT = "MULTI_VARIANT"


class AutoProductionCoordinator:
    """Coordinate persisted demo runs while leaving execution to ProductionEngine."""

    def __init__(self, engine: ProductionEngine, mes: MESService) -> None:
        if engine.database is not mes.database:
            raise ValueError("engine and MES must share a database")
        self.engine = engine
        self.mes = mes
        self.database = engine.database
        self.notifications = FactoryNotificationService(self.database)

    def start_production(
        self, profile: ProductionProfile | str = ProductionProfile.MULTI_VARIANT
    ) -> dict[str, object]:
        """Release existing work and start/resume the selected persisted run."""

        selected_profile = self._normalize_profile(profile)
        settings = SimulationSettingsStore(self.database).get_settings()
        self.engine.set_auto_demo_mode(settings.auto_demo_mode)
        self.mes.sync_completed_work_orders()
        self._emit_completed_customer_order_events()

        run = self._get_active_run()
        if run is None and settings.auto_demo_mode and settings.auto_demo_orders:
            run = self._resume_pending_replacement_run()
        if (
            self.engine.status is EngineStatus.STOPPED
            and run is None
            and settings.auto_demo_mode
            and settings.auto_demo_orders
        ):
            run = self._start_run(selected_profile)

        if settings.auto_demo_mode:
            from lampline.core.demo_bootstrap import DemoInventoryService

            DemoInventoryService(
                self.database,
                self.engine.inventory,
                self.engine.final_testing,
                clock=self.engine._clock,
            ).ensure_initialized()

        if run is not None:
            self._create_pending_replacement_orders(str(run["run_id"]))
            self._recover_unconfirmed_run_orders(str(run["run_id"]))
            run = self._refresh_run_progress(str(run["run_id"]))

        released_work_orders = self._prepare_and_release_orders(is_sample=False)
        released_work_orders.extend(self._prepare_and_release_orders(is_sample=True))
        created_order_id: Optional[str] = None

        if (
            run is not None
            and settings.auto_demo_mode
            and settings.auto_demo_orders
            and not self._has_active_or_queued_demand()
        ):
            order = self._create_next_demo_order(run)
            if order is not None:
                created_order_id = order.customer_order_id
                released_work_orders.extend(
                    self._prepare_and_release_orders(is_sample=True)
                )

        if self.engine.status is EngineStatus.STOPPED:
            self.engine.start()

        self.notifications.sync_from_events()
        current_run = self._get_active_run() or self._get_latest_run()
        return {
            "status": self.engine.status.value,
            "created_demo_order_id": created_order_id,
            "released_work_order_ids": released_work_orders,
            "profile": None if current_run is None else current_run["profile"],
            "demo_run": current_run,
        }

    def on_tick(self) -> Optional[str]:
        """Advance persisted progress and continue or finish an active demo run."""

        settings = SimulationSettingsStore(self.database).get_settings()
        if self.engine.auto_demo_mode != settings.auto_demo_mode:
            self.engine.set_auto_demo_mode(settings.auto_demo_mode)

        self.mes.sync_completed_work_orders()
        self._emit_completed_customer_order_events()
        if self.engine.status is not EngineStatus.RUNNING:
            self.notifications.sync_from_events()
            return None

        run = self._get_active_run()
        if run is not None:
            self._recover_unconfirmed_run_orders(str(run["run_id"]))
            run = self._refresh_run_progress(str(run["run_id"]))

        self._prepare_and_release_orders(is_sample=False)
        self._prepare_and_release_orders(is_sample=True)
        if self._has_active_or_queued_demand():
            self.notifications.sync_from_events()
            return None

        created_next_id: Optional[str] = None
        if run is not None:
            generated = int(run["generated_order_count"])
            completed = int(run["completed_order_count"])
            if generated < DEMO_RUN_ORDER_LIMIT and settings.auto_demo_mode and settings.auto_demo_orders:
                order = self._create_next_demo_order(run)
                if order is not None:
                    created_next_id = order.customer_order_id
                    self._prepare_and_release_orders(is_sample=True)
            elif generated == DEMO_RUN_ORDER_LIMIT and completed == DEMO_RUN_ORDER_LIMIT:
                self._complete_run(run)
                self.engine.stop()
            elif not settings.auto_demo_mode or not settings.auto_demo_orders:
                self._stop_run(run)
                self.engine.stop()
        else:
            self.engine.stop()

        self.notifications.sync_from_events()
        return created_next_id

    def get_run_snapshot(self) -> Optional[dict[str, object]]:
        """Return the active run, or latest completed/stopped run for HMI display."""

        return self._get_active_run() or self._get_latest_run()

    def preview_current_order_discard(self) -> Optional[dict[str, object]]:
        return self.engine.preview_current_order_discard()

    def discard_current_order(
        self, customer_order_id: str, reason: str
    ) -> dict[str, object]:
        result = self.engine.discard_customer_order(customer_order_id, reason)
        self.notifications.sync_from_events()
        return result

    @staticmethod
    def _normalize_profile(profile: ProductionProfile | str) -> ProductionProfile:
        if isinstance(profile, ProductionProfile):
            return profile
        try:
            return ProductionProfile(str(profile).upper())
        except ValueError as error:
            raise ValueError(f"unknown automatic production profile: {profile}") from error

    def _start_run(self, profile: ProductionProfile) -> dict[str, object]:
        now = self.engine._now()
        run_id = str(uuid4())
        with self.database.transaction() as connection:
            active = connection.execute(
                "SELECT run_id FROM demo_production_runs WHERE status = 'ACTIVE'"
            ).fetchone()
            if active is not None:
                return self._get_run(str(active["run_id"]))
            previous = connection.execute(
                """
                SELECT status FROM demo_production_runs
                ORDER BY rowid DESC LIMIT 1
                """
            ).fetchone()
            connection.execute(
                """
                INSERT INTO demo_production_runs
                    (run_id, profile, status, started_at, updated_at)
                VALUES (?, ?, 'ACTIVE', ?, ?)
                """,
                (run_id, profile.value, now.isoformat(), now.isoformat()),
            )
            event_type = (
                "mes.next_demo_run_started"
                if previous is not None and previous["status"] == "COMPLETED"
                else "mes.demo_run_started"
            )
            self._insert_event(
                connection,
                event_type,
                {
                    "run_id": run_id,
                    "profile": profile.value,
                    "order_limit": DEMO_RUN_ORDER_LIMIT,
                    "started_at": now.isoformat(),
                },
                now,
            )
        return self._get_run(run_id)

    def _get_active_run(self) -> Optional[dict[str, object]]:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM demo_production_runs
                WHERE status = 'ACTIVE'
                ORDER BY rowid DESC LIMIT 1
                """
            ).fetchone()
        return None if row is None else dict(row)

    def _resume_pending_replacement_run(self) -> Optional[dict[str, object]]:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT runs.run_id FROM demo_production_runs AS runs
                JOIN factory_events AS events
                    ON events.event_type = 'mes.demo_order_discarded'
                    AND json_extract(events.details_json, '$.replacement.run_id')
                        = runs.run_id
                    AND json_extract(events.details_json, '$.replacement_created') = 0
                WHERE runs.status = 'STOPPED'
                ORDER BY events.timestamp DESC, runs.rowid DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        now = self.engine._now()
        with self.database.transaction() as connection:
            connection.execute(
                """
                UPDATE demo_production_runs
                SET status = 'ACTIVE', completed_at = NULL, updated_at = ?
                WHERE run_id = ? AND status = 'STOPPED'
                """,
                (now.isoformat(), row["run_id"]),
            )
        return self._get_run(str(row["run_id"]))

    def _create_pending_replacement_orders(self, run_id: str) -> None:
        with self.database.read_connection() as connection:
            events = connection.execute(
                """
                SELECT event_id, details_json FROM factory_events
                WHERE event_type = 'mes.demo_order_discarded'
                    AND json_extract(details_json, '$.replacement.run_id') = ?
                    AND json_extract(details_json, '$.replacement_created') = 0
                ORDER BY timestamp, event_id
                """,
                (run_id,),
            ).fetchall()
        for event in events:
            details = json.loads(event["details_json"])
            replacement = details.get("replacement")
            if not isinstance(replacement, dict):
                raise ValueError("discard audit event has invalid replacement metadata")
            slot = int(replacement["order_number"])
            with self.database.read_connection() as connection:
                existing = connection.execute(
                    """
                    SELECT customer_order_id, status FROM mes_customer_orders
                    WHERE demo_run_id = ? AND demo_order_number = ?
                    """,
                    (run_id, slot),
                ).fetchone()
            if existing is None:
                now = self.engine._now()
                requested_delivery = datetime.fromisoformat(
                    str(replacement["requested_delivery_at"])
                )
                if requested_delivery < now:
                    requested_delivery = now + timedelta(days=1)
                order = self.mes.create_customer_order(
                    str(replacement["customer_id"]),
                    requested_delivery,
                    list(replacement["lines"]),
                    priority=str(replacement["priority"]),
                    notes=(
                        "Automatic replacement for discarded customer order "
                        f"{details['customer_order_id']}"
                    ),
                    is_sample=True,
                    demo_run_id=run_id,
                    replacement_order_number=slot,
                )
                customer_order_id = order.customer_order_id
            else:
                customer_order_id = str(existing["customer_order_id"])
            if existing is None or existing["status"] == "DRAFT":
                self.mes.confirm_customer_order(customer_order_id)
            details["replacement_created"] = True
            details["replacement_customer_order_id"] = customer_order_id
            details["replacement_created_at"] = self.engine._now().isoformat()
            with self.database.transaction() as connection:
                connection.execute(
                    """
                    UPDATE factory_events SET details_json = ?
                    WHERE event_id = ? AND event_type = 'mes.demo_order_discarded'
                    """,
                    (
                        json.dumps(
                            details, separators=(",", ":"), allow_nan=False
                        ),
                        event["event_id"],
                    ),
                )

    def _get_latest_run(self) -> Optional[dict[str, object]]:
        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM demo_production_runs
                ORDER BY rowid DESC LIMIT 1
                """
            ).fetchone()
        return None if row is None else dict(row)

    def _get_run(self, run_id: str) -> dict[str, object]:
        with self.database.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM demo_production_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            raise ValueError(f"unknown demo production run: {run_id}")
        return dict(row)

    def _refresh_run_progress(self, run_id: str) -> dict[str, object]:
        now = self.engine._now()
        with self.database.transaction() as connection:
            connection.execute(
                """
                UPDATE demo_production_runs
                SET completed_order_count = (
                        SELECT COUNT(*) FROM mes_customer_orders
                        WHERE demo_run_id = ? AND status = 'COMPLETED'
                            AND demo_order_number IS NOT NULL
                    ),
                    packaged_quantity = (
                        SELECT COUNT(DISTINCT packages.lamp_id)
                        FROM machine_runtime_jobs AS jobs
                        JOIN packaging_records AS packages
                            ON packages.lamp_id = jobs.subject_id
                        JOIN mes_engine_order_links AS links
                            ON links.engine_order_id = jobs.order_id
                        JOIN mes_customer_orders AS orders
                            ON orders.customer_order_id = links.customer_order_id
                        WHERE jobs.job_type = 'PACKAGING'
                            AND orders.demo_run_id = ?
                    ),
                    updated_at = ?
                WHERE run_id = ? AND status = 'ACTIVE'
                """,
                (run_id, run_id, now.isoformat(), run_id),
            )
        return self._get_run(run_id)

    def _complete_run(self, run: dict[str, object]) -> None:
        now = self.engine._now()
        with self.database.transaction() as connection:
            changed = connection.execute(
                """
                UPDATE demo_production_runs
                SET status = 'COMPLETED', completed_at = ?, updated_at = ?
                WHERE run_id = ? AND status = 'ACTIVE'
                    AND generated_order_count = 10
                    AND completed_order_count = 10
                """,
                (now.isoformat(), now.isoformat(), run["run_id"]),
            )
            if changed.rowcount == 1:
                self._insert_event(
                    connection,
                    "mes.demo_run_completed",
                    {
                        "run_id": run["run_id"],
                        "profile": run["profile"],
                        "generated_order_count": 10,
                        "completed_order_count": 10,
                        "packaged_quantity": run["packaged_quantity"],
                    },
                    now,
                )

    def _stop_run(self, run: dict[str, object]) -> None:
        now = self.engine._now()
        with self.database.transaction() as connection:
            changed = connection.execute(
                """
                UPDATE demo_production_runs
                SET status = 'STOPPED', completed_at = ?, updated_at = ?
                WHERE run_id = ? AND status = 'ACTIVE'
                """,
                (now.isoformat(), now.isoformat(), run["run_id"]),
            )
            if changed.rowcount == 1:
                self._insert_event(
                    connection,
                    "mes.demo_run_stopped",
                    {
                        "run_id": run["run_id"],
                        "profile": run["profile"],
                        "generated_order_count": run["generated_order_count"],
                        "completed_order_count": run["completed_order_count"],
                    },
                    now,
                )

    def _recover_unconfirmed_run_orders(self, run_id: str) -> None:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT customer_order_id FROM mes_customer_orders
                WHERE demo_run_id = ? AND status = 'DRAFT'
                ORDER BY demo_order_number
                """,
                (run_id,),
            ).fetchall()
        for row in rows:
            self.mes.confirm_customer_order(str(row["customer_order_id"]))

    def _ensure_demo_customer(self) -> str:
        now_iso = self.engine._now().isoformat()
        with self.database.transaction() as connection:
            existing = connection.execute(
                "SELECT customer_id FROM mes_customers WHERE customer_id = ?",
                (DEMO_CUSTOMER_ID,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO mes_customers
                        (customer_id, name, contact_information, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        DEMO_CUSTOMER_ID,
                        DEMO_CUSTOMER_NAME,
                        json.dumps({"mode": "automatic-demo"}, separators=(",", ":")),
                        now_iso,
                    ),
                )
        return DEMO_CUSTOMER_ID

    def _has_active_or_queued_demand(self) -> bool:
        with self.database.read_connection() as connection:
            active_work = connection.execute(
                """
                SELECT 1 FROM mes_work_orders AS work
                WHERE work.status IN ('QUEUED', 'IN_PROGRESS')
                    OR (
                        work.status = 'ON_HOLD'
                        AND (
                            NOT EXISTS (
                                SELECT 1 FROM mes_engine_order_links AS links
                                WHERE links.work_order_id = work.work_order_id
                            )
                            OR EXISTS (
                                SELECT 1
                                FROM mes_engine_order_links AS links
                                JOIN production_orders AS orders
                                    ON orders.order_id = links.engine_order_id
                                JOIN machine_runtime_jobs AS jobs
                                    ON jobs.order_id = orders.order_id
                                WHERE links.work_order_id = work.work_order_id
                                    AND orders.status != 'ABORTED'
                                    AND jobs.status NOT IN
                                        ('COMPLETED', 'SCRAPPED', 'INTERRUPTED')
                            )
                        )
                    )
                LIMIT 1
                """
            ).fetchone()
            if active_work is not None:
                return True
            return connection.execute(
                """
                SELECT 1 FROM mes_customer_orders
                WHERE status = 'CONFIRMED'
                LIMIT 1
                """
            ).fetchone() is not None

    def _prepare_and_release_orders(self, *, is_sample: bool) -> list[str]:
        released: list[str] = []
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT customer_order_id FROM mes_customer_orders
                WHERE status = 'CONFIRMED' AND is_sample = ?
                ORDER BY
                    CASE priority
                        WHEN 'URGENT' THEN 1
                        WHEN 'HIGH' THEN 2
                        WHEN 'NORMAL' THEN 3
                        ELSE 4
                    END,
                    requested_delivery_at ASC,
                    created_at ASC
                """,
                (1 if is_sample else 0,),
            ).fetchall()

        for row in rows:
            customer_order_id = str(row["customer_order_id"])
            work_orders = self.mes.work_orders.list_work_orders(customer_order_id)
            if not work_orders:
                work_orders = self.mes.generate_work_orders(customer_order_id)
                self._record_work_orders_created(work_orders)
            for work_order in work_orders:
                if work_order.status is WorkOrderStatus.DRAFT:
                    with self.database.read_connection() as connection:
                        in_queue = connection.execute(
                            "SELECT 1 FROM mes_production_queue WHERE work_order_id = ?",
                            (work_order.work_order_id,),
                        ).fetchone()
                    if in_queue is None:
                        self.mes.add_confirmed_work_order_to_queue(
                            work_order.work_order_id, authorized=True
                        )
                    work_order = self.mes.work_orders.get_work_order(
                        work_order.work_order_id
                    )
                if work_order.status is WorkOrderStatus.QUEUED:
                    self.mes.release_work_order(
                        work_order.work_order_id, authorized=True
                    )
                    released.append(work_order.work_order_id)
        return released

    def _create_next_demo_order(
        self, run: dict[str, object]
    ) -> Optional[CustomerOrder]:
        generated = int(run["generated_order_count"])
        if generated >= DEMO_RUN_ORDER_LIMIT:
            return None
        profile = ProductionProfile(str(run["profile"]))
        variant = (
            LampVariant.BASIC
            if profile is ProductionProfile.BASIC_ONLY
            else MULTI_VARIANT_ORDER_SEQUENCE[generated % len(MULTI_VARIANT_ORDER_SEQUENCE)]
        )
        quantity = 2 + generated % 2
        now = self.engine._now()
        order = self.mes.create_customer_order(
            self._ensure_demo_customer(),
            now + timedelta(days=1),
            [{"variant": variant, "quantity": quantity}],
            priority=CustomerPriority.NORMAL,
            notes=f"Automatic {profile.value} demo run order",
            is_sample=True,
            demo_run_id=str(run["run_id"]),
        )
        return self.mes.confirm_customer_order(order.customer_order_id)

    def _record_work_orders_created(self, work_orders: tuple) -> None:
        for work_order in work_orders:
            self._record_factory_event(
                "mes.work_order_created",
                {
                    "work_order_id": work_order.work_order_id,
                    "customer_order_id": work_order.customer_order_id,
                    "variant": work_order.variant.value,
                    "ordered_quantity": work_order.ordered_quantity,
                },
            )

    def _emit_completed_customer_order_events(self) -> None:
        with self.database.read_connection() as connection:
            completed = connection.execute(
                """
                SELECT customer_order_id
                FROM mes_customer_orders WHERE status = 'COMPLETED'
                """
            ).fetchall()
        for row in completed:
            order_id = str(row["customer_order_id"])
            dedup_key = f"mes.customer_order_completed:{order_id}"
            with self.database.read_connection() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM factory_notifications WHERE dedup_key = ?",
                    (dedup_key,),
                ).fetchone()
            if exists is None:
                from lampline.core.notifications import NotificationSeverity

                self.notifications.publish(
                    dedup_key=dedup_key,
                    event_type="mes.customer_order_completed",
                    severity=NotificationSeverity.SUCCESS,
                    message=f"Customer order {order_id} completed.",
                    order_id=order_id,
                )

    def _record_factory_event(
        self, event_type: str, details: dict[str, object]
    ) -> None:
        now = self.engine._now()
        with self.database.transaction() as connection:
            self._insert_event(connection, event_type, details, now)

    @staticmethod
    def _insert_event(connection, event_type: str, details: dict[str, object], now: datetime) -> None:
        connection.execute(
            """
            INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                now.isoformat(),
                event_type,
                json.dumps(details, separators=(",", ":"), allow_nan=False),
            ),
        )
