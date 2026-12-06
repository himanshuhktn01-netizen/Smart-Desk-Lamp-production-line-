"""Worker-thread ownership for MES, engine, database, and reporting services."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from lampline.core.engine_host import ensure_engine_host, is_engine_host_available
from lampline.core.engine_ipc import (
    EngineUnavailableError,
    MESProductionGateway,
    ProductionEngineClient,
)
from lampline.core.notifications import FactoryNotificationService
from lampline.core.snapshot import build_demo_run_snapshot
from lampline.core.settings import SimulationSettingsStore
from lampline.mes import MESService
from lampline.reporting import ReportFormat, ReportType
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


@dataclass
class MESRuntimeServices:
    """Services constructed and accessed only on the MES worker thread."""

    database: Database
    engine_client: ProductionEngineClient
    mes: MESService


MESRuntimeFactory = Callable[[], MESRuntimeServices]


def create_mes_runtime_services(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> MESRuntimeServices:
    """Create MES services without constructing or controlling a production engine."""

    database = Database(database_path)
    try:
        client = ProductionEngineClient(database)
        gateway = MESProductionGateway(database, client)
        mes = MESService(database, gateway)
    except Exception:
        database.close()
        raise
    return MESRuntimeServices(database, client, mes)


class MESWorker(QObject):
    """Run database operations and persisted-event synchronization off the GUI thread."""

    snapshot_ready = Signal(object)
    action_completed = Signal(str, str, object)
    error_occurred = Signal(str, str)
    closed = Signal()

    def __init__(
        self,
        runtime_factory: MESRuntimeFactory,
        *,
        interval_ms: int = 1000,
    ) -> None:
        super().__init__()
        self._runtime_factory = runtime_factory
        self._interval_ms = interval_ms
        self._services: MESRuntimeServices | None = None
        self._timer: QTimer | None = None
        self._closed = False

    @Slot()
    def initialize(self) -> None:
        try:
            self._services = self._runtime_factory()
            self._timer = QTimer(self)
            self._timer.setInterval(self._interval_ms)
            self._timer.timeout.connect(self._publish_snapshot)
            self._timer.start()
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit("", f"Unable to initialize MES services: {error}")

    @Slot(str, str, object)
    def dispatch(self, request_id: str, action: str, payload: object) -> None:
        services = self._services
        if services is None:
            self.error_occurred.emit(request_id, "MES services are not available.")
            return
        values = payload if isinstance(payload, dict) else {}
        mes = services.mes
        try:
            if action == "create_customer_order":
                customer_id = values.get("customer_id")
                if customer_id == "__new__":
                    customer = mes.create_customer(
                        str(values["customer_name"]),
                        {
                            "email": str(values.get("email", "")).strip(),
                            "phone": str(values.get("phone", "")).strip(),
                        },
                    )
                    customer_id = customer.customer_id
                result = mes.create_customer_order(
                    str(customer_id),
                    values["requested_delivery_at"],
                    values["lines"],
                    priority=values["priority"],
                    notes=str(values.get("notes", "")),
                    is_sample=values.get("is_sample", False),
                )
            elif action == "create_sample_orders":
                result = mes.generate_sample_orders(int(values.get("count", 3)))
            elif action == "order_details":
                order_id = str(values["customer_order_id"])
                order = mes.get_customer_order(order_id)
                customer = mes.get_customer(order.customer_id)
                result = {
                    "order": order,
                    "customer": customer,
                    "history": mes.customer_order_history(order_id),
                    "work_orders": mes.work_orders.list_work_orders(order_id),
                }
            elif action == "edit_draft_order":
                result = mes.edit_customer_order(
                    str(values["customer_order_id"]),
                    requested_delivery_at=values["requested_delivery_at"],
                    priority=values["priority"],
                    notes=str(values.get("notes", "")),
                )
            elif action == "confirm_customer_order":
                result = mes.confirm_customer_order(str(values["customer_order_id"]))
            elif action == "cancel_customer_order":
                result = mes.cancel_customer_order(str(values["customer_order_id"]))
            elif action == "delete_demo_order":
                result = mes.delete_demo_order(str(values["customer_order_id"]))
            elif action == "clear_cancelled_demo_orders":
                result = mes.clear_cancelled_demo_orders()
            elif action == "queue_confirmed_order":
                order_id = str(values["customer_order_id"])
                work_orders = mes.generate_work_orders(order_id)
                queued: list[str] = []
                for work_order in work_orders:
                    with services.database.read_connection() as connection:
                        exists = connection.execute(
                            "SELECT 1 FROM mes_production_queue WHERE work_order_id = ?",
                            (work_order.work_order_id,),
                        ).fetchone()
                    if exists is None:
                        mes.add_confirmed_work_order_to_queue(
                            work_order.work_order_id, authorized=True
                        )
                        queued.append(work_order.work_order_id)
                result = {
                    "work_orders": work_orders,
                    "queued_work_order_ids": tuple(queued),
                }
            elif action == "set_planned_quantity":
                result = mes.work_orders.set_planned_quantity(
                    str(values["work_order_id"]), int(values["planned_quantity"])
                )
            elif action == "hold_queue":
                result = mes.hold_queue_entry(
                    str(values["work_order_id"]), authorized=True
                )
            elif action == "release_queue_hold":
                result = mes.release_queue_entry(
                    str(values["work_order_id"]), authorized=True
                )
            elif action == "schedule_queue":
                result = mes.change_schedule(
                    str(values["work_order_id"]),
                    values["planned_start_at"],
                    authorized=True,
                )
            elif action == "release_work_order":
                result = mes.release_work_order(
                    str(values["work_order_id"]), authorized=True
                )
            elif action == "search_genealogy":
                mode = str(values["mode"])
                reference = str(values["reference"]).strip()
                if mode == "Lamp ID":
                    result = (mes.tracking.get_genealogy(reference),)
                elif mode == "Work Order ID":
                    result = mes.tracking.get_genealogy_by_work_order(reference)
                elif mode == "Customer Order ID":
                    result = mes.tracking.get_genealogy_by_customer_order(reference)
                else:
                    raise ValueError(f"Unknown genealogy search mode: {mode}")
            elif action == "export_report":
                report_type = ReportType(str(values["report_type"]))
                file_format = ReportFormat(str(values["file_format"]))
                filters = dict(values.get("filters", {}))
                output_directory = values.get("output_directory")
                if output_directory is not None and not isinstance(
                    output_directory, str
                ):
                    raise ValueError("Save Location must be a folder path.")
                if isinstance(output_directory, str):
                    output_directory = output_directory.strip()
                    if not output_directory:
                        raise ValueError("Enter a folder path in Save Location.")
                result = mes.reporting.export(
                    report_type,
                    file_format,
                    output_directory=output_directory,
                    **filters,
                )
            elif action == "confirm_next_order":
                decision = values.get("create_another")
                if not isinstance(decision, bool):
                    raise ValueError("create_another must be a boolean decision")
                result = mes.next_order_workflow.confirm_next_order(
                    str(values["customer_order_id"]),
                    decision,
                    authorized=True,
                )
            elif action == "create_manual_next_order":
                customer_id = str(values["customer_id"])
                if customer_id == "__new__":
                    customer = mes.create_customer(
                        str(values["customer_name"]),
                        {
                            "email": str(values.get("email", "")).strip(),
                            "phone": str(values.get("phone", "")).strip(),
                        },
                    )
                    customer_id = customer.customer_id
                result = mes.next_order_workflow.create_manual_next_order(
                    str(values["completed_customer_order_id"]),
                    customer_id=customer_id,
                    requested_delivery_at=values["requested_delivery_at"],
                    lines=values["lines"],
                    priority=values["priority"],
                    notes=str(values.get("notes", "")),
                    authorized=True,
                )
            elif action == "create_sample_next_order":
                result = mes.next_order_workflow.create_sample_next_order(
                    str(values["completed_customer_order_id"]),
                    authorized=True,
                )
            elif action == "start_production":
                client = ensure_engine_host(
                    services.database.path, database=services.database
                )
                assert client is not None
                result = client.start_production("MULTI_VARIANT")
            elif action == "preview_discard_current_order":
                result = services.engine_client.preview_current_order_discard()
            elif action == "discard_current_order":
                result = services.engine_client.discard_current_order(
                    str(values["customer_order_id"]),
                    str(values["reason"]),
                )
            elif action in {
                "stop",
                "force_stop",
                "reset",
                "pause",
                "resume",
                "set_simulation_speed",
            }:
                if action == "stop":
                    result = services.engine_client.stop()
                elif action == "force_stop":
                    result = services.engine_client.force_stop(
                        str(values.get("reason", "operator force stop"))
                    )
                elif action == "reset":
                    result = services.engine_client.reset()
                elif action == "pause":
                    result = services.engine_client.pause()
                elif action == "resume":
                    result = services.engine_client.resume()
                else:
                    speed = values.get("speed")
                    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
                        raise ValueError("simulation speed must be numeric")
                    result = services.engine_client.set_simulation_speed(float(speed))
            elif action == "set_auto_demo_mode":
                enabled = bool(values.get("enabled", True))
                SimulationSettingsStore(services.database).set_demo_mode(enabled)
                if is_engine_host_available(services.database):
                    services.engine_client.set_auto_demo_mode(enabled)
                result = {"auto_demo_mode": enabled}
            elif action == "acknowledge_notifications":
                result = FactoryNotificationService(services.database).acknowledge_all()
            else:
                raise ValueError(f"Unknown MES action: {action}")
            self.action_completed.emit(request_id, action, result)
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(
                request_id, f"{action.replace('_', ' ').title()} failed: {error}"
            )

    @Slot()
    def refresh(self) -> None:
        self._publish_snapshot()

    @Slot()
    def shutdown(self) -> None:
        if self._closed:
            self.closed.emit()
            return
        self._closed = True
        if self._timer is not None:
            self._timer.stop()
        if self._services is not None:
            try:
                self._services.database.close()
            except Exception as error:
                self.error_occurred.emit("", f"Database close failed: {error}")
        self.closed.emit()
        thread = self.thread()
        if isinstance(thread, QThread):
            thread.quit()

    @Slot()
    def _publish_snapshot(self) -> None:
        services = self._services
        if services is None:
            return
        try:
            mes = services.mes
            mes.sync_completed_work_orders()
            orders = mes.list_customer_orders()
            work_orders = mes.work_orders.list_work_orders()
            tracking = tuple(
                mes.tracking.get_tracking(work_order.work_order_id)
                for work_order in work_orders
            )
            queue = mes.list_queue()
            with services.database.read_connection() as connection:
                customers = tuple(
                    dict(row)
                    for row in connection.execute(
                        "SELECT customer_id, name, contact_information, created_at "
                        "FROM mes_customers ORDER BY name, customer_id"
                    )
                )
                interruptions = tuple(
                    dict(row)
                    for row in connection.execute(
                        """
                        SELECT link.work_order_id, item.interruption_id,
                               item.order_id, item.machine_id, item.operation_name,
                               item.interrupted_at, item.reason, item.resolved_at,
                               item.disposition
                        FROM machine_interruption_records AS item
                        JOIN mes_engine_order_links AS link
                            ON link.engine_order_id = item.order_id
                        ORDER BY item.interrupted_at DESC
                        """
                    )
                )
                pending_release_requests = tuple(
                    dict(row)
                    for row in connection.execute(
                        """
                        SELECT request_id, payload_json, error_message, updated_at
                        FROM engine_release_requests
                        WHERE status = 'PENDING'
                        ORDER BY created_at, request_id
                        """
                    )
                )

            active_tracking = tuple(
                item
                for item in tracking
                if item.status.value != "Cancelled"
                and item.current_stage
                not in {"Aborted / unfinished", "Discarded / unfinished"}
            )
            variant_summary: dict[str, dict[str, int]] = {
                name: {
                    "ordered": 0,
                    "planned": 0,
                    "completed": 0,
                    "rejected": 0,
                    "reworked": 0,
                    "scrapped": 0,
                }
                for name in ("Basic", "Smart", "Premium")
            }
            for item in active_tracking:
                summary = variant_summary[item.variant.value]
                summary["ordered"] += item.ordered_quantity
                summary["planned"] += item.planned_quantity
                summary["completed"] += item.actual_completed_quantity
                summary["rejected"] += item.rejected_quantity
                summary["reworked"] += item.reworked_quantity
                summary["scrapped"] += item.scrapped_quantity
            statuses = [item.status.value for item in active_tracking]
            queue_by_id = {entry.work_order_id: entry for entry in queue}
            customer_by_id = {item["customer_id"]: item for item in customers}
            settings = SimulationSettingsStore(services.database).get_settings()
            prompts = (
                ()
                if settings.auto_demo_mode
                else mes.next_order_workflow.list_pending_confirmations()
            )
            notifications = [
                {
                    "notification_id": item.notification_id,
                    "dedup_key": item.dedup_key,
                    "timestamp": item.timestamp.isoformat(),
                    "event_type": item.event_type,
                    "severity": item.severity.value,
                    "message": item.message,
                    "machine_id": item.machine_id,
                    "order_id": item.order_id,
                    "component_id": item.component_id,
                    "acknowledged": item.acknowledged,
                }
                for item in FactoryNotificationService(services.database).list_notifications(
                    limit=100
                )
            ]
            try:
                engine_snapshot = services.engine_client.get_snapshot()
                engine_status = str(engine_snapshot.get("engine_status", "Unknown"))
                engine_connection = "Connected"
                engine_error = ""
            except EngineUnavailableError as error:
                engine_snapshot = {}
                engine_status = "UNAVAILABLE"
                engine_connection = "Unavailable"
                engine_error = str(error)
            self.snapshot_ready.emit(
                {
                    "engine_status": engine_status,
                    "engine_connection": engine_connection,
                    "engine_error": engine_error,
                    "engine_diagnostic": engine_snapshot.get("engine_diagnostic"),
                    "auto_demo_mode": settings.auto_demo_mode,
                    "demo_run": engine_snapshot.get(
                        "demo_run", build_demo_run_snapshot(services.database)
                    ),
                    "current_order": engine_snapshot.get("current_order"),
                    "machines": engine_snapshot.get("machines", ()),
                    "bins": engine_snapshot.get("bins", ()),
                    "orders": engine_snapshot.get("orders", ()),
                    "notifications": notifications,
                    "pending_release_requests": pending_release_requests,
                    "customer_orders": orders,
                    "customers": customers,
                    "customer_by_id": customer_by_id,
                    "work_orders": work_orders,
                    "tracking": tracking,
                    "queue": queue,
                    "queue_by_id": queue_by_id,
                    "prompts": prompts,
                    "interruptions": interruptions,
                    "variant_summary": variant_summary,
                    "totals": {
                        "customer_orders": len(orders),
                        "active_work_orders": statuses.count("In Progress"),
                        "completed_work_orders": statuses.count("Completed"),
                        "pending_work_orders": sum(
                            value in {"Draft", "Queued", "On Hold"}
                            for value in statuses
                        ),
                        "ordered": sum(
                            item.ordered_quantity for item in active_tracking
                        ),
                        "planned": sum(
                            item.planned_quantity for item in active_tracking
                        ),
                        "completed": sum(
                            item.actual_completed_quantity for item in tracking
                        ),
                        "rejected": sum(item.rejected_quantity for item in tracking),
                        "reworked": sum(item.reworked_quantity for item in tracking),
                        "scrapped": sum(item.scrapped_quantity for item in tracking),
                    },
                    "last_tracking_update": max(
                        (item.last_update_at for item in tracking), default=None
                    ),
                }
            )
        except Exception as error:
            self.error_occurred.emit("", f"Unable to refresh MES data: {error}")

