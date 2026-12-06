"""Local IPC for MES requests to the authoritative production engine."""

from __future__ import annotations

import hmac
import json
import socket
import socketserver
import threading
from concurrent.futures import Future, TimeoutError
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Protocol
from uuid import uuid4

from PySide6.QtCore import QLockFile, QObject, Signal, Slot

from lampline.core.engine import EngineStatus, PRODUCTION_CONFIGURATION
from lampline.core.models import LampVariant
from lampline.production.final_testing import FinalTesting
from lampline.production.inventory import InventoryManager
from lampline.production.quality import QualityControl
from lampline.production.rework import ReworkManager
from lampline.production.stations import ProductionConfiguration
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import sqlite3


_MAX_MESSAGE_BYTES = 1024 * 1024
_ENGINE_DISPATCH_TIMEOUT_SECONDS = 30.0


class EngineUnavailableError(ConnectionError):
    """Raised when the authoritative production engine cannot be reached."""


class EngineRequestConflictError(ValueError):
    """Raised when a persisted request ID is reused with a different payload."""


class EngineRequestPendingError(RuntimeError):
    """Raised when a release request was stored but not yet acknowledged."""


class ProductionEngineInterface(Protocol):
    database: Database
    configuration: ProductionConfiguration
    inventory: InventoryManager
    quality: QualityControl
    rework: ReworkManager
    final_testing: FinalTesting

    @property
    def status(self) -> EngineStatus: ...

    def request_production(
        self,
        variant: LampVariant | str,
        quantity: int = 1,
        *,
        shipping_information: Mapping[str, object],
        request_key: str | None = None,
    ) -> tuple[str, ...]: ...


