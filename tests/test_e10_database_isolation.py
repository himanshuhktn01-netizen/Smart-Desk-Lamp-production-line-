"""Verify the E10 runtime never opens a database belonging to another branch."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from HMI.workers import create_runtime_services
from e10.telemetry import DEFAULT_BUFFER_PATH
from lampline.storage.database import DEFAULT_DATABASE_PATH, SCHEMA_VERSION


def test_default_runtime_uses_e10_schema_and_preserves_mes_database(
    tmp_path: Path, monkeypatch
) -> None:
    """A version-14 MES database remains byte-for-byte unchanged at the old path."""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("E10_ENABLED", "false")
    mes_database_path = Path("data") / "lampline.db"
    mes_database_path.parent.mkdir(parents=True)
    with sqlite3.connect(mes_database_path) as connection:
        connection.execute(
            "CREATE TABLE mes_preservation_probe (record TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO mes_preservation_probe (record) VALUES ('keep-me')"
        )
        connection.execute("PRAGMA user_version = 14")
    mes_database_before = mes_database_path.read_bytes()

    services = create_runtime_services()
    try:
        assert DEFAULT_DATABASE_PATH == Path("data") / "e10-production.db"
        assert services.database.path == DEFAULT_DATABASE_PATH
        assert services.engine.database is services.database
        assert services.database.path != DEFAULT_BUFFER_PATH
        with services.database.read_connection() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == (
                SCHEMA_VERSION
            )
            assert connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name = 'machines'"
            ).fetchone() is not None
    finally:
        services.database.close()

    assert (tmp_path / DEFAULT_DATABASE_PATH).exists()
    assert mes_database_path.read_bytes() == mes_database_before
    with sqlite3.connect(mes_database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 14
        assert connection.execute(
            "SELECT record FROM mes_preservation_probe"
        ).fetchone()[0] == "keep-me"
