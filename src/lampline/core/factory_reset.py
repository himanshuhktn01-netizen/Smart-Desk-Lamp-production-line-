"""Transactional removal of production data while preserving configuration."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.models import MachineState
from lampline.storage.database import Database


FACTORY_RESET_CONFIRMATION = "CLEAR ALL DATA"

_TRANSACTIONAL_TABLES = (
    "assembly_component_genealogy",
    "assembly_material_usage",
    "assembly_operation_records",
    "final_test_operation_records",
    "packaging_material_usage",
    "packaging_operation_records",
    "packaging_records",
    "final_test_records",
    "assembly_records",
    "finished_lamps",
    "component_bin_items",
    "component_quality_inspections",
    "material_transactions",
    "quality_inspections",
    "rework_records",
    "scrap_records",
    "component_batches",
    "component_inventory",
    "production_items",
    "machine_interruption_records",
    "machine_runtime_jobs",
    "fault_action_history",
    "fault_records",
    "mes_processed_factory_events",
    "mes_product_genealogy",
    "mes_work_order_status_history",
    "mes_work_order_tracking",
    "mes_production_queue",
    "mes_engine_order_links",
    "mes_work_orders",
    "mes_next_order_workflows",
    "mes_customer_order_status_history",
    "mes_customer_order_lines",
    "mes_customer_orders",
    "mes_customers",
    "engine_release_requests",
    "factory_notifications",
    "demo_production_runs",
    "production_orders",
    "factory_events",
)

_PRESERVED_TABLES = frozenset(
    {
        "machines",
        "component_bins",
        "raw_material_inventory",
        "bill_of_material_requirements",
        "final_test_criteria",
        "inventory_replenishment_rules",
        "simulation_settings",
        "inventory_bootstrap_state",
        "engine_runtime_state",
        "engine_control_endpoint",
        "engine_host_process",
    }
)

_REPORT_PREFIXES = (
    "Customer-Order-Report-",
    "Production-Report-",
    "Product-Variant-Report-",
    "Quality-Report-",
    "Product-Genealogy-Report-",
    "Daily-Production-Report-",
    "Weekly-Production-Report-",
)
_REPORT_SUFFIXES = {".pdf", ".csv", ".xlsx"}


class FactoryResetService:
    """Clear transactional data and runtime state without rebuilding the engine."""

    def __init__(
        self,
        database: Database,
        engine: ProductionEngine,
        *,
        reports_directory: str | Path = Path("reports"),
    ) -> None:
        if engine.database is not database:
            raise ValueError("factory reset and engine must share a database")
        self.database = database
        self.engine = engine
        self.reports_directory = Path(reports_directory)

    def reset(self, confirmation: str) -> None:
        """Clear production records only after explicit confirmation and safe stop."""

        if confirmation != FACTORY_RESET_CONFIRMATION:
            raise ValueError(
                f"type {FACTORY_RESET_CONFIRMATION!r} exactly to confirm factory reset"
            )
        if self.engine.status is not EngineStatus.STOPPED:
            raise RuntimeError("factory reset is only allowed while the engine is STOPPED")
        if any(
            job.status.value == "RUNNING"
            for station in self.engine.configuration.stations
            for job in self.engine.machine_jobs(station.machine_id)
        ):
            raise RuntimeError("factory reset is refused while operations are active")

        with self._stage_generated_reports() as staged_reports:
            try:
                self._clear_database(staged_reports)
            except Exception:
                staged_reports.restore()
                raise
            self.engine.clear_after_factory_reset()
            staged_reports.remove()

    def _clear_database(self, staged_reports: _StagedReports) -> None:
        now = self.engine._now().isoformat()
        with self.database.transaction() as connection:
            table_names = {
                row[0]
                for row in connection.execute(
                    """
                    SELECT name FROM sqlite_master
                    WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                    """
                )
            }
            classified_tables = set(_TRANSACTIONAL_TABLES) | _PRESERVED_TABLES
            if table_names != classified_tables:
                unclassified = sorted(table_names - classified_tables)
                missing = sorted(classified_tables - table_names)
                raise RuntimeError(
                    "factory reset table classification is out of date "
                    f"(unclassified={unclassified}, missing={missing})"
                )
            connection.execute("PRAGMA defer_foreign_keys = ON")
            connection.execute("DROP TRIGGER IF EXISTS mes_product_genealogy_no_delete")
            for table in _TRANSACTIONAL_TABLES:
                connection.execute(f"DELETE FROM {table}")
            connection.execute(
                "CREATE TRIGGER IF NOT EXISTS mes_product_genealogy_no_delete\n"
                "    BEFORE DELETE ON mes_product_genealogy\n"
                "    BEGIN\n"
                "        SELECT RAISE(ABORT, 'product genealogy is immutable');\n"
                "    END"
            )
            connection.execute("DELETE FROM sqlite_sequence")
            connection.execute(
                "UPDATE machines SET state = ?",
                (MachineState.IDLE.value,),
            )
            connection.execute(
                """
                UPDATE raw_material_inventory SET quantity = 0
                """
            )
            connection.execute(
                """
                UPDATE inventory_bootstrap_state
                SET initialized = 0, initialized_at = NULL
                WHERE singleton_id = 1
                """
            )
            connection.execute(
                """
                UPDATE engine_runtime_state
                SET status = ?, simulation_time_seconds = 0,
                    last_assembly_release_seconds = NULL, updated_at = ?
                WHERE singleton_id = 1
                """,
                (EngineStatus.STOPPED.value, now),
            )
            staged_reports.delete_staged()

    def _stage_generated_reports(self) -> _StagedReports:
        if not self.reports_directory.is_dir():
            return _StagedReports(None, None, ())
        report_files = tuple(
            path
            for path in self.reports_directory.iterdir()
            if path.is_file()
            and path.suffix.casefold() in _REPORT_SUFFIXES
            and path.name.startswith(_REPORT_PREFIXES)
        )
        if not report_files:
            return _StagedReports(None, None, ())

        staging_directory = Path(
            tempfile.mkdtemp(prefix=".factory-reset-", dir=self.reports_directory)
        )
        backup_directory = Path(
            tempfile.mkdtemp(prefix=".factory-reset-backup-", dir=self.reports_directory)
        )
        moved: list[tuple[Path, Path]] = []
        try:
            for report in report_files:
                staged = staging_directory / report.name
                report.replace(staged)
                moved.append((report, staged))
                shutil.copy2(staged, backup_directory / report.name)
        except Exception:
            _StagedReports(
                staging_directory, backup_directory, tuple(moved)
            ).restore()
            raise
        return _StagedReports(staging_directory, backup_directory, tuple(moved))


class _StagedReports:
    def __init__(
        self,
        directory: Path | None,
        backup_directory: Path | None,
        files: tuple[tuple[Path, Path], ...],
    ) -> None:
        self.directory = directory
        self.backup_directory = backup_directory
        self.files = files
        self._settled = False

    def __enter__(self) -> _StagedReports:
        return self

    def __exit__(self, exception_type: object, *_: object) -> bool:
        if exception_type is not None and not self._settled:
            self.restore()
        return False

    def restore(self) -> None:
        if self._settled:
            return
        for original, staged in reversed(self.files):
            if staged.exists():
                staged.replace(original)
            elif self.backup_directory is not None:
                backup = self.backup_directory / original.name
                if backup.exists():
                    shutil.copy2(backup, original)
        self._remove_directories()
        self._settled = True

    def delete_staged(self) -> None:
        if self.directory is None:
            return
        for _, staged in self.files:
            if staged.exists():
                staged.unlink()
        self.directory.rmdir()

    def remove(self) -> None:
        self._settled = True
        self._remove_directories()

    def _remove_directories(self) -> None:
        for directory in (self.directory, self.backup_directory):
            if directory is not None and directory.exists():
                shutil.rmtree(directory)