class EngineInstanceLock:
    """Prevent a second operator application from constructing an engine."""

    def __init__(self, database_path: str | Path) -> None:
        lock_path = Path(f"{Path(database_path).resolve()}.engine.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = QLockFile(str(lock_path))
        self._lock.setStaleLockTime(30_000)
        self._held = False

    def acquire(self) -> None:
        if self._held:
            return
        if not self._lock.tryLock(0):
            raise RuntimeError(
                "Another operator application already owns the production engine."
            )
        self._held = True

    def release(self) -> None:
        if self._held:
            self._lock.unlock()
            self._held = False


class _EngineTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False
    request_queue_size = 16

    def __init__(self, owner: EngineControlServer) -> None:
        self.owner = owner

        class RequestHandler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                try:
                    raw = self.rfile.readline(_MAX_MESSAGE_BYTES + 1)
                    if (
                        len(raw) > _MAX_MESSAGE_BYTES
                        or not raw.endswith(b"\n")
                    ):
                        raise ValueError("invalid or oversized IPC request")
                    request = json.loads(raw.decode("utf-8"))
                    if not isinstance(request, dict):
                        raise ValueError("IPC request must be a JSON object")
                    token = request.pop("token", None)
                    if not isinstance(token, str) or not hmac.compare_digest(
                        token, self.server.owner._token
                    ):
                        raise PermissionError("unauthorized production-engine request")
                    operation = request.get("operation")
                    if operation == "status":
                        response = self.server.owner._read_persisted_status()
                    elif operation == "release":
                        response = self.server.owner._dispatch_release(request)
                    elif operation in {
                        "start_production",
                        "stop",
                        "force_stop",
                        "reset",
                        "inspect_order_clear",
                        "clear_previous_orders",
                        "pause",
                        "resume",
                        "pause_machine",
                        "set_simulation_speed",
                        "set_auto_demo_mode",
                        "preview_discard_current_order",
                        "discard_current_order",
                        "acknowledge_fault",
                        "resolve_fault",
                        "close_notification",
                        "resume_after_resolution",
                        "submit_component_inspection",
                        "complete_component_rework",
                        "submit_final_test_results",
                        "resubmit_after_final_rework",
                        "snapshot",
                    }:
                        response = self.server.owner._dispatch_control(request)
                    else:
                        raise ValueError("unknown production-engine IPC operation")
                except Exception as error:
                    self.server.owner.request_failed.emit(str(error))
                    response = {"ok": False, "error": str(error)}
                encoded = (
                    json.dumps(response, separators=(",", ":"), allow_nan=False)
                    + "\n"
                ).encode("utf-8")
                try:
                    self.wfile.write(encoded)
                    self.wfile.flush()
                except OSError as error:
                    self.server.owner.request_failed.emit(
                        f"IPC client disconnected before response delivery: {error}"
                    )

        super().__init__(("127.0.0.1", 0), RequestHandler)


class EngineControlServer(QObject):
    """Serve status and marshal release/control requests onto the engine-owning thread."""

    request_failed = Signal(str)
    release_requested = Signal(object, object)
    control_requested = Signal(object, object)

    def __init__(
        self,
        database: Database,
        engine: ProductionEngineInterface,
        *,
        coordinator: object | None = None,
    ) -> None:
        super().__init__()
        if engine.database is not database:
            raise ValueError("the control server and engine must share a database")
        self._database = database
        self._engine = engine
        self._coordinator = coordinator
        self._token = uuid4().hex
        self._server: _EngineTCPServer | None = None
        self._server_thread: threading.Thread | None = None
        self.release_requested.connect(self._handle_release_on_engine_thread)
        self.control_requested.connect(self._handle_control_on_engine_thread)

    def listen(self) -> None:
        """Publish an authenticated loopback endpoint for the MES client."""

        if self._server is not None:
            return
        server = _EngineTCPServer(self)
        server_thread = threading.Thread(
            target=server.serve_forever,
            name="lampline-engine-ipc",
            daemon=True,
        )
        endpoint_registered = False
        try:
            with self._database.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO engine_control_endpoint
                        (singleton_id, host, port, token, updated_at)
                    VALUES (1, '127.0.0.1', ?, ?, ?)
                    ON CONFLICT(singleton_id) DO UPDATE SET
                        host = excluded.host,
                        port = excluded.port,
                        token = excluded.token,
                        updated_at = excluded.updated_at
                    """,
                    (
                        server.server_address[1],
                        self._token,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            endpoint_registered = True
            server_thread.start()
        except Exception:
            server.server_close()
            if endpoint_registered:
                with self._database.transaction() as connection:
                    connection.execute(
                        "DELETE FROM engine_control_endpoint "
                        "WHERE singleton_id = 1 AND token = ?",
                        (self._token,),
                    )
            raise
        self._server = server
        self._server_thread = server_thread

    def close(self) -> None:
        server = self._server
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if self._server_thread is not None:
            self._server_thread.join(timeout=3)
            if self._server_thread.is_alive():
                raise RuntimeError("production-engine IPC server did not stop")
        with self._database.transaction() as connection:
            connection.execute(
                "DELETE FROM engine_control_endpoint "
                "WHERE singleton_id = 1 AND token = ?",
                (self._token,),
            )
        self._server = None
        self._server_thread = None

    def _read_persisted_status(self) -> dict[str, object]:
        database_uri = f"{self._database.path.resolve().as_uri()}?mode=ro"
        with sqlite3.connect(database_uri, uri=True, timeout=1.0) as connection:
            row = connection.execute(
                "SELECT status, updated_at FROM engine_runtime_state "
                "WHERE singleton_id = 1"
            ).fetchone()
        if row is None:
            raise EngineUnavailableError("production-engine status is not initialized")
        return {
            "ok": True,
            "status": row[0],
            "observed_at": row[1],
        }

    def _dispatch_control(self, request: dict[str, object]) -> dict[str, object]:
        future: Future[dict[str, object]] = Future()
        self.control_requested.emit(request, future)
        try:
            return future.result(timeout=_ENGINE_DISPATCH_TIMEOUT_SECONDS)
        except TimeoutError as error:
            raise EngineUnavailableError(
                "production engine is busy and did not acknowledge the control request"
            ) from error

    @Slot(object, object)
    def _handle_control_on_engine_thread(
        self, request: object, future: object
    ) -> None:
        if not isinstance(future, Future) or not isinstance(request, dict):
            return
        try:
            response = self._execute_control(request)
        except Exception as error:
            self.request_failed.emit(str(error))
            response = {"ok": False, "error": str(error)}
        future.set_result(response)

    def _execute_control(self, request: dict[str, object]) -> dict[str, object]:
        operation = str(request.get("operation", ""))
        engine = self._engine
        if operation == "inspect_order_clear":
            order_count, blockers = engine.order_clear_status()  # type: ignore[attr-defined]
            return {
                "ok": True,
                "order_count": order_count,
                "blockers": blockers,
            }
        if operation == "clear_previous_orders":
            count = engine.clear_previous_orders(  # type: ignore[attr-defined]
                str(request.get("confirmation", ""))
            )
            return {"ok": True, "cleared_order_count": count}
        if operation == "preview_discard_current_order":
            if self._coordinator is None:
                raise RuntimeError("MES order discard is not available")
            preview = self._coordinator.preview_current_order_discard()  # type: ignore[attr-defined]
            return {"ok": True, "preview": preview}
        if operation == "discard_current_order":
            if self._coordinator is None:
                raise RuntimeError("MES order discard is not available")
            result = self._coordinator.discard_current_order(  # type: ignore[attr-defined]
                str(request.get("customer_order_id", "")),
                str(request.get("reason", "")),
            )
            return {"ok": True, "result": result}
        if operation == "start_production":
            if self._coordinator is not None:
                result = self._coordinator.start_production(
                    str(request.get("profile", "MULTI_VARIANT"))
                )  # type: ignore[attr-defined]
                return {"ok": True, **result}
            engine.start()  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value}
        if operation == "stop":
            engine.stop()  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value}
        if operation == "force_stop":
            reason = str(request.get("reason", "operator force stop"))
            interruptions = engine.force_stop(reason)  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value, "interrupted": len(interruptions)}
        if operation == "reset":
            engine.reset()  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value}
        if operation == "pause":
            engine.hold()  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value}
        if operation == "resume":
            machine_id = request.get("machine_id")
            engine.resume(None if machine_id is None else str(machine_id))  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value}
        if operation == "pause_machine":
            engine.pause_machine(str(request["machine_id"]))  # type: ignore[attr-defined]
            return {"ok": True, "status": engine.status.value}
        if operation == "set_simulation_speed":
            speed = engine.set_simulation_speed(float(request["speed"]))  # type: ignore[attr-defined]
            return {"ok": True, "speed": speed}
        if operation == "set_auto_demo_mode":
            from lampline.core.settings import SimulationSettingsStore

            enabled = bool(request["enabled"])
            SimulationSettingsStore(self._database).set_demo_mode(enabled)
            engine.set_auto_demo_mode(enabled)  # type: ignore[attr-defined]
            return {"ok": True, "auto_demo_mode": enabled}
        if operation == "acknowledge_fault":
            engine.fault_manager.acknowledge_fault(  # type: ignore[attr-defined]
                str(request["fault_id"]), str(request["actor_id"])
            )
            return {"ok": True}
        if operation == "resolve_fault":
            engine.fault_manager.resolve_fault(  # type: ignore[attr-defined]
                str(request["fault_id"]),
                str(request["actor_id"]),
                inspection_notes=str(request.get("inspection_notes", "")),
                disposition=str(request.get("disposition", "")),
            )
            return {"ok": True}
        if operation == "close_notification":
            engine.fault_manager.close_notification(  # type: ignore[attr-defined]
                str(request["fault_id"]), str(request["actor_id"])
            )
            return {"ok": True}
        if operation == "resume_after_resolution":
            engine.fault_manager.resume_after_resolution(  # type: ignore[attr-defined]
                str(request["fault_id"]), str(request["actor_id"])
            )
            return {"ok": True}
        if operation == "submit_component_inspection":
            inspection = engine.submit_component_inspection(  # type: ignore[attr-defined]
                str(request["batch_id"]),
                str(request["outcome"]),
                defect_description=str(request.get("defect_description", "")),
                defect_reason=str(request.get("defect_reason", "")),
                repairable=request.get("repairable"),
            )
            return {"ok": True, "inspection_id": inspection.inspection_id}
        if operation == "complete_component_rework":
            rework = engine.complete_component_rework(  # type: ignore[attr-defined]
                str(request["batch_id"]),
                str(request["repair_actions"]),
            )
            return {"ok": True, "rework_id": rework.rework_id}
        if operation == "submit_final_test_results":
            from lampline.core.settings import default_final_test_results
            from lampline.production.final_testing import OperationTestResult

            order_id = str(request["order_id"])
            outcome = str(request["outcome"])
            order = engine.get_order(order_id)  # type: ignore[attr-defined]
            if order is None:
                raise ValueError(f"unknown order: {order_id}")
            raw_results = request.get("operation_results")
            if isinstance(raw_results, dict):
                op_results = {
                    name: OperationTestResult(
                        measured_values=dict(val.get("measured_values", {})),
                        passed=bool(val.get("passed", outcome == "PASS")),
                        defect_reason=str(val.get("defect_reason", "")),
                    )
                    for name, val in raw_results.items()
                }
            else:
                op_results = default_final_test_results(order.variant)
                if outcome != "PASS":
                    first_key = next(iter(op_results))
                    op_results[first_key] = OperationTestResult(
                        measured_values=dict(op_results[first_key].measured_values),
                        passed=False,
                        defect_reason=str(request.get("defect_reason", "operator failed")),
                    )
            record = engine.submit_final_test_results(  # type: ignore[attr-defined]
                order_id,
                op_results,
                outcome,
                defect_reason=str(request.get("defect_reason", "")),
            )
            return {"ok": True, "test_id": record.test_id}
        if operation == "resubmit_after_final_rework":
            lamp_id = engine.resubmit_after_final_rework(str(request["order_id"]))  # type: ignore[attr-defined]
            return {"ok": True, "lamp_id": lamp_id}
        if operation == "snapshot":
            from lampline.core.snapshot import build_engine_snapshot

            return {"ok": True, "snapshot": build_engine_snapshot(self._database, engine)}
        raise ValueError(f"unknown control operation: {operation}")

    def _dispatch_release(self, request: dict[str, object]) -> dict[str, object]:
        future: Future[dict[str, object]] = Future()
        self.release_requested.emit(request, future)
        try:
            return future.result(timeout=_ENGINE_DISPATCH_TIMEOUT_SECONDS)
        except TimeoutError as error:
            raise EngineUnavailableError(
                "production engine is busy and did not acknowledge the release request"
            ) from error

    @Slot(object, object)
    def _handle_release_on_engine_thread(
        self, request: object, future: object
    ) -> None:
        if not isinstance(future, Future) or not isinstance(request, dict):
            return
        try:
            response = self._release(request)
        except Exception as error:
            self.request_failed.emit(str(error))
            response = {"ok": False, "error": str(error)}
        future.set_result(response)

    def _release(self, request: dict[str, object]) -> dict[str, object]:
        request_id = request.get("request_id")
        variant_value = request.get("variant")
        quantity = request.get("quantity")
        shipping = request.get("shipping_information")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("release request ID must be a non-empty string")
        if len(request_id) > 255:
            raise ValueError("release request ID exceeds 255 characters")
        if not isinstance(variant_value, str):
            raise ValueError("release request variant must be a string")
        variant = LampVariant(variant_value)
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("release request quantity must be a positive integer")
        if not isinstance(shipping, dict) or not shipping:
            raise ValueError("release request shipping information must be an object")

        payload = {
            "variant": variant.value,
            "quantity": quantity,
            "shipping_information": shipping,
        }
        payload_json = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        now = datetime.now(timezone.utc).isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json, status, response_json "
                "FROM engine_release_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is not None and row["payload_json"] != payload_json:
                raise EngineRequestConflictError(
                    "release request ID was already used with a different payload"
                )
            if row is None:
                connection.execute(
                    """
                    INSERT INTO engine_release_requests
                        (request_id, payload_json, status, created_at, updated_at)
                    VALUES (?, ?, 'PENDING', ?, ?)
                    """,
                    (request_id, payload_json, now, now),
                )
            elif row["status"] == "ACKNOWLEDGED":
                result = json.loads(row["response_json"])
                result.update(
                    {"ok": True, "request_id": request_id, "duplicate": True}
                )
                return result
            elif row["status"] == "REJECTED":
                return {
                    "ok": False,
                    "request_id": request_id,
                    "status": "REJECTED",
                    "error": "release request was previously rejected",
                }

        try:
            engine_order_ids = self._engine.request_production(
                variant,
                quantity,
                shipping_information=shipping,
                request_key=request_id,
            )
        except (TypeError, ValueError) as error:
            self._set_request_state(request_id, "REJECTED", error=str(error))
            return {
                "ok": False,
                "request_id": request_id,
                "status": "REJECTED",
                "error": str(error),
            }
        except Exception as error:
            self.request_failed.emit(str(error))
            return {
                "ok": False,
                "request_id": request_id,
                "status": "PENDING",
                "error": f"release remains pending: {error}",
            }

        result = {"engine_order_ids": list(engine_order_ids)}
        self._set_request_state(
            request_id,
            "ACKNOWLEDGED",
            response=result,
        )
        return {
            "ok": True,
            "request_id": request_id,
            "status": "ACKNOWLEDGED",
            **result,
        }

    def _set_request_state(
        self,
        request_id: str,
        status: str,
        *,
        response: dict[str, object] | None = None,
        error: str | None = None,
    ) -> None:
        with self._database.transaction() as connection:
            connection.execute(
                """
                UPDATE engine_release_requests
                SET status = ?, response_json = ?, error_message = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (
                    status,
                    None
                    if response is None
                    else json.dumps(
                        response, sort_keys=True, separators=(",", ":")
                    ),
                    error,
                    datetime.now(timezone.utc).isoformat(),
                    request_id,
                ),
            )


