"""Authoritative background Engine Host process and discovery client."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional
from uuid import uuid4

from PySide6.QtCore import (
    QCoreApplication,
    QElapsedTimer,
    QLockFile,
    QObject,
    QTimer,
    Slot,
)

from lampline.core.auto_production import AutoProductionCoordinator
from lampline.core.demo_bootstrap import DemoInventoryService
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.machine import RuntimeJobStatus
from lampline.core.engine_ipc import (
    EngineControlServer,
    EngineInstanceLock,
    EngineUnavailableError,
    ProductionEngineClient,
)
from lampline.core.settings import SimulationSettingsStore
from lampline.mes import MESService
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


def _host_logger(database_path: Path) -> logging.Logger:
    """Configure one durable rotating log beside the selected database."""

    log_path = database_path.parent / "logs" / "engine-host.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("lampline.engine_host")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not any(
        isinstance(handler, RotatingFileHandler)
        and Path(handler.baseFilename).resolve() == log_path.resolve()
        for handler in logger.handlers
    ):
        handler = RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s pid=%(process)d %(message)s"
            )
        )
        logger.addHandler(handler)
    return logger


def _close_host_logger(logger: logging.Logger, database_path: Path) -> None:
    log_path = (database_path.parent / "logs" / "engine-host.log").resolve()
    for handler in tuple(logger.handlers):
        if (
            isinstance(handler, RotatingFileHandler)
            and Path(handler.baseFilename).resolve() == log_path
        ):
            logger.removeHandler(handler)
            handler.flush()
            handler.close()


class EngineHostRunner(QObject):
    """Own the single authoritative ProductionEngine, MESService, and IPC server."""

    def __init__(
        self,
        database_path: str | Path = DEFAULT_DATABASE_PATH,
        *,
        tick_interval_ms: int = 250,
    ) -> None:
        super().__init__()
        self.database_path = Path(database_path).resolve()
        self.instance_id = str(uuid4())
        self.logger = _host_logger(self.database_path)
        self.tick_interval_ms = tick_interval_ms
        self.engine_lock = EngineInstanceLock(self.database_path)
        self.engine_lock.acquire()
        self.database: Database | None = None
        self.engine: ProductionEngine | None = None
        self.mes: MESService | None = None
        self.coordinator: AutoProductionCoordinator | None = None
        self.control_server: EngineControlServer | None = None
        self._timer: QTimer | None = None
        self._elapsed: QElapsedTimer | None = None
        self._shutdown_logged = False
        self._coordinator_failure_count = 0
        self._coordinator_retry_at = 0.0
        self._coordinator_retry_delay_seconds = 0.5

        try:
            self.logger.info(
                "Engine Host startup instance_id=%s database=%s",
                self.instance_id,
                self.database_path,
            )
            self.database = Database(self.database_path)
            settings = SimulationSettingsStore(self.database).get_settings()
            self.engine = ProductionEngine(
                self.database,
                auto_demo_mode=settings.auto_demo_mode,
            )
            with self.database.read_connection() as connection:
                bootstrap = connection.execute(
                    "SELECT initialized FROM inventory_bootstrap_state "
                    "WHERE singleton_id = 1"
                ).fetchone()
            if settings.auto_demo_mode and bootstrap is None:
                DemoInventoryService(
                    self.database,
                    self.engine.inventory,
                    self.engine.final_testing,
                    clock=self.engine._clock,
                ).ensure_initialized()
            self.mes = MESService(self.database, self.engine)
            self.coordinator = AutoProductionCoordinator(self.engine, self.mes)
            self.control_server = EngineControlServer(
                self.database,
                self.engine,
                coordinator=self.coordinator,
            )
            self.control_server.listen()
            with self.database.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO engine_host_process (singleton_id, pid, started_at)
                    VALUES (1, ?, ?)
                    ON CONFLICT(singleton_id) DO UPDATE SET
                        pid = excluded.pid,
                        started_at = excluded.started_at
                    """,
                    (os.getpid(), datetime.now(timezone.utc).isoformat()),
                )
            self._record_engine_recovery_if_needed()
            self.logger.info(
                "Engine Host ready instance_id=%s pid=%s engine_status=%s "
                "auto_demo_mode=%s auto_demo_orders=%s "
                "auto_inventory_replenishment=%s auto_qc=%s auto_final_test=%s "
                "recovery_events=%s",
                self.instance_id,
                os.getpid(),
                self.engine.status.value,
                settings.auto_demo_mode,
                settings.auto_demo_orders,
                settings.auto_inventory_replenishment,
                settings.auto_qc,
                settings.auto_final_test,
                self._recent_recovery_events(),
            )
        except Exception:
            self.logger.exception(
                "Engine Host startup failed instance_id=%s database=%s",
                self.instance_id,
                self.database_path,
            )
            try:
                self.shutdown("startup failure")
            except Exception:
                self.logger.exception(
                    "Engine Host cleanup after startup failure also failed "
                    "instance_id=%s",
                    self.instance_id,
                )
            raise

    def start_loop(self) -> None:
        self._timer = QTimer(self)
        self._timer.setInterval(self.tick_interval_ms)
        self._timer.timeout.connect(self._on_tick)
        self._elapsed = QElapsedTimer()
        self._elapsed.start()
        self._timer.start()

    @Slot()
    def _on_tick(self) -> None:
        if self.engine is None or self.coordinator is None:
            return
        elapsed = (
            self.tick_interval_ms / 1000.0
            if self._elapsed is None
            else self._elapsed.restart() / 1000.0
        )
        if self.engine.status in (EngineStatus.RUNNING, EngineStatus.STOPPING):
            try:
                self.engine.advance(elapsed)
            except Exception as error:
                self.logger.exception(
                    "Engine tick failed instance_id=%s elapsed_seconds=%s context=%s",
                    self.instance_id,
                    elapsed,
                    self._runtime_context(),
                )
                self._halt_after_engine_failure(error, elapsed)
                return
        if time.monotonic() < self._coordinator_retry_at:
            return
        try:
            self.coordinator.on_tick()
        except Exception as error:
            self.logger.exception(
                "Production coordinator tick failed instance_id=%s "
                "elapsed_seconds=%s retry_attempt=%s context=%s",
                self.instance_id,
                elapsed,
                self._coordinator_failure_count + 1,
                self._runtime_context(),
            )
            self._handle_coordinator_failure(error)
        else:
            self._handle_coordinator_success()

    def _runtime_context(self) -> dict[str, object]:
        if self.engine is None:
            return {"engine_status": "UNAVAILABLE", "active_jobs": []}
        active_jobs = [
            {
                "machine_id": machine_id,
                "job_id": job.job_id,
                "order_id": job.order_id,
                "status": job.status.value,
            }
            for station in self.engine.configuration.stations
            for machine_id in (station.machine_id,)
            for job in self.engine.machine_jobs(machine_id)
            if job.status in {
                RuntimeJobStatus.RUNNING,
                RuntimeJobStatus.PAUSED,
            }
        ]
        return {
            "engine_status": self.engine.status.value,
            "active_jobs": active_jobs,
        }

    def _recent_recovery_events(self) -> list[dict[str, object]]:
        if self.database is None:
            return []
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT event_type, details_json FROM factory_events
                WHERE event_type IN (
                    'machine.work_recovered', 'machine.work_interrupted',
                    'production.order_aborted', 'system.engine_execution_failed',
                    'system.engine_recovered', 'system.coordinator_failed',
                    'system.coordinator_recovered'
                )
                ORDER BY timestamp DESC LIMIT 20
                """
            ).fetchall()
        return [
            {
                "event_type": row["event_type"],
                "details": row["details_json"],
            }
            for row in rows
        ]

    def _handle_coordinator_failure(self, error: Exception) -> None:
        self._coordinator_failure_count += 1
        self._coordinator_retry_delay_seconds = min(
            0.5 * (2 ** min(self._coordinator_failure_count - 1, 6)),
            30.0,
        )
        self._coordinator_retry_at = (
            time.monotonic() + self._coordinator_retry_delay_seconds
        )
        self._record_host_event(
            "system.coordinator_failed",
            {
                "attempt": self._coordinator_failure_count,
                "error_type": type(error).__name__,
                "message": str(error),
                "retry_in_seconds": self._coordinator_retry_delay_seconds,
                "engine_status": (
                    "UNAVAILABLE" if self.engine is None else self.engine.status.value
                ),
            },
        )

    def _handle_coordinator_success(self) -> None:
        if self._coordinator_failure_count == 0:
            return
        failures = self._coordinator_failure_count
        self._coordinator_failure_count = 0
        self._coordinator_retry_at = 0.0
        self._coordinator_retry_delay_seconds = 0.5
        self._record_host_event(
            "system.coordinator_recovered",
            {"failed_attempts": failures},
        )
        self.logger.info(
            "Production coordinator recovered instance_id=%s failed_attempts=%s",
            self.instance_id,
            failures,
        )

    def _halt_after_engine_failure(
        self, error: Exception, elapsed_seconds: float
    ) -> None:
        if self._timer is not None:
            self._timer.stop()
        self._record_host_event(
            "system.engine_execution_failed",
            {
                "error_type": type(error).__name__,
                "message": str(error),
                "elapsed_seconds": elapsed_seconds,
                "engine_status": (
                    "UNAVAILABLE" if self.engine is None else self.engine.status.value
                ),
                "runtime_context": self._runtime_context(),
                "recovery": "Engine Host restart recovery required; no force-stop issued.",
            },
        )
        self.logger.critical(
            "Engine execution halted for safe restart recovery; no force-stop issued "
            "instance_id=%s context=%s",
            self.instance_id,
            self._runtime_context(),
        )
        application = QCoreApplication.instance()
        if application is not None:
            application.quit()

    def _record_host_event(
        self, event_type: str, details: dict[str, object]
    ) -> None:
        if self.engine is None:
            return
        try:
            self.engine._record_event(event_type, details)
        except Exception:
            self.logger.exception(
                "Could not persist Engine Host diagnostic event=%s instance_id=%s",
                event_type,
                self.instance_id,
            )

    def _record_engine_recovery_if_needed(self) -> None:
        if self.database is None:
            return
        with self.database.read_connection() as connection:
            event = connection.execute(
                """
                SELECT event_id, event_type FROM factory_events
                WHERE event_type IN (
                    'system.engine_execution_failed', 'system.engine_recovered'
                )
                ORDER BY rowid DESC LIMIT 1
                """
            ).fetchone()
        if event is not None and event["event_type"] == (
            "system.engine_execution_failed"
        ):
            self._record_host_event(
                "system.engine_recovered",
                {
                    "source_event_id": str(event["event_id"]),
                    "recovery": "Engine Host startup reconciliation completed.",
                },
            )

    def shutdown(self, reason: str = "requested shutdown") -> None:
        errors: list[Exception] = []
        if self._timer is not None:
            self._timer.stop()
        if self.control_server is not None:
            try:
                self.control_server.close()
            except Exception as error:
                errors.append(error)
                self.logger.exception(
                    "Engine Host IPC shutdown failed instance_id=%s",
                    self.instance_id,
                )
            finally:
                self.control_server = None
        if self.database is not None:
            try:
                self.database.close()
            except Exception as error:
                errors.append(error)
                self.logger.exception(
                    "Engine Host database shutdown failed instance_id=%s",
                    self.instance_id,
                )
            finally:
                self.database = None
        try:
            self.engine_lock.release()
        except Exception as error:
            errors.append(error)
            self.logger.exception(
                "Engine Host lock release failed instance_id=%s",
                self.instance_id,
            )
        if not self._shutdown_logged:
            self.logger.info(
                "Engine Host shutdown instance_id=%s reason=%s context=%s",
                self.instance_id,
                reason,
                self._runtime_context(),
            )
            self._shutdown_logged = True
        try:
            _close_host_logger(self.logger, self.database_path)
        except Exception as error:
            errors.append(error)
        if errors:
            raise RuntimeError("Engine Host shutdown encountered errors") from errors[0]


def is_engine_host_available(database: Database, *, timeout_ms: int = 1000) -> bool:
    """Return True if an authoritative engine host is listening and responsive."""

    try:
        ProductionEngineClient(database, timeout_ms=timeout_ms).get_status()
        return True
    except EngineUnavailableError:
        return False


def ensure_engine_host(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    *,
    database: Database | None = None,
    timeout_seconds: float = 10.0,
) -> ProductionEngineClient | None:
    """Ensure the authoritative Engine Host is running; return client if database given."""

    resolved = Path(database_path).resolve()
    owns_db = database is None
    db = Database(resolved) if database is None else database
    try:
        if is_engine_host_available(db):
            return None if owns_db else ProductionEngineClient(db)

        launch_lock_path = Path(f"{resolved}.host-launch.lock")
        launch_lock_path.parent.mkdir(parents=True, exist_ok=True)
        launch_lock = QLockFile(str(launch_lock_path))
        launch_lock.setStaleLockTime(15_000)
        if not launch_lock.tryLock(int(timeout_seconds * 1000)):
            raise EngineUnavailableError(
                "Timed out waiting for Engine Host startup lock."
            )
        try:
            # Re-check after acquiring lock in case another HMI just started it
            if is_engine_host_available(db):
                return None if owns_db else ProductionEngineClient(db)

            creationflags = 0
            if sys.platform == "win32":
                creationflags = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    | subprocess.DETACHED_PROCESS
                    | subprocess.CREATE_NO_WINDOW
                )
            src_root = str(Path(__file__).resolve().parents[2])
            env = os.environ.copy()
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{src_root}{os.pathsep}{existing_pp}" if existing_pp else src_root
            )
            subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "lampline.core.engine_host",
                    "--database",
                    str(resolved),
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=(sys.platform != "win32"),
            )

            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                if is_engine_host_available(db, timeout_ms=500):
                    return None if owns_db else ProductionEngineClient(db)
                time.sleep(0.1)
            raise EngineUnavailableError(
                "Authoritative Engine Host did not become ready in time."
            )
        finally:
            launch_lock.unlock()
    finally:
        if owns_db:
            db.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Smart Lamp Production Engine Host")
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH))
    parser.add_argument("--tick-ms", type=int, default=250)
    args = parser.parse_args(argv)

    app = QCoreApplication([])
    try:
        host = EngineHostRunner(args.database, tick_interval_ms=args.tick_ms)
    except RuntimeError:
        # Another Engine Host already owns the EngineInstanceLock for this DB
        return 0
    host.start_loop()
    app.aboutToQuit.connect(lambda: host.shutdown("Qt application exit"))
    try:
        return app.exec()
    except BaseException:
        host.logger.exception(
            "Engine Host event loop failed instance_id=%s", host.instance_id
        )
        host.shutdown("event loop exception")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
