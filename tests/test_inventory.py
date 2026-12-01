"""Tests for approved component BINs and material inventory."""

import pytest

from lampline.core.models import ComponentType
from lampline.production.components import ComponentManufacturer
from lampline.production.inventory import (
    BinFullError,
    BOMNotConfiguredError,
    ComponentNotApprovedError,
    DEFAULT_BIN_CAPACITY,
    DuplicateComponentError,
    InsufficientComponentsError,
    InsufficientMaterialError,
    InventoryManager,
)
from lampline.production.quality import InspectionOutcome, QualityControl
from lampline.production.stations import COMPONENT_ROUTES, PRODUCTION_CONFIGURATION
from lampline.storage.database import Database, SCHEMA_VERSION


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "inventory.db")
    yield db
    db.close()


def approved_batch(database, component):
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(component)
    station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
    manufacturer.advance(batch, station.cycle_time_seconds)
    QualityControl(database).inspect(batch, InspectionOutcome.PASS)
    return batch


def test_four_independent_bins_have_default_capacity_and_correct_routes(database):
    inventory = InventoryManager(database)

    bins = {bin_record.component_type: bin_record for bin_record in inventory.list_bins()}
    assert set(bins) == set(ComponentType)
    assert all(record.capacity == DEFAULT_BIN_CAPACITY == 10 for record in bins.values())
    assert {
        component: record.machine_id for component, record in bins.items()
    } == {
        route.component: route.machine_id for route in COMPONENT_ROUTES
    }
    assert all(record.quantity == 0 for record in bins.values())


def test_only_qc_approved_batches_can_be_deposited(database):
    inventory = InventoryManager(database)
    manufacturer = ComponentManufacturer()
    batch = manufacturer.create_batch(ComponentType.ALUMINIUM_BASE)
    station = PRODUCTION_CONFIGURATION.station(batch.machine_id)
    manufacturer.advance(batch, station.cycle_time_seconds)

    with pytest.raises(ComponentNotApprovedError):
        inventory.deposit(batch.batch_id, batch.component)

    inspection = QualityControl(database).inspect(batch, InspectionOutcome.PASS)
    assert inspection.outcome is InspectionOutcome.PASS
    inventory.deposit(batch.batch_id, batch.component)
    assert inventory.get_bin(batch.component).batch_ids == (batch.batch_id,)

    with pytest.raises(DuplicateComponentError):
        inventory.deposit(batch.batch_id, batch.component)


def test_full_bin_blocks_only_its_corresponding_upstream_station(database):
    inventory = InventoryManager(database, bin_capacity=1)
    first = approved_batch(database, ComponentType.ALUMINIUM_BASE)
    second = approved_batch(database, ComponentType.ALUMINIUM_BASE)
    inventory.deposit(first.batch_id, first.component)

    assert inventory.get_bin(ComponentType.ALUMINIUM_BASE).is_full
    assert inventory.is_station_blocked("M01")
    assert not inventory.is_station_blocked("M02")
    assert not inventory.get_bin(ComponentType.ADJUSTABLE_ARM).is_full
    with pytest.raises(BinFullError):
        inventory.deposit(second.batch_id, second.component)

    inventory.consume_component(ComponentType.ALUMINIUM_BASE)
    assert not inventory.is_station_blocked("M01")


def test_component_consumption_is_fifo(database):
    inventory = InventoryManager(database)
    batches = [
        approved_batch(database, ComponentType.LED_MODULE)
        for _ in range(3)
    ]
    for batch in batches:
        inventory.deposit(batch.batch_id, batch.component)

    assert [
        inventory.consume_component(ComponentType.LED_MODULE) for _ in range(3)
    ] == [batch.batch_id for batch in batches]
    with pytest.raises(InsufficientComponentsError):
        inventory.consume_component(ComponentType.LED_MODULE)


def test_assembly_retrieval_is_atomic_and_requires_one_of_each(database):
    inventory = InventoryManager(database)
    component_order = tuple(ComponentType)
    batches = {
        component: approved_batch(database, component)
        for component in component_order[:-1]
    }
    for batch in batches.values():
        inventory.deposit(batch.batch_id, batch.component)

    with pytest.raises(InsufficientComponentsError):
        inventory.retrieve_components_for_assembly()
    assert all(inventory.get_bin(component).quantity == 1 for component in batches)

    last_component = component_order[-1]
    last_batch = approved_batch(database, last_component)
    inventory.deposit(last_batch.batch_id, last_component)
    batches[last_component] = last_batch

    retrieved = inventory.retrieve_components_for_assembly()
    assert retrieved == {
        component: batch.batch_id for component, batch in batches.items()
    }
    assert all(inventory.get_bin(component).quantity == 0 for component in component_order)


