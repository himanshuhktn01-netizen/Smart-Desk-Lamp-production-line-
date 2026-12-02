"""Centrally configurable simulation defaults and persisted operating modes.

All demonstration material quantities and BOM values in this module are
clearly labelled simulation units for demonstration purposes only and do not
represent engineering-validated real-world manufacturing specifications.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

from lampline.core.models import LampVariant
from lampline.production.final_testing import OperationTestResult
from lampline.storage.database import Database


SIMULATION_UNITS_NOTE = (
    "Simulation units (demo only; not engineering-validated manufacturing specs)"
)


@dataclass(frozen=True)
class MaterialDefault:
    """Default simulation stock, unit, and replenishment thresholds."""

    material_name: str
    category: str  # "raw" or "purchased"
    unit: str
    initial_quantity: float
    reorder_threshold: float
    target_level: float


@dataclass(frozen=True)
class SimulationSettings:
    """Persisted automatic/manual operating mode configuration."""

    auto_demo_mode: bool = True
    auto_demo_orders: bool = True
    auto_inventory_replenishment: bool = True
    auto_qc: bool = True
    auto_final_test: bool = True
    sample_order_quantity: int = 5
    simulation_speed: float = 12.0
    target_lamps_per_hour: int = 10
    m05_release_interval_seconds: float = 360.0
    default_machine_capacity: int = 1
    default_bin_capacity: int = 10


DEFAULT_SIMULATION_SETTINGS = SimulationSettings()

DEFAULT_MATERIALS: tuple[MaterialDefault, ...] = (
    MaterialDefault(
        material_name="Aluminium 6061",
        category="raw",
        unit="sim-units (demo)",
        initial_quantity=200.0,
        reorder_threshold=50.0,
        target_level=200.0,
    ),
    MaterialDefault(
        material_name="Plastic raw material",
        category="raw",
        unit="sim-units (demo)",
        initial_quantity=200.0,
        reorder_threshold=50.0,
        target_level=200.0,
    ),
    MaterialDefault(
        material_name="PCBs",
        category="purchased",
        unit="sim-units (demo)",
        initial_quantity=100.0,
        reorder_threshold=25.0,
        target_level=100.0,
    ),
    MaterialDefault(
        material_name="LEDs",
        category="purchased",
        unit="sim-units (demo)",
        initial_quantity=150.0,
        reorder_threshold=40.0,
        target_level=150.0,
    ),
    MaterialDefault(
        material_name="Basic Switch & USB-C Kit",
        category="purchased",
        unit="sim-kits (demo)",
        initial_quantity=100.0,
        reorder_threshold=25.0,
        target_level=100.0,
    ),
    MaterialDefault(
        material_name="Smart Touch & Dimmer Module",
        category="purchased",
        unit="sim-kits (demo)",
        initial_quantity=100.0,
        reorder_threshold=25.0,
        target_level=100.0,
    ),
    MaterialDefault(
        material_name="Premium Sensor & Battery Kit",
        category="purchased",
        unit="sim-kits (demo)",
        initial_quantity=100.0,
        reorder_threshold=25.0,
        target_level=100.0,
    ),
    MaterialDefault(
        material_name="Lamp Packaging Box",
        category="purchased",
        unit="sim-boxes (demo)",
        initial_quantity=150.0,
        reorder_threshold=30.0,
        target_level=150.0,
    ),
)

DEFAULT_ASSEMBLY_BOMS: Mapping[LampVariant, Mapping[str, float]] = {
    LampVariant.BASIC: {
        "Aluminium 6061": 1.0,
        "Plastic raw material": 1.0,
        "PCBs": 1.0,
        "LEDs": 1.0,
        "Basic Switch & USB-C Kit": 1.0,
    },
    LampVariant.SMART: {
        "Aluminium 6061": 1.0,
        "Plastic raw material": 1.0,
        "PCBs": 1.0,
        "LEDs": 2.0,
        "Smart Touch & Dimmer Module": 1.0,
    },
    LampVariant.PREMIUM: {
        "Aluminium 6061": 1.5,
        "Plastic raw material": 1.2,
        "PCBs": 2.0,
        "LEDs": 3.0,
        "Premium Sensor & Battery Kit": 1.0,
    },
}

DEFAULT_PACKAGING_BOMS: Mapping[LampVariant, Mapping[str, float]] = {
    LampVariant.BASIC: {"Lamp Packaging Box": 1.0},
    LampVariant.SMART: {"Lamp Packaging Box": 1.0},
    LampVariant.PREMIUM: {"Lamp Packaging Box": 1.0},
}

DEFAULT_FINAL_TEST_CRITERIA: Mapping[LampVariant, Mapping[str, Mapping[str, object]]] = {
    LampVariant.BASIC: {
        "Power test": {"min_voltage_v": 4.8, "max_voltage_v": 5.2, "note": "sim-spec"},
        "brightness test": {"min_lumens": 350, "note": "sim-spec"},
        "stability test": {"max_wobble_mm": 1.0, "note": "sim-spec"},
        "USB-C test": {"usb_c_power_ok": True, "note": "sim-spec"},
        "appearance inspection": {"surface_defects": 0, "note": "sim-spec"},
        "variant-specific test": {"manual_switch_ok": True, "note": "sim-spec"},
    },
    LampVariant.SMART: {
        "Power test": {"min_voltage_v": 4.8, "max_voltage_v": 5.2, "note": "sim-spec"},
        "brightness test": {"min_lumens": 550, "note": "sim-spec"},
        "stability test": {"max_wobble_mm": 1.0, "note": "sim-spec"},
        "USB-C test": {"usb_c_power_ok": True, "note": "sim-spec"},
        "appearance inspection": {"surface_defects": 0, "note": "sim-spec"},
        "variant-specific test": {"touch_dimmer_ok": True, "cct_ok": True, "note": "sim-spec"},
    },
    LampVariant.PREMIUM: {
        "Power test": {"min_voltage_v": 4.8, "max_voltage_v": 5.2, "note": "sim-spec"},
        "brightness test": {"min_lumens": 800, "note": "sim-spec"},
        "stability test": {"max_wobble_mm": 0.8, "note": "sim-spec"},
        "USB-C test": {"usb_c_charging_ok": True, "note": "sim-spec"},
        "appearance inspection": {"surface_defects": 0, "note": "sim-spec"},
        "variant-specific test": {
            "ambient_sensor_ok": True,
            "battery_health_pct": 100,
            "note": "sim-spec",
        },
    },
}


def default_final_test_results(variant: LampVariant) -> dict[str, OperationTestResult]:
    """Build deterministic PASS operation test results for automatic demo mode."""

    criteria = DEFAULT_FINAL_TEST_CRITERIA[variant]
    return {
        operation_name: OperationTestResult(
            measured_values={**dict(spec), "demo_auto_verified": True},
            passed=True,
            defect_reason="",
        )
        for operation_name, spec in criteria.items()
    }


class SimulationSettingsStore:
    """Persist and query automatic/manual operating mode settings in SQLite."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO simulation_settings
                    (singleton_id, auto_demo_mode, auto_demo_orders,
                     auto_inventory_replenishment, auto_qc, auto_final_test,
                     sample_order_quantity, updated_at)
                VALUES (1, 1, 1, 1, 1, 1, ?, ?)
                """,
                (DEFAULT_SIMULATION_SETTINGS.sample_order_quantity, now),
            )

    def get_settings(self) -> SimulationSettings:
        """Return the persisted operating mode settings."""

        with self.database.read_connection() as connection:
            row = connection.execute(
                """
                SELECT auto_demo_mode, auto_demo_orders,
                       auto_inventory_replenishment, auto_qc, auto_final_test,
                       sample_order_quantity
                FROM simulation_settings
                WHERE singleton_id = 1
                """
            ).fetchone()
        if row is None:
            return DEFAULT_SIMULATION_SETTINGS
        return SimulationSettings(
            auto_demo_mode=bool(row["auto_demo_mode"]),
            auto_demo_orders=bool(row["auto_demo_orders"]),
            auto_inventory_replenishment=bool(row["auto_inventory_replenishment"]),
            auto_qc=bool(row["auto_qc"]),
            auto_final_test=bool(row["auto_final_test"]),
            sample_order_quantity=int(row["sample_order_quantity"]),
        )

    def set_demo_mode(self, enabled: bool) -> SimulationSettings:
        """Enable or disable Automatic Demo Mode atomically."""

        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        return self.update_settings(
            auto_demo_mode=enabled,
            auto_demo_orders=enabled,
            auto_inventory_replenishment=enabled,
            auto_qc=enabled,
            auto_final_test=enabled,
        )

    def update_settings(
        self,
        *,
        auto_demo_mode: bool | None = None,
        auto_demo_orders: bool | None = None,
        auto_inventory_replenishment: bool | None = None,
        auto_qc: bool | None = None,
        auto_final_test: bool | None = None,
        sample_order_quantity: int | None = None,
    ) -> SimulationSettings:
        """Persist updated simulation mode settings."""

        current = self.get_settings()
        new_qty = (
            current.sample_order_quantity
            if sample_order_quantity is None
            else int(sample_order_quantity)
        )
        if new_qty <= 0:
            raise ValueError("sample_order_quantity must be positive")
        updated = SimulationSettings(
            auto_demo_mode=(
                current.auto_demo_mode if auto_demo_mode is None else bool(auto_demo_mode)
            ),
            auto_demo_orders=(
                current.auto_demo_orders
                if auto_demo_orders is None
                else bool(auto_demo_orders)
            ),
            auto_inventory_replenishment=(
                current.auto_inventory_replenishment
                if auto_inventory_replenishment is None
                else bool(auto_inventory_replenishment)
            ),
            auto_qc=current.auto_qc if auto_qc is None else bool(auto_qc),
            auto_final_test=(
                current.auto_final_test
                if auto_final_test is None
                else bool(auto_final_test)
            ),
            sample_order_quantity=new_qty,
        )
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                """
                UPDATE simulation_settings
                SET auto_demo_mode = ?,
                    auto_demo_orders = ?,
                    auto_inventory_replenishment = ?,
                    auto_qc = ?,
                    auto_final_test = ?,
                    sample_order_quantity = ?,
                    updated_at = ?
                WHERE singleton_id = 1
                """,
                (
                    int(updated.auto_demo_mode),
                    int(updated.auto_demo_orders),
                    int(updated.auto_inventory_replenishment),
                    int(updated.auto_qc),
                    int(updated.auto_final_test),
                    updated.sample_order_quantity,
                    now,
                ),
            )
        return updated
