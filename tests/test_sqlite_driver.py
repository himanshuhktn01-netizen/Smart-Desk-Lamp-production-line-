"""Compatibility and shared-database safety tests for the pinned SQLite driver."""

from __future__ import annotations

import threading
import time

import pytest

from lampline.core.models import Machine
from lampline.storage.database import Database
from lampline.storage.sqlite_driver import (
    MINIMUM_SQLITE_VERSION,
    SQLITE_RUNTIME_VERSION,
    sqlite3,
    verify_sqlite_runtime,
)


def test_runtime_version_is_checked_at_startup() -> None:
    assert sqlite3.sqlite_version_info >= MINIMUM_SQLITE_VERSION
    assert verify_sqlite_runtime() == SQLITE_RUNTIME_VERSION
    assert verify_sqlite_runtime((3, 51, 3), "3.51.3") == "3.51.3"
    with pytest.raises(RuntimeError, match="Unsafe SQLite runtime 3.51.2"):
        verify_sqlite_runtime((3, 51, 2), "3.51.2")


def test_two_application_databases_share_driver_and_preserve_integrity(
    tmp_path,
) -> None:
    path = tmp_path / "shared-applications.db"
    with Database(path) as operator_database, Database(path) as mes_database:
        assert type(operator_database._writer()) is sqlite3.Connection
        assert type(mes_database._writer()) is sqlite3.Connection

        operator_database.insert_machine(Machine(machine_id="operator-machine"))
        mes_database.insert_machine(Machine(machine_id="mes-machine"))
        assert operator_database.get_machine("mes-machine") is not None
        assert mes_database.get_machine("operator-machine") is not None

        with pytest.raises(sqlite3.IntegrityError):
            with mes_database.transaction() as connection:
                connection.execute(
                    """
                    INSERT INTO quality_inspections
                        (inspection_id, item_id, passed, notes, inspected_at)
                    VALUES ('orphan-inspection', 'missing-item', 1, '', '2026-12-01T00:00:00+00:00')
                    """
                )

        with operator_database.read_connection() as connection:
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_concurrent_database_writer_waits_within_busy_timeout(tmp_path) -> None:
    path = tmp_path / "concurrent-writers.db"
    operator_database = Database(path, busy_timeout=2.0)
    worker_ready = threading.Event()
    operator_lock_acquired = threading.Event()
    worker_attempting_write = threading.Event()
    worker_finished = threading.Event()
    worker_result: list[BaseException | str] = []

    def write_from_mes_instance() -> None:
        mes_database = Database(path, busy_timeout=2.0)
        worker_ready.set()
        try:
            if not operator_lock_acquired.wait(timeout=3):
                raise TimeoutError("operator writer did not acquire its transaction")
            worker_attempting_write.set()
            with mes_database.transaction() as connection:
                connection.execute(
                    "INSERT INTO machines (machine_id, name, state, description) "
                    "VALUES ('mes-writer', 'MES', 'Idle', '')"
                )
            worker_result.append("written")
        except BaseException as error:
            worker_result.append(error)
        finally:
            mes_database.close()
            worker_finished.set()

    thread = threading.Thread(target=write_from_mes_instance)
    thread.start()
    try:
        assert worker_ready.wait(timeout=3)
        with operator_database.transaction() as connection:
            connection.execute(
                "INSERT INTO machines (machine_id, name, state, description) "
                "VALUES ('operator-writer', 'Operator', 'Idle', '')"
            )
            operator_lock_acquired.set()
            assert worker_attempting_write.wait(timeout=2)
            time.sleep(0.15)
            assert not worker_finished.is_set()

        assert worker_finished.wait(timeout=3)
        thread.join(timeout=1)
        assert not thread.is_alive()
        assert worker_result == ["written"]
        assert operator_database.get_machine("mes-writer") is not None
    finally:
        operator_database.close()
        if thread.is_alive():
            thread.join(timeout=3)
