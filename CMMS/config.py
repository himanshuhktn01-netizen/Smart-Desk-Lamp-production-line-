"""CMMS defaults sourced from the production line's static station registry."""

from __future__ import annotations

from pathlib import Path

from lampline.production.stations import STATIONS


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MAINTENANCE_DATABASE_PATH = PROJECT_ROOT / "data" / "cmms.db"
DEFAULT_MACHINE_REGISTRY = tuple(
    (station.machine_id, station.name) for station in STATIONS
)