def test_material_receipts_consumption_adjustments_and_negative_stock_guard(database):
    inventory = InventoryManager(database)
    assert inventory.get_material_stock("Aluminium 6061").quantity == 0

    stock = inventory.receive_material(
        "Aluminium 6061", 15, unit="kg", reason="supplier delivery"
    )
    assert stock.quantity == 15
    stock = inventory.consume_material("Aluminium 6061", 4, reason="production issue")
    assert stock.quantity == 11
    stock = inventory.adjust_material(
        "Aluminium 6061", -1, reason="cycle count correction"
    )
    assert stock.quantity == 10
    assert [
        entry["transaction_type"]
        for entry in inventory.list_material_transactions("Aluminium 6061")
    ] == ["RECEIPT", "CONSUMPTION", "ADJUSTMENT"]

    with pytest.raises(InsufficientMaterialError):
        inventory.consume_material("Aluminium 6061", 11)
    with pytest.raises(InsufficientMaterialError):
        inventory.adjust_material("Aluminium 6061", -11, reason="invalid correction")
    assert inventory.get_material_stock("Aluminium 6061").quantity == 10


def test_configurable_bom_is_not_assumed_and_consumption_is_atomic(database):
    inventory = InventoryManager(database)
    with pytest.raises(BOMNotConfiguredError, match="no material BOM"):
        inventory.consume_bom("Lamp")

    inventory.receive_material("Aluminium 6061", 20, unit="kg")
    inventory.receive_material("PCBs", 2, unit="boards")
    requirements = {"Aluminium 6061": 1.5, "PCBs": 1}
    inventory.set_bom_requirements("Lamp", requirements)
    assert inventory.get_bom_requirements("Lamp") == requirements

    results = inventory.consume_bom("Lamp", lamp_count=2)
    assert results["Aluminium 6061"].quantity == 17
    assert results["PCBs"].quantity == 0

    inventory.receive_material("PCBs", 0.5, unit="boards")
    before_aluminium = inventory.get_material_stock("Aluminium 6061").quantity
    with pytest.raises(InsufficientMaterialError):
        inventory.consume_bom("Lamp")
    assert inventory.get_material_stock("Aluminium 6061").quantity == before_aluminium
    assert inventory.get_material_stock("PCBs").quantity == 0.5


def test_inventory_materials_and_schema_migration_persist(tmp_path):
    path = tmp_path / "migration.db"
    with Database(path) as database:
        inventory = InventoryManager(database)
        database.set_component_inventory(ComponentType.LED_MODULE, 28)
        with database.transaction() as connection:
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
            connection.execute("PRAGMA user_version = 3")
            for table in (
                "engine_control_endpoint",
                "engine_release_requests",
                "mes_next_order_workflows",
                "mes_customer_order_status_history",
                "mes_processed_factory_events",
                "mes_product_genealogy",
                "mes_work_order_status_history",
                "mes_work_order_tracking",
                "mes_engine_order_links",
                "mes_production_queue",
                "mes_work_orders",
                "mes_customer_order_lines",
                "mes_customer_orders",
                "mes_customers",
                "machine_interruption_records",
                "machine_runtime_jobs",
                "production_orders",
                "engine_runtime_state",
            ):
                connection.execute(f"DROP TABLE {table}")

    with Database(path) as migrated:
        with migrated.read_connection() as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        inventory = InventoryManager(migrated)
        assert migrated.get_component_inventory(ComponentType.LED_MODULE)["quantity"] == 28
        assert inventory.get_material_stock("LEDs").quantity == 0
        assert inventory.get_bin(ComponentType.LED_MODULE).capacity == 10


def test_approved_bin_contents_and_material_stock_persist_after_reopen(tmp_path):
    path = tmp_path / "inventory-persistence.db"
    with Database(path) as database:
        inventory = InventoryManager(database)
        batch = approved_batch(database, ComponentType.ADJUSTABLE_ARM)
        inventory.deposit(batch.batch_id, batch.component)
        inventory.receive_material("Other electronic component", 6, unit="pieces")
        batch_id = batch.batch_id

    with Database(path) as reopened:
        inventory = InventoryManager(reopened)
        assert inventory.get_bin(ComponentType.ADJUSTABLE_ARM).batch_ids == (batch_id,)
        assert inventory.get_material_stock("Other electronic component").quantity == 6
        assert len(inventory.list_material_transactions("Other electronic component")) == 1