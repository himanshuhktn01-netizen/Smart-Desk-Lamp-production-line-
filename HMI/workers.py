"""Worker-thread ownership for the database, engine, and fault services."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QElapsedTimer, QObject, QThread, QTimer, Signal, Slot

from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.engine_host import ensure_engine_host
from lampline.core.engine_ipc import (
    EngineControlServer,
    EngineInstanceLock,
    ProductionEngineClient,
)
from lampline.core.notifications import FactoryNotificationService
from lampline.core.settings import SimulationSettingsStore
from lampline.core.snapshot import build_engine_snapshot
from lampline.production.fault_manager import AuthorizationCheck, FaultManager
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


@dataclass
class RuntimeServices:
    """Services created and accessed only on the HMI worker thread."""

    database: Database
    engine: ProductionEngine
    fault_manager: FaultManager
    engine_control_server: EngineControlServer | None = None
    engine_lock: EngineInstanceLock | None = None


@dataclass
class RemoteRuntimeServices:
    """IPC-backed HMI services connected to the authoritative Engine Host."""

    database: Database
    engine_client: ProductionEngineClient
    fault_manager: FaultManager
    database_path: Path


RuntimeFactory = Callable[[], RuntimeServices | RemoteRuntimeServices]


def create_shared_hmi_services(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    *,
    fault_authorize: AuthorizationCheck | None = None,
) -> RemoteRuntimeServices:
    """Connect to (or start) the shared authoritative Engine Host for Normal HMI."""

    resolved = Path(database_path).resolve()
    database = Database(resolved)
    try:
        client = ensure_engine_host(resolved, database=database)
        assert client is not None
        fault_manager = FaultManager(database, authorize=fault_authorize)
    except Exception:
        database.close()
        raise
    return RemoteRuntimeServices(database, client, fault_manager, resolved)


def create_runtime_services(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    *,
    fault_authorize: AuthorizationCheck | None = None,
) -> RuntimeServices:
    """Construct persistent services; call this only from the worker thread."""

    engine_lock = EngineInstanceLock(database_path)
    engine_lock.acquire()
    database: Database | None = None
    engine_control_server: EngineControlServer | None = None
    try:
        database = Database(database_path)
        engine = ProductionEngine(database, fault_authorize=fault_authorize)
        fault_manager = engine.fault_manager
        engine_control_server = EngineControlServer(database, engine)
        engine_control_server.listen()
    except Exception:
        try:
            if engine_control_server is not None:
                engine_control_server.close()
        finally:
            try:
                if database is not None:
                    database.close()
            finally:
                engine_lock.release()
        raise
    return RuntimeServices(
        database,
        engine,
        fault_manager,
        engine_control_server,
        engine_lock,
    )


class HMIWorker(QObject):
    """Own and operate all database-backed services on its QThread."""

    snapshot_ready = Signal(object)
    error_occurred = Signal(str)
    operation_completed = Signal(str)
    order_clear_preflight_ready = Signal(object)
    orders_cleared = Signal(int)
    closed = Signal()

    def __init__(
        self,
        runtime_factory: RuntimeFactory,
        *,
        interval_ms: int = 250,
    ) -> None:
        super().__init__()
        self._runtime_factory = runtime_factory
        self._interval_ms = interval_ms
        self._services: RuntimeServices | None = None
        self._timer: QTimer | None = None
        self._elapsed_timer: QElapsedTimer | None = None
        self._closed = False

    @Slot()
    def initialize(self) -> None:
        """Create services and timer after the worker enters its thread."""

        try:
            self._services = self._runtime_factory()
            self._timer = QTimer(self)
            self._timer.setInterval(self._interval_ms)
            self._timer.timeout.connect(self._on_tick)
            self._timer.start()
            self._elapsed_timer = QElapsedTimer()
            self._elapsed_timer.start()
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"Unable to initialize production services: {error}")

    @Slot()
    def refresh(self) -> None:
        """Publish a fresh immutable-by-convention data snapshot."""

        self._publish_snapshot()

    @Slot(str, object)
    def dispatch(self, action: str, arguments: object) -> None:
        """Execute one approved UI action in the worker thread."""

        services = self._services
        if services is None:
            self.error_occurred.emit("Production services are not available.")
            return
        args = arguments if isinstance(arguments, tuple) else ()
        try:
            if action == "inspect_order_clear":
                if isinstance(services, RemoteRuntimeServices):
                    result = services.engine_client.order_clear_status()
                else:
                    count, blockers = services.engine.order_clear_status()
                    result = {"order_count": count, "blockers": blockers}
                self.order_clear_preflight_ready.emit(result)
                return
            if action == "clear_previous_orders":
                confirmation = str(args[0]) if args else ""
                count = (
                    services.engine_client.clear_previous_orders(confirmation)
                    if isinstance(services, RemoteRuntimeServices)
                    else services.engine.clear_previous_orders(confirmation)
                )
                self.orders_cleared.emit(count)
            elif isinstance(services, RemoteRuntimeServices):
                self._dispatch_remote(services, action, args)
            else:
                engine = services.engine
                if action in {"start", "start_production"}:
                    from lampline.core.auto_production import (
                        AutoProductionCoordinator,
                        ProductionProfile,
                    )
                    from lampline.mes import MESService

                    AutoProductionCoordinator(
                        engine, MESService(services.database, engine)
                    ).start_production(ProductionProfile.BASIC_ONLY)
                elif action == "stop":
                    engine.stop()
                elif action == "force_stop":
                    engine.force_stop(*args)
                elif action == "reset":
                    engine.reset()
                elif action == "set_simulation_speed":
                    engine.set_simulation_speed(*args)
                elif action == "set_auto_demo_mode":
                    enabled = bool(args[0])
                    SimulationSettingsStore(services.database).set_demo_mode(enabled)
                    engine.set_auto_demo_mode(enabled)
                elif action == "acknowledge_notifications":
                    FactoryNotificationService(services.database).acknowledge_all()
                elif action == "pause":
                    engine.hold()
                elif action == "resume":
                    engine.resume()
                elif action == "pause_machine":
                    engine.pause_machine(*args)
                elif action == "resume_machine":
                    engine.resume(*args)
                elif action == "acknowledge_fault":
                    services.fault_manager.acknowledge_fault(*args)
                elif action == "resolve_fault":
                    services.fault_manager.resolve_fault(
                        args[0],
                        args[1],
                        inspection_notes=args[2],
                        disposition=args[3],
                    )
                elif action == "close_notification":
                    services.fault_manager.close_notification(*args)
                elif action == "resume_after_resolution":
                    services.fault_manager.resume_after_resolution(*args)
                else:
                    raise ValueError(f"Unknown HMI action: {action}")
            self.operation_completed.emit(action)
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"{action.replace('_', ' ').title()} failed: {error}")

    @staticmethod
    def _dispatch_remote(
        services: RemoteRuntimeServices,
        action: str,
        args: tuple[object, ...],
    ) -> None:
        client = services.engine_client
        if action in {"start", "start_production"}:
            client.start_production("BASIC_ONLY")
        elif action == "stop":
            client.stop()
        elif action == "force_stop":
            client.force_stop(str(args[0]) if args else "operator force stop")
        elif action == "reset":
            client.reset()
        elif action == "set_simulation_speed":
            client.set_simulation_speed(float(args[0]))
        elif action == "set_auto_demo_mode":
            client.set_auto_demo_mode(bool(args[0]))
        elif action == "acknowledge_notifications":
            FactoryNotificationService(services.database).acknowledge_all()
        elif action == "pause":
            client.pause()
        elif action == "resume":
            client.resume()
        elif action == "pause_machine":
            client.pause_machine(str(args[0]))
        elif action == "resume_machine":
            client.resume(str(args[0]))
        elif action == "acknowledge_fault":
            client.send_control(
                "acknowledge_fault", fault_id=args[0], actor_id=args[1]
            )
        elif action == "resolve_fault":
            client.send_control(
                "resolve_fault",
                fault_id=args[0],
                actor_id=args[1],
                inspection_notes=args[2],
                disposition=args[3],
            )
        elif action == "close_notification":
            client.send_control(
                "close_notification", fault_id=args[0], actor_id=args[1]
            )
        elif action == "resume_after_resolution":
            client.send_control(
                "resume_after_resolution", fault_id=args[0], actor_id=args[1]
            )
        else:
            raise ValueError(f"Unknown HMI action: {action}")

    @Slot()
    def shutdown(self) -> None:
        """Close worker-owned services only after production has stopped."""

        if self._closed:
            self.closed.emit()
            return
        services = self._services
        if (
            services is not None
            and isinstance(services, RuntimeServices)
            and services.engine.status is not EngineStatus.STOPPED
        ):
            self.error_occurred.emit(
                "Safe shutdown refused: production must reach STOPPED first."
            )
            return
        self._closed = True
        if self._timer is not None:
            self._timer.stop()
        if services is not None:
            if isinstance(services, RuntimeServices):
                try:
                    if services.engine_control_server is not None:
                        services.engine_control_server.close()
                except Exception as error:
                    self.error_occurred.emit(
                        f"Production-engine IPC close failed: {error}"
                    )
                try:
                    services.database.close()
                except Exception as error:
                    self.error_occurred.emit(f"Database close failed: {error}")
                finally:
                    if services.engine_lock is not None:
                        services.engine_lock.release()
            else:
                try:
                    services.database.close()
                except Exception as error:
                    self.error_occurred.emit(f"Database close failed: {error}")
        self.closed.emit()
        thread = self.thread()
        if isinstance(thread, QThread):
            thread.quit()

    def _on_tick(self) -> None:
        services = self._services
        if services is None:
            return
        try:
            if isinstance(services, RemoteRuntimeServices):
                self._publish_snapshot()
                return
            elapsed = (
                self._interval_ms / 1000
                if self._elapsed_timer is None
                else self._elapsed_timer.restart() / 1000
            )
            status = services.engine.status
            if status in (EngineStatus.RUNNING, EngineStatus.STOPPING):
                services.engine.advance(elapsed)
            self._publish_snapshot()
        except Exception as error:
            self.error_occurred.emit(f"Production update failed: {error}")

    def _publish_snapshot(self) -> None:
        services = self._services
        if services is None:
            return
        try:
            if isinstance(services, RemoteRuntimeServices):
                snapshot = services.engine_client.get_snapshot()
                snapshot["faults"] = tuple(
                    services.fault_manager.list_faults(active_only=False)
                )
                self.snapshot_ready.emit(snapshot)
            else:
                self.snapshot_ready.emit(self._make_snapshot(services))
        except Exception as error:
            self.error_occurred.emit(f"Unable to read production data: {error}")

    @staticmethod
    def _make_snapshot(services: RuntimeServices) -> dict[str, object]:
        """Build a value-only view without exposing services to the GUI thread."""

        snapshot = build_engine_snapshot(services.database, services.engine)
        snapshot["faults"] = tuple(services.fault_manager.list_faults(active_only=False))
        return snapshot
