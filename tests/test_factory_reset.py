"""Factory-reset safety, persistence, and fresh-run behavior."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from lampline.core.auto_production import AutoProductionCoordinator, ProductionProfile
from lampline.core.demo_bootstrap import DemoInventoryService
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.factory_reset import (
    FACTORY_RESET_CONFIRMATION,
    FactoryResetService,
    _TRANSACTIONAL_TABLES,
)
from lampline.core.models import LampVariant
from lampline.mes import MESService
from lampline.storage.database import Database, SCHEMA_VERSION
from lampline.storage.sqlite_driver import sqlite3


def _read_rows(database: Database, query: str) -> tuple[tuple[object, ...], ...]:
    with database.read_connection() as connection:
        return tuple(tuple(row) for row in connection.execute(query).fetchall())


@pytest.mark.parametrize(
    ("profile", "expected_variant"),
    (
        (ProductionProfile.BASIC_ONLY, LampVariant.BASIC.value),
        (ProductionProfile.MULTI_VARIANT, LampVariant.BASIC.value),
    ),
)
def test_reset_clears_transaction_data_preserves_configuration_and_defers_new_run(
    tmp_path: Path,
    profile: ProductionProfile,
    expected_variant: str,
) -> None:
    database = Database(tmp_path / f"factory-reset-{profile.value}.db")
    engine = ProductionEngine(database)
    reports = tmp_path / "reports"
    mes = MESService(database, engine, reports_directory=reports)
    try:
        assert DemoInventoryService(
            database, engine.inventory, engine.final_testing
        ).ensure_initialized()
        customer = mes.create_customer(
            "Reset Test Customer", {"email": "reset@example.test"}
        )
        customer_order = mes.create_customer_order(
            customer.customer_id,
            datetime(2030, 1, 1, tzinfo=timezone.utc),
            [{"variant": LampVariant.SMART.value, "quantity": 2}],
        )
        engine.request_production(
            LampVariant.BASIC,
            shipping_information={"customer_order_id": customer_order.customer_order_id},
        )
        report_path = mes.reporting.export_product_variant_report("csv")
        engine.set_simulation_speed(7)

        schema_before = _read_rows(
            database,
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name",
        )
        user_version_before = _read_rows(database, "PRAGMA user_version")
        machines_before = _read_rows(
            database,
            "SELECT machine_id, name, description FROM machines ORDER BY machine_id",
        )
        bins_before = _read_rows(
            database,
            "SELECT component_type, machine_id, capacity FROM component_bins "
            "ORDER BY component_type",
        )
        boms_before = _read_rows(
            database,
            "SELECT bom_name, material_name, quantity_per_lamp "
            "FROM bill_of_material_requirements ORDER BY bom_name, material_name",
        )
        test_criteria_before = _read_rows(
            database, "SELECT * FROM final_test_criteria ORDER BY variant"
        )
        replenishment_before = _read_rows(
            database,
            "SELECT * FROM inventory_replenishment_rules ORDER BY material_name",
        )
        settings_before = _read_rows(
            database, "SELECT * FROM simulation_settings ORDER BY singleton_id"
        )
        assert report_path.is_file()
        assert engine.list_orders()
        assert mes.list_customer_orders()

        FactoryResetService(
            database, engine, reports_directory=reports
        ).reset(FACTORY_RESET_CONFIRMATION)

        assert not report_path.exists()
        assert engine.status is EngineStatus.STOPPED
        assert engine.pacing.simulation_speed == 7
        assert engine.machine_jobs("M01") == ()
        assert engine.list_orders() == ()
        assert mes.list_customer_orders() == ()
        assert _read_rows(
            database,
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name",
        ) == schema_before
        assert _read_rows(database, "PRAGMA user_version") == user_version_before
        assert user_version_before == ((SCHEMA_VERSION,),)
        assert _read_rows(
            database,
            "SELECT machine_id, name, description FROM machines ORDER BY machine_id",
        ) == machines_before
        assert set(
            row[2]
            for row in _read_rows(
                database,
                "SELECT machine_id, name, state, description FROM machines",
            )
        ) == {"Idle"}
        assert _read_rows(
            database,
            "SELECT component_type, machine_id, capacity FROM component_bins "
            "ORDER BY component_type",
        ) == bins_before
        assert _read_rows(
            database,
            "SELECT bom_name, material_name, quantity_per_lamp "
            "FROM bill_of_material_requirements ORDER BY bom_name, material_name",
        ) == boms_before
        assert _read_rows(
            database, "SELECT * FROM final_test_criteria ORDER BY variant"
        ) == test_criteria_before
        assert _read_rows(
            database,
            "SELECT * FROM inventory_replenishment_rules ORDER BY material_name",
        ) == replenishment_before
        assert _read_rows(
            database, "SELECT * FROM simulation_settings ORDER BY singleton_id"
        ) == settings_before
        assert _read_rows(
            database, "SELECT DISTINCT quantity FROM raw_material_inventory"
        ) == ((0.0,),)
        assert _read_rows(
            database, "SELECT initialized FROM inventory_bootstrap_state WHERE singleton_id = 1"
        ) == ((0,),)
        for table in _TRANSACTIONAL_TABLES:
            assert _read_rows(database, f"SELECT COUNT(*) FROM {table}") == ((0,),)

        assert _read_rows(database, "SELECT speed FROM engine_runtime_state") == ((7.0,),)
        assert _read_rows(
            database, "SELECT status, simulation_time_seconds FROM engine_runtime_state"
        ) == ((EngineStatus.STOPPED.value, 0.0),)

        # Reset itself created no demand; the next authorized Start creates one fresh run.
        with database.read_connection() as connection:
            assert connection.execute("SELECT COUNT(*) FROM demo_production_runs").fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM mes_customer_orders").fetchone()[0] == 0
        result = AutoProductionCoordinator(engine, mes).start_production(profile)
        assert result["status"] == EngineStatus.RUNNING.value
        assert result["profile"] == profile.value
        assert result["created_demo_order_id"]
        assert result["demo_run"]["generated_order_count"] == 1
        assert {order.variant.value for order in engine.list_orders()} == {expected_variant}
        assert _read_rows(
            database, "SELECT initialized FROM inventory_bootstrap_state WHERE singleton_id = 1"
        ) == ((1,),)
    finally:
        if engine.status is not EngineStatus.STOPPED:
            engine.force_stop("factory reset test cleanup")
        database.close()


def test_factory_reset_requires_exact_phrase_and_stopped_engine(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "reset-safety.db")
    engine = ProductionEngine(database)
    service = FactoryResetService(database, engine)
    try:
        with pytest.raises(ValueError, match="type .* exactly"):
            service.reset("clear all data")

        engine.start()
        with pytest.raises(RuntimeError, match="STOPPED"):
            service.reset(FACTORY_RESET_CONFIRMATION)
        assert engine.status is EngineStatus.RUNNING
    finally:
        if engine.status is not EngineStatus.STOPPED:
            engine.stop()
        database.close()


def test_factory_reset_rolls_back_database_and_report_staging_on_failure(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "reset-rollback.db")
    engine = ProductionEngine(database)
    reports = tmp_path / "reports"
    mes = MESService(database, engine, reports_directory=reports)
    try:
        customer = mes.create_customer(
            "Rollback Customer", {"email": "rollback@example.test"}
        )
        order = mes.create_customer_order(
            customer.customer_id,
            datetime(2030, 1, 1, tzinfo=timezone.utc),
            [{"variant": LampVariant.BASIC.value, "quantity": 1}],
        )
        engine.request_production(
            LampVariant.BASIC,
            shipping_information={"customer_order_id": order.customer_order_id},
        )
        report_path = mes.reporting.export_product_variant_report("csv")
        with database.transaction() as connection:
            connection.execute(
                """
                CREATE TRIGGER reject_test_reset
                BEFORE DELETE ON production_orders
                BEGIN
                    SELECT RAISE(ABORT, 'injected reset failure');
                END
                """
            )

        with pytest.raises(sqlite3.IntegrityError, match="injected reset failure"):
            FactoryResetService(
                database, engine, reports_directory=reports
            ).reset(FACTORY_RESET_CONFIRMATION)

        assert report_path.is_file()
        assert mes.get_customer_order(order.customer_order_id).customer_id == customer.customer_id
        assert len(engine.list_orders()) == 1
        assert _read_rows(
            database,
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name = 'mes_product_genealogy_no_delete'",
        ) == (("mes_product_genealogy_no_delete",),)
        assert _read_rows(
            database,
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name = 'reject_test_reset'",
        ) == (("reject_test_reset",),)
    finally:
        database.close()
