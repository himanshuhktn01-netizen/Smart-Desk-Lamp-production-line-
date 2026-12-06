"""Regression coverage for MAIN and MES production-database isolation."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from HMI.workers import create_runtime_services
from lampline.core.engine import ProductionEngine
from lampline.storage.database import (
    DEFAULT_DATABASE_PATH,
    SCHEMA_VERSION,
)


@pytest.fixture
def mes_schema_14_database(tmp_path: Path) -> Path:
    path = tmp_path / "mes" / "lampline.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 14")
    return path


def _schema_version(path: Path) -> int:
    with sqlite3.connect(path) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def test_main_runtime_initializes_its_own_database_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mes_schema_14_database: Path,
) -> None:
    mes_bytes_before = mes_schema_14_database.read_bytes()
    main_database_path = tmp_path / "main" / "main-production.db"
    constructed: list[ProductionEngine] = []

    class CountingEngine(ProductionEngine):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            constructed.append(self)

    monkeypatch.setattr("HMI.workers.ProductionEngine", CountingEngine)
    services = create_runtime_services(main_database_path)
    try:
        assert len(constructed) == 1
        assert services.engine is constructed[0]
        assert services.database.path.resolve() == main_database_path.resolve()
        assert services.database.path.resolve() != mes_schema_14_database.resolve()
        assert _schema_version(main_database_path) == SCHEMA_VERSION == 5
        assert mes_schema_14_database.read_bytes() == mes_bytes_before
        assert _schema_version(mes_schema_14_database) == 14
    finally:
        services.database.close()


def test_default_database_path_is_independent_of_current_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_path = (
        Path(__file__).resolve().parents[1] / "data" / "main-production.db"
    )
    monkeypatch.chdir(tmp_path)

    assert DEFAULT_DATABASE_PATH == expected_path
    assert DEFAULT_DATABASE_PATH.is_absolute()
