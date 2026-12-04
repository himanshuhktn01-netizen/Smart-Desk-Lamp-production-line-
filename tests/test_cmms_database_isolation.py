"""Regression coverage for CMMS and MES database path isolation."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from CMMS.config import DEFAULT_MAINTENANCE_DATABASE_PATH
from HMI.workers import create_runtime_services
from lampline.core.engine import ProductionEngine
from lampline.storage.database import DEFAULT_DATABASE_PATH, SCHEMA_VERSION


@pytest.fixture
def mes_schema_14_path(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "lampline.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 14")
    return path


def _schema_version(path: Path) -> int:
    with sqlite3.connect(path) as connection:
        return int(connection.execute("PRAGMA user_version").fetchone()[0])


def test_runtime_keeps_mes_database_untouched_and_uses_cmms_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mes_schema_14_path: Path,
) -> None:
    mes_bytes_before = mes_schema_14_path.read_bytes()
    production_path = tmp_path / "data" / "cmms-production.db"
    maintenance_path = tmp_path / "data" / "cmms.db"
    constructed: list[ProductionEngine] = []

    class CountingEngine(ProductionEngine):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            constructed.append(self)

    monkeypatch.setattr("HMI.workers.ProductionEngine", CountingEngine)
    services = create_runtime_services(
        production_path,
        maintenance_database_path=maintenance_path,
    )
    try:
        assert len(constructed) == 1
        assert services.engine is constructed[0]
        assert services.database.path.resolve() == production_path.resolve()
        assert services.maintenance_service is not None
        assert services.maintenance_service.database.path == maintenance_path.resolve()
        assert services.maintenance_service.database.path != services.database.path.resolve()
        assert _schema_version(production_path) == SCHEMA_VERSION == 6
        assert _schema_version(maintenance_path) == 4
        assert mes_schema_14_path.read_bytes() == mes_bytes_before
        assert _schema_version(mes_schema_14_path) == 14
    finally:
        services.database.close()

    project_root = Path(__file__).resolve().parents[1]
    assert DEFAULT_DATABASE_PATH == project_root / "data" / "cmms-production.db"
    assert DEFAULT_MAINTENANCE_DATABASE_PATH == project_root / "data" / "cmms.db"
    assert DEFAULT_MAINTENANCE_DATABASE_PATH != DEFAULT_DATABASE_PATH