class ProductionEngineClient:
    """Persist release intent and communicate only with the engine IPC endpoint."""

    def __init__(
        self,
        database: Database,
        *,
        timeout_ms: int = 15_000,
    ) -> None:
        if timeout_ms <= 0:
            raise ValueError("IPC timeout must be positive")
        self._database = database
        self.timeout_ms = timeout_ms

    def get_status(self) -> str:
        response = self._exchange(
            {"operation": "status", "request_id": str(uuid4())}
        )
        status = response.get("status")
        if not isinstance(status, str):
            raise EngineUnavailableError("engine returned an invalid status response")
        return status

    def send_control(
        self,
        operation: str,
        *,
        request_id: str | None = None,
        **params: object,
    ) -> dict[str, object]:
        """Send an authenticated control operation to the authoritative engine."""

        response = self._exchange(
            {
                "operation": operation,
                "request_id": request_id or str(uuid4()),
                **params,
            }
        )
        if not response.get("ok"):
            raise RuntimeError(str(response.get("error", f"{operation} failed")))
        return response

    def start_production(
        self, profile: str = "MULTI_VARIANT"
    ) -> dict[str, object]:
        return self.send_control("start_production", profile=profile)

    def stop(self) -> dict[str, object]:
        return self.send_control("stop")

    def force_stop(self, reason: str = "operator force stop") -> dict[str, object]:
        return self.send_control("force_stop", reason=reason)

    def reset(self) -> dict[str, object]:
        return self.send_control("reset")

    def order_clear_status(self) -> dict[str, object]:
        return self.send_control("inspect_order_clear")

    def clear_previous_orders(self, confirmation: str) -> int:
        response = self.send_control(
            "clear_previous_orders", confirmation=confirmation
        )
        count = response.get("cleared_order_count")
        if not isinstance(count, int) or count < 0:
            raise EngineUnavailableError(
                "engine returned an invalid clear-orders response"
            )
        return count

    def preview_current_order_discard(self) -> dict[str, object] | None:
        response = self.send_control("preview_discard_current_order")
        preview = response.get("preview")
        if preview is not None and not isinstance(preview, dict):
            raise EngineUnavailableError(
                "engine returned an invalid discard preview"
            )
        return preview

    def discard_current_order(
        self, customer_order_id: str, reason: str
    ) -> dict[str, object]:
        response = self.send_control(
            "discard_current_order",
            customer_order_id=customer_order_id,
            reason=reason,
        )
        result = response.get("result")
        if not isinstance(result, dict):
            raise EngineUnavailableError("engine returned an invalid discard result")
        return result

    def pause(self) -> dict[str, object]:
        return self.send_control("pause")

    def resume(self, machine_id: str | None = None) -> dict[str, object]:
        return self.send_control("resume", machine_id=machine_id)

    def pause_machine(self, machine_id: str) -> dict[str, object]:
        return self.send_control("pause_machine", machine_id=machine_id)

    def set_simulation_speed(self, speed: float) -> dict[str, object]:
        return self.send_control("set_simulation_speed", speed=float(speed))

    def set_auto_demo_mode(self, enabled: bool) -> dict[str, object]:
        return self.send_control("set_auto_demo_mode", enabled=bool(enabled))

    def get_snapshot(self) -> dict[str, object]:
        response = self.send_control("snapshot")
        snapshot = response.get("snapshot")
        if not isinstance(snapshot, dict):
            raise EngineUnavailableError("engine returned an invalid snapshot")
        return snapshot

    def request_production(
        self,
        variant: LampVariant | str,
        quantity: int = 1,
        *,
        shipping_information: Mapping[str, object],
        request_key: str | None = None,
    ) -> tuple[str, ...]:
        if not isinstance(request_key, str) or not request_key.strip():
            raise ValueError("a persisted request_key is required for remote release")
        if len(request_key) > 255:
            raise ValueError("request_key exceeds 255 characters")
        try:
            lamp_variant = (
                variant if isinstance(variant, LampVariant) else LampVariant(variant)
            )
        except ValueError as error:
            raise ValueError(f"unknown lamp variant: {variant}") from error
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError("production quantity must be a positive integer")
        if not isinstance(shipping_information, Mapping) or not shipping_information:
            raise ValueError("shipping information must be a non-empty mapping")
        shipping = dict(shipping_information)
        payload = {
            "variant": lamp_variant.value,
            "quantity": quantity,
            "shipping_information": shipping,
        }
        payload_json = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        now = datetime.now(timezone.utc).isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json, status, response_json, error_message "
                "FROM engine_release_requests WHERE request_id = ?",
                (request_key,),
            ).fetchone()
            if row is not None and row["payload_json"] != payload_json:
                raise EngineRequestConflictError(
                    "request_key was already used with a different release payload"
                )
            if row is None:
                connection.execute(
                    """
                    INSERT INTO engine_release_requests
                        (request_id, payload_json, status, created_at, updated_at)
                    VALUES (?, ?, 'PENDING', ?, ?)
                    """,
                    (request_key, payload_json, now, now),
                )
            elif row["status"] == "ACKNOWLEDGED":
                result = json.loads(row["response_json"])
                return tuple(result["engine_order_ids"])
            elif row["status"] == "REJECTED":
                raise EngineRequestConflictError(
                    row["error_message"] or "release request was rejected"
                )

        response = self._exchange(
            {
                "operation": "release",
                "request_id": request_key,
                **payload,
            }
        )
        if not response.get("ok"):
            status = response.get("status")
            message = str(response.get("error", "release request failed"))
            if status == "PENDING":
                raise EngineRequestPendingError(message)
            if status == "REJECTED":
                raise EngineRequestConflictError(message)
            raise EngineUnavailableError(message)
        engine_order_ids = response.get("engine_order_ids")
        if not isinstance(engine_order_ids, list) or not all(
            isinstance(order_id, str) for order_id in engine_order_ids
        ):
            raise EngineUnavailableError("engine returned invalid release acknowledgement")
        return tuple(engine_order_ids)

    def resubmit_request(self, request_id: str) -> tuple[str, ...]:
        """Retry a persisted request, even if its acknowledgement was lost."""

        with self._database.read_connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM engine_release_requests "
                "WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown persisted release request")
        payload = json.loads(row["payload_json"])
        response = self._exchange(
            {"operation": "release", "request_id": request_id, **payload}
        )
        if not response.get("ok"):
            raise EngineRequestPendingError(
                str(response.get("error", "release request remains pending"))
            )
        return tuple(response["engine_order_ids"])

    def _exchange(self, request: dict[str, object]) -> dict[str, object]:
        with self._database.read_connection() as connection:
            endpoint = connection.execute(
                "SELECT host, port, token FROM engine_control_endpoint "
                "WHERE singleton_id = 1"
            ).fetchone()
        if endpoint is None:
            raise EngineUnavailableError(
                "authoritative production engine is unavailable (no endpoint registered)"
            )

        message = {
            **request,
            "token": endpoint["token"],
        }
        encoded = (
            json.dumps(message, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")
        if len(encoded) > _MAX_MESSAGE_BYTES:
            raise ValueError("IPC request exceeds the size limit")

        try:
            with socket.create_connection(
                (endpoint["host"], endpoint["port"]),
                timeout=self.timeout_ms / 1000,
            ) as connection:
                connection.settimeout(self.timeout_ms / 1000)
                connection.sendall(encoded)
                response_buffer = bytearray()
                while b"\n" not in response_buffer:
                    chunk = connection.recv(4096)
                    if not chunk:
                        raise EngineUnavailableError(
                            "production engine disconnected before acknowledging the request"
                        )
                    response_buffer.extend(chunk)
                    if len(response_buffer) > _MAX_MESSAGE_BYTES:
                        raise EngineUnavailableError(
                            "production-engine response exceeds the size limit"
                        )
        except (OSError, TimeoutError) as error:
            raise EngineUnavailableError(
                f"authoritative production engine unavailable: {error}"
            ) from error

        line, trailing = bytes(response_buffer).split(b"\n", 1)
        if trailing:
            raise EngineUnavailableError(
                "production engine returned multiple IPC responses"
            )
        try:
            response = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise EngineUnavailableError(
                "production engine returned malformed IPC data"
            ) from error
        if not isinstance(response, dict):
            raise EngineUnavailableError("engine returned an invalid IPC response")
        return response


class MESProductionGateway:
    """Expose database-backed MES services and remote engine operations."""

    def __init__(self, database: Database, client: ProductionEngineClient) -> None:
        self.database = database
        self.client = client
        self.configuration = PRODUCTION_CONFIGURATION
        self.inventory = InventoryManager(database, configuration=self.configuration)
        self.quality = QualityControl(database, self.configuration)
        self.rework = ReworkManager(database)
        self.final_testing = FinalTesting(database, self.configuration)

    @property
    def status(self) -> EngineStatus:
        try:
            return EngineStatus(self.client.get_status())
        except ValueError as error:
            raise EngineUnavailableError(
                "production engine returned an unknown status"
            ) from error

    def request_production(
        self,
        variant: LampVariant | str,
        quantity: int = 1,
        *,
        shipping_information: Mapping[str, object],
        request_key: str | None = None,
    ) -> tuple[str, ...]:
        return self.client.request_production(
            variant,
            quantity,
            shipping_information=shipping_information,
            request_key=request_key,
        )
