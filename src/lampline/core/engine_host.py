"""Authoritative background Engine Host process and discovery client."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QCoreApplication, QElapsedTimer, QLockFile, QObject, QTimer, Slot

from lampline.core.auto_production import AutoProductionCoordinator
from lampline.core.demo_bootstrap import DemoInventoryService
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.engine_ipc import (
    EngineControlServer,
    EngineInstanceLock,
    EngineUnavailableError,
    ProductionEngineClient,
)
from lampline.core.settings import SimulationSettingsStore
from lampline.mes import MESService
from lampline.storage.database import DEFAULT_DATABASE_PATH, Database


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

        try:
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
        except Exception:
            self.shutdown()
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
            self.engine.advance(elapsed)
            self.coordinator.on_tick()
        else:
            self.coordinator.notifications.sync_from_events()

    def shutdown(self) -> None:
        if self._timer is not None:
            self._timer.stop()
        if self.control_server is not None:
            try:
                self.control_server.close()
            finally:
                self.control_server = None
        if self.database is not None:
            try:
                self.database.close()
            finally:
                self.database = None
        self.engine_lock.release()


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
    app.aboutToQuit.connect(host.shutdown)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
