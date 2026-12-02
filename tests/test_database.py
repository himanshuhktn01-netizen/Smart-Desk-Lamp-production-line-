"""Unit tests for the SQLite persistence layer."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest

from lampline.core.events import FactoryEvent
from lampline.core.models import (
    ComponentType,
    Fault,
    FaultSeverity,
    LampVariant,
    Machine,
    MachineState,
    ProductionItem,
)
from lampline.storage.database import Database, SCHEMA_VERSION
from lampline.storage.sqlite_driver import sqlite3


@pytest.fixture
def database(tmp_path):
    """Return a database instance backed by a temporary file."""

    db = Database(tmp_path / "test-lampline.db")
    yield db
    db.close()


def test_initialization_creates_schema_and_enables_sqlite_settings(database):
    with database.read_connection() as connection:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "machines",
            "production_items",
            "component_inventory",
            "quality_inspections",
            "fault_records",
            "factory_events",
        } <= tables
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    with database.read_connection() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_machine_insert_retrieve_and_update(database):
    machine = Machine(machine_id="machine-1", name="Assembly", description="Arm station")
    database.insert_machine(machine)

    retrieved = database.get_machine("machine-1")
    assert retrieved == machine

    machine.state = MachineState.RUNNING
    machine.name = "Assembly line 1"
    assert database.update_machine(machine)
    assert database.get_machine("machine-1") == machine
    assert not database.update_machine(Machine(machine_id="missing"))


def test_production_item_round_trip_and_update(database):
    item = ProductionItem(
        item_id="item-1",
        variant=LampVariant.SMART,
        components=(ComponentType.ALUMINIUM_BASE, ComponentType.LED_MODULE),
    )
    database.insert_production_item(item)
    assert database.get_production_item(item.item_id) == item

    item.variant = LampVariant.PREMIUM
    item.components = (ComponentType.PLASTIC_HOUSING,)
    assert database.update_production_item(item)
    assert database.get_production_item(item.item_id) == item


def test_component_inventory_upsert_and_retrieval(database):
    component = ComponentType.ADJUSTABLE_ARM
    database.set_component_inventory(component, 12)
    assert database.get_component_inventory(component)["quantity"] == 12

    database.set_component_inventory(component, 8)
    assert database.get_component_inventory(component)["quantity"] == 8
    assert len(database.list_component_inventory()) == 1
    with pytest.raises(ValueError, match="non-negative"):
        database.set_component_inventory(component, -1)


def test_quality_inspection_insert_retrieve_update_and_foreign_key(database):
    item = ProductionItem(item_id="item-quality")
    database.insert_production_item(item)
    inspected_at = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
    database.insert_quality_inspection(
        "inspection-1", item.item_id, True, notes="Passed", inspected_at=inspected_at
    )

    inspection = database.get_quality_inspection("inspection-1")
    assert inspection == {
        "inspection_id": "inspection-1",
        "item_id": item.item_id,
        "passed": True,
        "notes": "Passed",
        "inspected_at": inspected_at,
    }

    updated_at = datetime(2026, 11, 27, 13, 0, tzinfo=timezone.utc)
    assert database.update_quality_inspection(
        "inspection-1", passed=False, notes="Rework required", inspected_at=updated_at
    )
    assert database.get_quality_inspection("inspection-1")["passed"] is False
    assert database.list_quality_inspections(item.item_id)[0]["notes"] == "Rework required"

    with pytest.raises(sqlite3.IntegrityError):
        database.insert_quality_inspection("orphan", "unknown-item", False)


def test_fault_and_factory_event_round_trip(database):
    machine = Machine(machine_id="machine-fault")
    database.insert_machine(machine)
    fault = Fault(
        fault_id="fault-1",
        severity=FaultSeverity.WARNING,
        description="Motor vibration",
        code="MOTOR-02",
        machine_id=machine.machine_id,
    )
    database.insert_fault(fault)
    assert database.get_fault(fault.fault_id) == fault

    fault.severity = FaultSeverity.CRITICAL
    assert database.update_fault(fault)
    assert database.get_fault(fault.fault_id).severity is FaultSeverity.CRITICAL

    event = FactoryEvent(event_id="event-1", event_type="fault_detected", details={"code": "MOTOR-02"})
    database.insert_event(event)
    assert database.get_event(event.event_id) == event
    assert database.list_events(limit=1) == [event]

    with pytest.raises(sqlite3.IntegrityError):
        database.insert_fault(Fault(machine_id="unknown-machine"))


def test_transaction_rolls_back_on_failure(database):
    with pytest.raises(RuntimeError, match="abort transaction"):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO machines (machine_id, name, state, description) "
                "VALUES (?, ?, ?, ?)",
                ("rolled-back", "Temporary", "Idle", ""),
            )
            raise RuntimeError("abort transaction")

    assert database.get_machine("rolled-back") is None


def test_read_connections_are_genuinely_read_only(database):
    with database.read_connection() as connection:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "INSERT INTO machines (machine_id, name, state, description) "
                "VALUES ('forbidden', 'Forbidden', 'Idle', '')"
            )


def test_database_reopen_persists_records(tmp_path):
    path = tmp_path / "persistent.db"
    item = ProductionItem(item_id="persistent-item")
    with Database(path) as database:
        database.insert_production_item(item)

    with Database(path) as reopened:
        assert reopened.get_production_item(item.item_id) == item


def test_concurrent_database_initialization_migrates_once(tmp_path):
    database_path = tmp_path / "concurrent-init.db"
    start = Barrier(2)

    def initialize_and_read_version():
        start.wait(timeout=5)
        database = Database(database_path, busy_timeout=10)
        try:
            with database.read_connection() as connection:
                return connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        versions = tuple(executor.map(lambda _: initialize_and_read_version(), range(2)))

    assert versions == (SCHEMA_VERSION, SCHEMA_VERSION)


def test_timestamps_are_stored_as_utc(database):
    item = ProductionItem(
        item_id="utc-item",
        created_at=datetime.fromisoformat("2026-11-27T15:00:00+03:00"),
    )
    database.insert_production_item(item)

    retrieved = database.get_production_item(item.item_id)
    assert retrieved.created_at == datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
    assert retrieved.created_at.tzinfo is timezone.utc


def test_sql_values_are_parameterized(database):
    unsafe_looking_name = "desk'); DROP TABLE machines; --"
    machine = Machine(machine_id="injection-test", name=unsafe_looking_name)
    database.insert_machine(machine)

    assert database.get_machine(machine.machine_id).name == unsafe_looking_name
    assert database.list_machines() == [machine]


def test_fault_schema_migration_preserves_existing_records(tmp_path):
    path = tmp_path / "fault-migration.db"
    machine = Machine(machine_id="M01", name="Aluminium Base")
    fault = Fault(
        severity=FaultSeverity.CRITICAL,
        description="Legacy fault record",
        code="LEGACY-1",
        machine_id=machine.machine_id,
        timestamp=datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc),
    )
    with Database(path) as database:
        database.insert_machine(machine)
        database.insert_fault(fault)
        with database.transaction() as connection:
            connection.execute("DROP TABLE engine_control_endpoint")
            connection.execute("DROP INDEX idx_engine_release_requests_status")
            connection.execute("DROP TABLE engine_release_requests")
            connection.execute("DROP TABLE mes_next_order_workflows")
            connection.execute("DROP INDEX idx_mes_customer_order_history")
            connection.execute("DROP TABLE mes_customer_order_status_history")
            connection.execute(
                "ALTER TABLE mes_customer_orders DROP COLUMN completion_at"
            )
            connection.execute("DROP INDEX idx_production_orders_request_key")
            connection.execute("ALTER TABLE production_orders DROP COLUMN request_key")
            connection.execute("DROP INDEX idx_fault_active_condition")
            connection.execute("DROP INDEX idx_fault_action_history_fault")
            connection.execute("DROP INDEX idx_machine_interruptions_fault")
            connection.execute("DROP TABLE fault_action_history")
            connection.execute(
                "ALTER TABLE machine_interruption_records DROP COLUMN fault_id"
            )
            for column in (
                "recovery_completed_at",
                "affected_work_json",
                "resolution_disposition",
                "resolution_notes",
                "resolved_at",
                "resolved_by",
                "notification_closed_at",
                "acknowledged_at",
                "acknowledged_by",
                "condition_key",
            ):
                connection.execute(f"ALTER TABLE fault_records DROP COLUMN {column}")
            connection.execute("PRAGMA user_version = 4")

    with Database(path) as migrated:
        assert migrated.get_fault(fault.fault_id) == fault
        with migrated.read_connection() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            fault_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(fault_records)")
            }
            assert {
                "condition_key",
                "acknowledged_by",
                "acknowledged_at",
                "notification_closed_at",
                "resolved_by",
                "resolved_at",
                "resolution_disposition",
                "affected_work_json",
                "recovery_completed_at",
            } <= fault_columns
