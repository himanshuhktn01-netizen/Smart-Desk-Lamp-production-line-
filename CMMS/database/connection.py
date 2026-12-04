"""Short-lived, transaction-safe SQLite connections for the CMMS database."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from CMMS.config import DEFAULT_MACHINE_REGISTRY, DEFAULT_MAINTENANCE_DATABASE_PATH
from CMMS.database.schema import (
    MIGRATION_2,
    MIGRATION_3,
    MIGRATION_4,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
)
from lampline.storage.database import DEFAULT_DATABASE_PATH


class MaintenanceDatabase:
    """Initialize an independent database and provide scoped connections."""

    def __init__(
        self,
        path: str | Path = DEFAULT_MAINTENANCE_DATABASE_PATH,
        *,
        production_database_path: str | Path = DEFAULT_DATABASE_PATH,
        machines: Iterable[tuple[str, str]] = DEFAULT_MACHINE_REGISTRY,
    ) -> None:
        self.path = Path(path).expanduser().resolve()
        production_path = Path(production_database_path).expanduser().resolve()
        if self.path == production_path:
            raise ValueError("CMMS database must be separate from the production database")
        self._machines = self._validate_machines(machines)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @staticmethod
    def _validate_machines(
        machines: Iterable[tuple[str, str]],
    ) -> tuple[tuple[str, str], ...]:
        registered = tuple(
            (machine_id.strip(), name.strip())
            for machine_id, name in machines
        )
        ids = [machine_id for machine_id, _ in registered]
        if not registered or any(not machine_id or not name for machine_id, name in registered):
            raise ValueError("machine registrations require non-empty IDs and names")
        if len(ids) != len(set(ids)):
            raise ValueError("machine registrations must have unique IDs")
        return registered

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            uri = f"{self.path.as_uri()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self) -> None:
        """Create schema, register configured machines, and set schema version."""

        connection = self._connect()
        try:
            journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise RuntimeError(f"Unable to enable CMMS WAL mode: {journal_mode}")
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"CMMS schema version {version} is newer than supported "
                    f"version {SCHEMA_VERSION}"
                )
            connection.execute("BEGIN IMMEDIATE")
            try:
                if version < 1:
                    for statement in SCHEMA_STATEMENTS:
                        connection.execute(statement)
                    version = 1
                    connection.execute("PRAGMA user_version = 1")
                if version < 2:
                    for statement in MIGRATION_2:
                        connection.execute(statement)
                    version = 2
                    connection.execute("PRAGMA user_version = 2")
                if version < 3:
                    for statement in MIGRATION_3:
                        connection.execute(statement)
                    version = 3
                    connection.execute("PRAGMA user_version = 3")
                if version < 4:
                    for statement in MIGRATION_4:
                        connection.execute(statement)
                    version = 4
                    connection.execute("PRAGMA user_version = 4")
                now = _utc_now()
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO maintenance_machines
                        (machine_id, name, created_at, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        (machine_id, name, now, now)
                        for machine_id, name in self._machines
                    ),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Yield a writable connection and atomically commit or roll back."""

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read-only connection and always close it afterward."""

        connection = self._connect(readonly=True)
        try:
            yield connection
        finally:
            connection.close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
