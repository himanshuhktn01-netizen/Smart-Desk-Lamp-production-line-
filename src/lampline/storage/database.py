"""SQLite persistence for the smart lamp production line.

The database owns one connection for writes. Read operations use independent
SQLite connections opened in URI read-only mode.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Iterator, Optional

from lampline.core.events import FactoryEvent
from lampline.core.models import (
    ComponentType,
    Fault,
    FaultSeverity,
    Machine,
    MachineState,
    ProductionItem,
    LampVariant,
)
from lampline.storage.sqlite_driver import sqlite3


SCHEMA_VERSION = 14
DEFAULT_DATABASE_PATH = Path("data") / "lampline.db"
BUSY_TIMEOUT_SECONDS = 5.0

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS machines (
        machine_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        state TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS production_items (
        item_id TEXT PRIMARY KEY,
        variant TEXT NOT NULL,
        components_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS component_inventory (
        component_type TEXT PRIMARY KEY,
        quantity INTEGER NOT NULL CHECK (quantity >= 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS quality_inspections (
        inspection_id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL REFERENCES production_items(item_id),
        passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
        notes TEXT NOT NULL DEFAULT '',
        inspected_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fault_records (
        fault_id TEXT PRIMARY KEY,
        severity TEXT NOT NULL,
        description TEXT NOT NULL,
        code TEXT NOT NULL DEFAULT '',
        machine_id TEXT REFERENCES machines(machine_id),
        timestamp TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS factory_events (
        event_id TEXT PRIMARY KEY,
        timestamp TEXT NOT NULL,
        event_type TEXT NOT NULL,
        details_json TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_quality_inspections_item_id
    ON quality_inspections(item_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fault_records_machine_id
    ON fault_records(machine_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_factory_events_timestamp
    ON factory_events(timestamp)
    """,
)

_MIGRATION_2 = (
    """
    CREATE TABLE IF NOT EXISTS component_batches (
        batch_id TEXT PRIMARY KEY,
        component_type TEXT NOT NULL,
        machine_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN (
                'READY_FOR_QUALITY_INSPECTION', 'APPROVED',
                'REWORK_REQUIRED', 'SCRAP_REQUIRED', 'SCRAPPED'
            )
        ),
        registered_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS component_bins (
        component_type TEXT PRIMARY KEY,
        machine_id TEXT NOT NULL UNIQUE,
        capacity INTEGER NOT NULL CHECK (capacity > 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS component_bin_items (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL UNIQUE REFERENCES component_batches(batch_id),
        component_type TEXT NOT NULL REFERENCES component_bins(component_type),
        deposited_at TEXT NOT NULL,
        consumed_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_component_bin_fifo
    ON component_bin_items(component_type, consumed_at, sequence)
    """,
    """
    CREATE TABLE IF NOT EXISTS raw_material_inventory (
        material_name TEXT PRIMARY KEY,
        quantity REAL NOT NULL CHECK (quantity >= 0),
        unit TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS material_transactions (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        transaction_id TEXT NOT NULL UNIQUE,
        material_name TEXT NOT NULL REFERENCES raw_material_inventory(material_name),
        transaction_type TEXT NOT NULL CHECK (
            transaction_type IN ('RECEIPT', 'CONSUMPTION', 'ADJUSTMENT')
        ),
        quantity REAL NOT NULL,
        balance_after REAL NOT NULL CHECK (balance_after >= 0),
        reason TEXT NOT NULL DEFAULT '',
        occurred_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bill_of_material_requirements (
        bom_name TEXT NOT NULL,
        material_name TEXT NOT NULL
            REFERENCES raw_material_inventory(material_name),
        quantity_per_lamp REAL NOT NULL CHECK (quantity_per_lamp > 0),
        PRIMARY KEY (bom_name, material_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS component_quality_inspections (
        inspection_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        inspection_id TEXT NOT NULL UNIQUE,
        component_batch_id TEXT NOT NULL REFERENCES component_batches(batch_id),
        machine_id TEXT NOT NULL,
        inspected_at TEXT NOT NULL,
        result TEXT NOT NULL CHECK (
            result IN ('PASS', 'REWORK_REQUIRED', 'SCRAP_REQUIRED')
        ),
        defect_description TEXT NOT NULL DEFAULT '',
        defect_reason TEXT NOT NULL DEFAULT '',
        repairable INTEGER CHECK (repairable IN (0, 1))
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_component_inspections_batch
    ON component_quality_inspections(component_batch_id, inspection_sequence)
    """,
    """
    CREATE TABLE IF NOT EXISTS rework_records (
        rework_id TEXT PRIMARY KEY,
        component_batch_id TEXT NOT NULL UNIQUE
            REFERENCES component_batches(batch_id),
        origin_inspection_id TEXT NOT NULL
            REFERENCES component_quality_inspections(inspection_id),
        component_type TEXT NOT NULL,
        defect_reason TEXT NOT NULL,
        repair_actions TEXT NOT NULL DEFAULT '',
        assigned_to TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        repaired_at TEXT,
        completed_at TEXT,
        reinspection_id TEXT
            REFERENCES component_quality_inspections(inspection_id),
        status TEXT NOT NULL CHECK (
            status IN ('OPEN', 'AWAITING_REINSPECTION', 'COMPLETED', 'FAILED')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scrap_records (
        scrap_id TEXT PRIMARY KEY,
        component_batch_id TEXT NOT NULL UNIQUE
            REFERENCES component_batches(batch_id),
        inspection_id TEXT NOT NULL
            REFERENCES component_quality_inspections(inspection_id),
        reason TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('QUALITY_CONTROL', 'REWORK')),
        scrapped_at TEXT NOT NULL
    )
    """,
)

_MIGRATION_3 = (
    """
    CREATE TABLE IF NOT EXISTS finished_lamps (
        lamp_id TEXT PRIMARY KEY,
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        assembled_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN (
                'ASSEMBLED', 'TESTED_PASS', 'REWORK_REQUIRED',
                'SCRAP_REQUIRED', 'PACKAGED'
            )
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assembly_records (
        assembly_id TEXT PRIMARY KEY,
        lamp_id TEXT NOT NULL UNIQUE REFERENCES finished_lamps(lamp_id),
        machine_id TEXT NOT NULL,
        assembled_at TEXT NOT NULL,
        cycle_time_seconds INTEGER NOT NULL CHECK (cycle_time_seconds > 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assembly_component_genealogy (
        assembly_id TEXT NOT NULL REFERENCES assembly_records(assembly_id),
        lamp_id TEXT NOT NULL REFERENCES finished_lamps(lamp_id),
        component_type TEXT NOT NULL,
        component_batch_id TEXT NOT NULL UNIQUE
            REFERENCES component_batches(batch_id),
        PRIMARY KEY (assembly_id, component_type),
        UNIQUE (lamp_id, component_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assembly_operation_records (
        assembly_id TEXT NOT NULL REFERENCES assembly_records(assembly_id),
        operation_index INTEGER NOT NULL,
        operation_name TEXT NOT NULL,
        duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
        PRIMARY KEY (assembly_id, operation_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assembly_material_usage (
        assembly_id TEXT NOT NULL REFERENCES assembly_records(assembly_id),
        material_name TEXT NOT NULL,
        quantity REAL NOT NULL CHECK (quantity > 0),
        transaction_id TEXT NOT NULL UNIQUE
            REFERENCES material_transactions(transaction_id),
        PRIMARY KEY (assembly_id, material_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS final_test_criteria (
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        operation_name TEXT NOT NULL,
        criteria_json TEXT NOT NULL,
        PRIMARY KEY (variant, operation_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS final_test_records (
        test_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        test_id TEXT NOT NULL UNIQUE,
        lamp_id TEXT NOT NULL REFERENCES finished_lamps(lamp_id),
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        outcome TEXT NOT NULL CHECK (
            outcome IN ('PASS', 'REWORK_REQUIRED', 'SCRAP_REQUIRED')
        ),
        tested_at TEXT NOT NULL,
        defect_reason TEXT NOT NULL DEFAULT '',
        criteria_json TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_final_tests_lamp
    ON final_test_records(lamp_id, test_sequence)
    """,
    """
    CREATE TABLE IF NOT EXISTS final_test_operation_records (
        test_id TEXT NOT NULL REFERENCES final_test_records(test_id),
        operation_index INTEGER NOT NULL,
        operation_name TEXT NOT NULL,
        duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
        passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
        measured_values_json TEXT NOT NULL,
        defect_reason TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (test_id, operation_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS packaging_records (
        package_id TEXT PRIMARY KEY,
        lamp_id TEXT NOT NULL UNIQUE REFERENCES finished_lamps(lamp_id),
        final_test_id TEXT NOT NULL REFERENCES final_test_records(test_id),
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        packaged_at TEXT NOT NULL,
        shipping_information_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS packaging_operation_records (
        package_id TEXT NOT NULL REFERENCES packaging_records(package_id),
        operation_index INTEGER NOT NULL,
        operation_name TEXT NOT NULL,
        duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
        PRIMARY KEY (package_id, operation_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS packaging_material_usage (
        package_id TEXT NOT NULL REFERENCES packaging_records(package_id),
        material_name TEXT NOT NULL,
        quantity REAL NOT NULL CHECK (quantity > 0),
        transaction_id TEXT NOT NULL UNIQUE
            REFERENCES material_transactions(transaction_id),
        PRIMARY KEY (package_id, material_name)
    )
    """,
)

_MIGRATION_4 = (
    """
    CREATE TABLE IF NOT EXISTS production_orders (
        order_id TEXT PRIMARY KEY,
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        status TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        shipping_information_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS machine_runtime_jobs (
        job_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL REFERENCES production_orders(order_id),
        machine_id TEXT NOT NULL REFERENCES machines(machine_id),
        job_type TEXT NOT NULL CHECK (
            job_type IN ('COMPONENT', 'ASSEMBLY', 'FINAL_TEST', 'PACKAGING')
        ),
        component_type TEXT,
        subject_id TEXT,
        status TEXT NOT NULL CHECK (
            status IN (
                'QUEUED', 'RUNNING',                 'WAITING_QC', 'WAITING_BIN', 'WAITING_REWORK',
                'WAITING_FINAL_TEST', 'WAITING_MATERIAL', 'PAUSED',
                'COMPLETED', 'INTERRUPTED', 'SCRAPPED'
            )
        ),
        operation_index INTEGER NOT NULL DEFAULT 0 CHECK (operation_index >= 0),
        operation_elapsed_seconds REAL NOT NULL DEFAULT 0
            CHECK (operation_elapsed_seconds >= 0),
        total_elapsed_seconds REAL NOT NULL DEFAULT 0
            CHECK (total_elapsed_seconds >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_runtime_jobs_machine_status
    ON machine_runtime_jobs(machine_id, status, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_runtime_jobs_order
    ON machine_runtime_jobs(order_id, job_type, component_type, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS machine_interruption_records (
        interruption_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES machine_runtime_jobs(job_id),
        order_id TEXT NOT NULL REFERENCES production_orders(order_id),
        machine_id TEXT NOT NULL REFERENCES machines(machine_id),
        subject_id TEXT,
        operation_index INTEGER NOT NULL CHECK (operation_index >= 0),
        operation_name TEXT NOT NULL,
        operation_elapsed_seconds REAL NOT NULL
            CHECK (operation_elapsed_seconds >= 0),
        total_elapsed_seconds REAL NOT NULL CHECK (total_elapsed_seconds >= 0),
        interrupted_at TEXT NOT NULL,
        reason TEXT NOT NULL,
        resolved_at TEXT,
        disposition TEXT,
        inspection_notes TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_interruptions_unresolved
    ON machine_interruption_records(resolved_at, interrupted_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_runtime_state (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        status TEXT NOT NULL CHECK (
            status IN ('STOPPED', 'RUNNING', 'STOPPING', 'HELD')
        ),
        simulation_time_seconds REAL NOT NULL DEFAULT 0
            CHECK (simulation_time_seconds >= 0),
        speed REAL NOT NULL DEFAULT 12 CHECK (speed >= 1 AND speed <= 20),
        last_assembly_release_seconds REAL,
        updated_at TEXT NOT NULL
    )
    """,
)

_MIGRATION_5 = (
    "ALTER TABLE fault_records ADD COLUMN condition_key TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE fault_records ADD COLUMN acknowledged_by TEXT",
    "ALTER TABLE fault_records ADD COLUMN acknowledged_at TEXT",
    "ALTER TABLE fault_records ADD COLUMN notification_closed_at TEXT",
    "ALTER TABLE fault_records ADD COLUMN resolved_by TEXT",
    "ALTER TABLE fault_records ADD COLUMN resolved_at TEXT",
    "ALTER TABLE fault_records ADD COLUMN resolution_notes TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE fault_records ADD COLUMN resolution_disposition TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE fault_records ADD COLUMN affected_work_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE fault_records ADD COLUMN recovery_completed_at TEXT",
    """
    ALTER TABLE machine_interruption_records ADD COLUMN fault_id TEXT
        REFERENCES fault_records(fault_id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_fault_active_condition
    ON fault_records(COALESCE(machine_id, ''), condition_key)
    WHERE (
        resolved_at IS NULL OR (
            severity IN ('Critical', 'Emergency')
            AND recovery_completed_at IS NULL
        )
    ) AND condition_key <> ''
    """,
    """
    CREATE TABLE IF NOT EXISTS fault_action_history (
        history_id TEXT PRIMARY KEY,
        fault_id TEXT NOT NULL REFERENCES fault_records(fault_id),
        action TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fault_action_history_fault
    ON fault_action_history(fault_id, occurred_at, history_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_machine_interruptions_fault
    ON machine_interruption_records(fault_id, resolved_at)
    """,
)

_MIGRATION_6 = (
    """
    CREATE TABLE IF NOT EXISTS mes_customers (
        customer_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        contact_information TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_customer_orders (
        customer_order_id TEXT PRIMARY KEY,
        customer_id TEXT NOT NULL REFERENCES mes_customers(customer_id),
        created_at TEXT NOT NULL,
        requested_delivery_at TEXT NOT NULL,
        priority TEXT NOT NULL CHECK (
            priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT')
        ),
        status TEXT NOT NULL CHECK (
            status IN ('DRAFT', 'CONFIRMED', 'COMPLETED', 'CANCELLED')
        ),
        is_sample INTEGER NOT NULL DEFAULT 0 CHECK (is_sample IN (0, 1)),
        notes TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_customer_order_lines (
        customer_order_id TEXT NOT NULL
            REFERENCES mes_customer_orders(customer_order_id) ON DELETE CASCADE,
        line_number INTEGER NOT NULL CHECK (line_number > 0),
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        ordered_quantity INTEGER NOT NULL CHECK (ordered_quantity > 0),
        PRIMARY KEY (customer_order_id, line_number),
        UNIQUE (customer_order_id, variant)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_work_orders (
        work_order_id TEXT PRIMARY KEY,
        customer_order_id TEXT NOT NULL
            REFERENCES mes_customer_orders(customer_order_id),
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        ordered_quantity INTEGER NOT NULL CHECK (ordered_quantity > 0),
        planned_quantity INTEGER NOT NULL CHECK (planned_quantity >= 0),
        actual_completed_quantity INTEGER NOT NULL DEFAULT 0
            CHECK (actual_completed_quantity >= 0),
        created_at TEXT NOT NULL,
        start_at TEXT,
        completion_at TEXT,
        status TEXT NOT NULL CHECK (
            status IN (
                'DRAFT', 'QUEUED', 'IN_PROGRESS',
                'COMPLETED', 'ON_HOLD', 'CANCELLED'
            )
        ),
        engine_order_ids_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_mes_work_order_line
    ON mes_work_orders(customer_order_id, variant)
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_production_queue (
        work_order_id TEXT PRIMARY KEY
            REFERENCES mes_work_orders(work_order_id) ON DELETE CASCADE,
        queue_position INTEGER NOT NULL CHECK (queue_position > 0),
        planned_start_at TEXT,
        delivery_at TEXT NOT NULL,
        priority TEXT NOT NULL CHECK (
            priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT')
        ),
        status TEXT NOT NULL CHECK (
            status IN ('QUEUED', 'IN_PROGRESS', 'ON_HOLD', 'COMPLETED', 'CANCELLED')
        )
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_mes_queue_position
    ON mes_production_queue(queue_position)
    """,
)

_MIGRATION_7 = (
    """
    CREATE TABLE IF NOT EXISTS mes_engine_order_links (
        engine_order_id TEXT PRIMARY KEY
            REFERENCES production_orders(order_id),
        work_order_id TEXT NOT NULL
            REFERENCES mes_work_orders(work_order_id),
        customer_order_id TEXT NOT NULL
            REFERENCES mes_customer_orders(customer_order_id),
        UNIQUE (engine_order_id, work_order_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_work_order_tracking (
        work_order_id TEXT PRIMARY KEY
            REFERENCES mes_work_orders(work_order_id) ON DELETE CASCADE,
        customer_order_id TEXT NOT NULL
            REFERENCES mes_customer_orders(customer_order_id),
        engine_order_ids_json TEXT NOT NULL DEFAULT '[]',
        current_stage TEXT NOT NULL DEFAULT 'Queued',
        production_start_at TEXT,
        last_update_at TEXT NOT NULL,
        completion_at TEXT,
        actual_completed_quantity INTEGER NOT NULL DEFAULT 0
            CHECK (actual_completed_quantity >= 0),
        rejected_quantity INTEGER NOT NULL DEFAULT 0
            CHECK (rejected_quantity >= 0),
        reworked_quantity INTEGER NOT NULL DEFAULT 0
            CHECK (reworked_quantity >= 0),
        scrapped_quantity INTEGER NOT NULL DEFAULT 0
            CHECK (scrapped_quantity >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_work_order_status_history (
        history_id TEXT PRIMARY KEY,
        work_order_id TEXT NOT NULL
            REFERENCES mes_work_orders(work_order_id) ON DELETE CASCADE,
        from_status TEXT NOT NULL,
        to_status TEXT NOT NULL,
        stage TEXT NOT NULL,
        changed_at TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_mes_status_history_work_order
    ON mes_work_order_status_history(work_order_id, changed_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_product_genealogy (
        lamp_id TEXT PRIMARY KEY REFERENCES finished_lamps(lamp_id),
        customer_order_id TEXT NOT NULL
            REFERENCES mes_customer_orders(customer_order_id),
        work_order_id TEXT NOT NULL
            REFERENCES mes_work_orders(work_order_id),
        engine_order_id TEXT NOT NULL
            REFERENCES production_orders(order_id),
        variant TEXT NOT NULL CHECK (variant IN ('Basic', 'Smart', 'Premium')),
        aluminium_base_batch_id TEXT NOT NULL
            REFERENCES component_batches(batch_id),
        adjustable_arm_batch_id TEXT NOT NULL
            REFERENCES component_batches(batch_id),
        plastic_housing_batch_id TEXT NOT NULL
            REFERENCES component_batches(batch_id),
        led_module_batch_id TEXT NOT NULL
            REFERENCES component_batches(batch_id),
        assembly_record_id TEXT NOT NULL
            REFERENCES assembly_records(assembly_id),
        final_test_record_id TEXT NOT NULL
            REFERENCES final_test_records(test_id),
        packaging_record_id TEXT NOT NULL
            REFERENCES packaging_records(package_id),
        recorded_at TEXT NOT NULL,
        UNIQUE (lamp_id, work_order_id),
        UNIQUE (packaging_record_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_mes_genealogy_work_order
    ON mes_product_genealogy(work_order_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_mes_genealogy_customer_order
    ON mes_product_genealogy(customer_order_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS mes_processed_factory_events (
        event_id TEXT PRIMARY KEY REFERENCES factory_events(event_id),
        processed_at TEXT NOT NULL
    )
    """,
    """
    INSERT OR IGNORE INTO mes_work_order_tracking
        (work_order_id, customer_order_id, engine_order_ids_json, current_stage,
         production_start_at, last_update_at, completion_at,
         actual_completed_quantity, rejected_quantity, reworked_quantity,
         scrapped_quantity)
    SELECT work_order_id, customer_order_id, engine_order_ids_json,
           CASE status
               WHEN 'DRAFT' THEN 'Draft'
               WHEN 'QUEUED' THEN 'Queued'
               WHEN 'IN_PROGRESS' THEN 'In Progress'
               WHEN 'COMPLETED' THEN 'Completed'
               WHEN 'ON_HOLD' THEN 'On Hold'
               WHEN 'CANCELLED' THEN 'Cancelled'
           END,
           start_at, created_at, completion_at,
           actual_completed_quantity, 0, 0, 0
    FROM mes_work_orders
    """,
    """
    INSERT OR IGNORE INTO mes_work_order_status_history
        (history_id, work_order_id, from_status, to_status, stage, changed_at,
         details_json)
    SELECT work_order_id || ':initial', work_order_id, '', status,
           CASE status
               WHEN 'DRAFT' THEN 'Draft'
               WHEN 'QUEUED' THEN 'Queued'
               WHEN 'IN_PROGRESS' THEN 'In Progress'
               WHEN 'COMPLETED' THEN 'Completed'
               WHEN 'ON_HOLD' THEN 'On Hold'
               WHEN 'CANCELLED' THEN 'Cancelled'
           END,
           created_at, '{"source":"schema_migration"}'
    FROM mes_work_orders
    """,
    """
    CREATE TRIGGER IF NOT EXISTS mes_product_genealogy_no_update
    BEFORE UPDATE ON mes_product_genealogy
    BEGIN
        SELECT RAISE(ABORT, 'product genealogy is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS mes_product_genealogy_no_delete
    BEFORE DELETE ON mes_product_genealogy
    BEGIN
        SELECT RAISE(ABORT, 'product genealogy is immutable');
    END
    """,
)

_MIGRATION_8 = (
    "ALTER TABLE production_orders ADD COLUMN request_key TEXT",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_production_orders_request_key
    ON production_orders(request_key)
    WHERE request_key IS NOT NULL
    """,
)

_MIGRATION_9 = (
    "DROP INDEX IF EXISTS idx_production_orders_request_key",
    """
    CREATE INDEX idx_production_orders_request_key
    ON production_orders(request_key)
    WHERE request_key IS NOT NULL
    """,
)

_MIGRATION_10 = (
    "ALTER TABLE mes_customer_orders ADD COLUMN completion_at TEXT",
    """
    UPDATE mes_customer_orders
    SET completion_at = (
        SELECT MAX(work.completion_at)
        FROM mes_work_orders AS work
        WHERE work.customer_order_id = mes_customer_orders.customer_order_id
    )
    WHERE status = 'COMPLETED'
        AND EXISTS (
            SELECT 1 FROM mes_work_orders AS work
            WHERE work.customer_order_id = mes_customer_orders.customer_order_id
        )
        AND NOT EXISTS (
            SELECT 1 FROM mes_work_orders AS work
            WHERE work.customer_order_id = mes_customer_orders.customer_order_id
                AND work.actual_completed_quantity < work.ordered_quantity
        )
    """,
    """
    CREATE TABLE mes_customer_order_status_history (
        history_id TEXT PRIMARY KEY,
        customer_order_id TEXT NOT NULL
            REFERENCES mes_customer_orders(customer_order_id) ON DELETE CASCADE,
        from_status TEXT NOT NULL,
        to_status TEXT NOT NULL,
        changed_at TEXT NOT NULL,
        details_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX idx_mes_customer_order_history
    ON mes_customer_order_status_history(customer_order_id, changed_at, history_id)
    """,
    """
    INSERT INTO mes_customer_order_status_history
        (history_id, customer_order_id, from_status, to_status, changed_at,
         details_json)
    SELECT customer_order_id || ':schema-migration', customer_order_id, '',
           status, COALESCE(completion_at, created_at),
           '{"source":"schema_migration"}'
    FROM mes_customer_orders
    """,
    """
    CREATE TABLE mes_next_order_workflows (
        completed_customer_order_id TEXT PRIMARY KEY
            REFERENCES mes_customer_orders(customer_order_id),
        decision TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (decision IN ('PENDING', 'YES', 'NO')),
        prompted_at TEXT NOT NULL,
        decided_at TEXT,
        report_path TEXT,
        creation_mode TEXT CHECK (creation_mode IN ('MANUAL', 'SAMPLE')),
        next_customer_order_id TEXT UNIQUE,
        next_customer_id TEXT REFERENCES mes_customers(customer_id)
    )
    """,
)

_MIGRATION_11 = (
    """
    CREATE TABLE engine_release_requests (
        request_id TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN ('PENDING', 'ACKNOWLEDGED', 'REJECTED')
        ),
        response_json TEXT,
        error_message TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX idx_engine_release_requests_status
    ON engine_release_requests(status, updated_at)
    """,
)

_MIGRATION_12 = (
    """
    CREATE TABLE engine_control_endpoint (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        host TEXT NOT NULL CHECK (host = '127.0.0.1'),
        port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
        token TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_MIGRATION_13 = (
    """
    CREATE TABLE IF NOT EXISTS simulation_settings (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        auto_demo_mode INTEGER NOT NULL DEFAULT 1 CHECK (auto_demo_mode IN (0, 1)),
        auto_demo_orders INTEGER NOT NULL DEFAULT 1 CHECK (auto_demo_orders IN (0, 1)),
        auto_inventory_replenishment INTEGER NOT NULL DEFAULT 1
            CHECK (auto_inventory_replenishment IN (0, 1)),
        auto_qc INTEGER NOT NULL DEFAULT 1 CHECK (auto_qc IN (0, 1)),
        auto_final_test INTEGER NOT NULL DEFAULT 1 CHECK (auto_final_test IN (0, 1)),
        sample_order_quantity INTEGER NOT NULL DEFAULT 5
            CHECK (sample_order_quantity > 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inventory_bootstrap_state (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        initialized INTEGER NOT NULL DEFAULT 0 CHECK (initialized IN (0, 1)),
        initialized_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inventory_replenishment_rules (
        material_name TEXT PRIMARY KEY
            REFERENCES raw_material_inventory(material_name),
        category TEXT NOT NULL CHECK (category IN ('raw', 'purchased')),
        reorder_threshold REAL NOT NULL CHECK (reorder_threshold >= 0),
        target_level REAL NOT NULL CHECK (target_level > 0),
        last_replenished_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS factory_notifications (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        notification_id TEXT NOT NULL UNIQUE,
        dedup_key TEXT NOT NULL UNIQUE,
        timestamp TEXT NOT NULL,
        event_type TEXT NOT NULL,
        severity TEXT NOT NULL
            CHECK (severity IN ('INFO', 'WARNING', 'CRITICAL', 'SUCCESS')),
        message TEXT NOT NULL,
        machine_id TEXT,
        order_id TEXT,
        component_id TEXT,
        acknowledged INTEGER NOT NULL DEFAULT 0
            CHECK (acknowledged IN (0, 1)),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_factory_notifications_seq
    ON factory_notifications(sequence DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_host_process (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        pid INTEGER NOT NULL,
        started_at TEXT NOT NULL
    )
    """,
)

_MIGRATION_14 = (
    """
    CREATE TABLE IF NOT EXISTS demo_production_runs (
        run_id TEXT PRIMARY KEY,
        profile TEXT NOT NULL CHECK (profile IN ('BASIC_ONLY', 'MULTI_VARIANT')),
        status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'COMPLETED', 'STOPPED')),
        generated_order_count INTEGER NOT NULL DEFAULT 0
            CHECK (generated_order_count BETWEEN 0 AND 10),
        completed_order_count INTEGER NOT NULL DEFAULT 0
            CHECK (completed_order_count BETWEEN 0 AND 10),
        packaged_quantity INTEGER NOT NULL DEFAULT 0 CHECK (packaged_quantity >= 0),
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        completed_at TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_demo_production_runs_active
        ON demo_production_runs(status) WHERE status = 'ACTIVE'
    """,
)


def _serialize_timestamp(value: datetime) -> str:
    """Serialize an aware datetime as a normalized UTC ISO 8601 value."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def _parse_timestamp(value: str) -> datetime:
    """Parse an ISO 8601 timestamp and ensure the result is timezone-aware."""

    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("stored timestamp must be timezone-aware")
    return parsed


class Database:
    """Application-owned SQLite database access layer.

    Constructing the database initializes its schema by default. The writer
    connection is retained by this instance until :meth:`close` is called.
    """

    def __init__(
        self,
        path: str | Path = DEFAULT_DATABASE_PATH,
        *,
        initialize: bool = True,
        busy_timeout: float = BUSY_TIMEOUT_SECONDS,
    ) -> None:
        if busy_timeout < 0:
            raise ValueError("busy_timeout must be non-negative")
        self.path = Path(path)
        self.busy_timeout = busy_timeout
        self._connection: Optional[sqlite3.Connection] = None
        if initialize:
            self.initialize()

    def initialize(self) -> None:
        """Create or migrate the database to the current schema version."""

        if self._connection is not None:
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(
                f"PRAGMA busy_timeout = {int(self.busy_timeout * 1000)}"
            )
            connection.execute("PRAGMA foreign_keys = ON")
            wal_deadline = time.monotonic() + self.busy_timeout
            while True:
                try:
                    journal_mode = connection.execute(
                        "PRAGMA journal_mode = WAL"
                    ).fetchone()[0]
                    break
                except sqlite3.OperationalError as error:
                    if (
                        "locked" not in str(error).casefold()
                        or time.monotonic() >= wal_deadline
                    ):
                        raise
                    time.sleep(min(0.05, wal_deadline - time.monotonic()))
            if str(journal_mode).lower() != "wal":
                raise RuntimeError(f"Unable to enable WAL journal mode: {journal_mode}")

            with self._transaction_on(connection):
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema version {version} is newer than supported "
                        f"version {SCHEMA_VERSION}"
                    )
                if version < 1:
                    for statement in _SCHEMA:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 1")
                    version = 1
                if version < 2:
                    for statement in _MIGRATION_2:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 2")
                    version = 2
                if version < 3:
                    for statement in _MIGRATION_3:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 3")
                    version = 3
                if version < 4:
                    for statement in _MIGRATION_4:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 4")
                    version = 4
                if version < 5:
                    for statement in _MIGRATION_5:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 5")
                    version = 5
                if version < 6:
                    for statement in _MIGRATION_6:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 6")
                    version = 6
                if version < 7:
                    for statement in _MIGRATION_7:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 7")
                    version = 7
                if version < 8:
                    for statement in _MIGRATION_8:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 8")
                    version = 8
                if version < 9:
                    for statement in _MIGRATION_9:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 9")
                    version = 9
                if version < 10:
                    for statement in _MIGRATION_10:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 10")
                    version = 10
                if version < 11:
                    for statement in _MIGRATION_11:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 11")
                    version = 11
                if version < 12:
                    for statement in _MIGRATION_12:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 12")
                    version = 12
                if version < 13:
                    for statement in _MIGRATION_13:
                        connection.execute(statement)
                    connection.execute("PRAGMA user_version = 13")
                    version = 13
                if version < 14:
                    for statement in _MIGRATION_14:
                        connection.execute(statement)
                    order_columns = {
                        row["name"]
                        for row in connection.execute(
                            "PRAGMA table_info(mes_customer_orders)"
                        )
                    }
                    if "demo_run_id" not in order_columns:
                        connection.execute(
                            """
                            ALTER TABLE mes_customer_orders
                                ADD COLUMN demo_run_id TEXT
                                REFERENCES demo_production_runs(run_id)
                            """
                        )
                    if "demo_order_number" not in order_columns:
                        connection.execute(
                            """
                            ALTER TABLE mes_customer_orders
                                ADD COLUMN demo_order_number INTEGER
                            """
                        )
                    connection.execute(
                        """
                        CREATE UNIQUE INDEX IF NOT EXISTS
                            uq_mes_customer_orders_demo_run_number
                        ON mes_customer_orders(demo_run_id, demo_order_number)
                        WHERE demo_run_id IS NOT NULL
                        """
                    )
                    connection.execute("PRAGMA user_version = 14")
        except Exception:
            connection.close()
            raise

        self._connection = connection

    @staticmethod
    @contextmanager
    def _transaction_on(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """Run a transaction on a connection, rolling back if it fails."""

        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a write transaction and roll it back if the body raises."""

        with self._transaction_on(self._writer()) as connection:
            yield connection

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a short-lived connection that SQLite enforces as read-only."""

        self._writer()
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(
            uri,
            uri=True,
            timeout=self.busy_timeout,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute(
                f"PRAGMA busy_timeout = {int(self.busy_timeout * 1000)}"
            )
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
        finally:
            connection.close()

    def close(self) -> None:
        """Close the owned writer connection; repeated calls are harmless."""

        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def __enter__(self) -> Database:
        """Allow the database to be managed with a ``with`` statement."""

        self._writer()
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_value: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        """Close the writer connection when leaving a ``with`` statement."""

        self.close()

    def _writer(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("Database is not initialized or has been closed")
        return self._connection

    @staticmethod
    def _machine_from_row(row: sqlite3.Row) -> Machine:
        return Machine(
            machine_id=row["machine_id"],
            name=row["name"],
            state=MachineState(row["state"]),
            description=row["description"],
        )

    @staticmethod
    def _item_from_row(row: sqlite3.Row) -> ProductionItem:
        return ProductionItem(
            item_id=row["item_id"],
            variant=LampVariant(row["variant"]),
            components=tuple(
                ComponentType(value) for value in json.loads(row["components_json"])
            ),
            created_at=_parse_timestamp(row["created_at"]),
        )

    @staticmethod
    def _fault_from_row(row: sqlite3.Row) -> Fault:
        return Fault(
            fault_id=row["fault_id"],
            severity=FaultSeverity(row["severity"]),
            description=row["description"],
            code=row["code"],
            machine_id=row["machine_id"],
            timestamp=_parse_timestamp(row["timestamp"]),
        )

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> FactoryEvent:
        return FactoryEvent(
            event_id=row["event_id"],
            timestamp=_parse_timestamp(row["timestamp"]),
            event_type=row["event_type"],
            details=json.loads(row["details_json"]),
        )

    def insert_machine(self, machine: Machine) -> None:
        """Insert a machine record."""

        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO machines (machine_id, name, state, description)
                VALUES (?, ?, ?, ?)
                """,
                (machine.machine_id, machine.name, machine.state.value, machine.description),
            )

    def get_machine(self, machine_id: str) -> Optional[Machine]:
        """Retrieve a machine by identifier."""

        with self.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM machines WHERE machine_id = ?", (machine_id,)
            ).fetchone()
        return None if row is None else self._machine_from_row(row)

    def list_machines(self) -> list[Machine]:
        """Retrieve all machines ordered by identifier."""

        with self.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM machines ORDER BY machine_id"
            ).fetchall()
        return [self._machine_from_row(row) for row in rows]

    def update_machine(self, machine: Machine) -> bool:
        """Update a machine; return whether a row was changed."""

        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE machines SET name = ?, state = ?, description = ?
                WHERE machine_id = ?
                """,
                (machine.name, machine.state.value, machine.description, machine.machine_id),
            )
        return cursor.rowcount > 0

    def insert_production_item(self, item: ProductionItem) -> None:
        """Insert a production item."""

        components_json = json.dumps([component.value for component in item.components])
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO production_items
                    (item_id, variant, components_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    item.item_id,
                    item.variant.value,
                    components_json,
                    _serialize_timestamp(item.created_at),
                ),
            )

    def get_production_item(self, item_id: str) -> Optional[ProductionItem]:
        """Retrieve a production item by identifier."""

        with self.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM production_items WHERE item_id = ?", (item_id,)
            ).fetchone()
        return None if row is None else self._item_from_row(row)

    def list_production_items(self) -> list[ProductionItem]:
        """Retrieve all production items ordered by creation time."""

        with self.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM production_items ORDER BY created_at, item_id"
            ).fetchall()
        return [self._item_from_row(row) for row in rows]

    def update_production_item(self, item: ProductionItem) -> bool:
        """Update a production item's variant, components, and timestamp."""

        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE production_items
                SET variant = ?, components_json = ?, created_at = ?
                WHERE item_id = ?
                """,
                (
                    item.variant.value,
                    json.dumps([component.value for component in item.components]),
                    _serialize_timestamp(item.created_at),
                    item.item_id,
                ),
            )
        return cursor.rowcount > 0

    def set_component_inventory(
        self,
        component_type: ComponentType,
        quantity: int,
        *,
        updated_at: Optional[datetime] = None,
    ) -> None:
        """Insert or replace a component's inventory quantity."""

        if quantity < 0:
            raise ValueError("quantity must be non-negative")
        timestamp = _serialize_timestamp(updated_at or datetime.now(timezone.utc))
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO component_inventory (component_type, quantity, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(component_type) DO UPDATE SET
                    quantity = excluded.quantity,
                    updated_at = excluded.updated_at
                """,
                (component_type.value, quantity, timestamp),
            )

    def get_component_inventory(
        self, component_type: ComponentType
    ) -> Optional[dict[str, Any]]:
        """Retrieve one component inventory row, or ``None`` if absent."""

        with self.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM component_inventory WHERE component_type = ?",
                (component_type.value,),
            ).fetchone()
        if row is None:
            return None
        return {
            "component_type": ComponentType(row["component_type"]),
            "quantity": row["quantity"],
            "updated_at": _parse_timestamp(row["updated_at"]),
        }

    def list_component_inventory(self) -> list[dict[str, Any]]:
        """Retrieve all component inventory rows."""

        with self.read_connection() as connection:
            rows = connection.execute(
                "SELECT * FROM component_inventory ORDER BY component_type"
            ).fetchall()
        return [
            {
                "component_type": ComponentType(row["component_type"]),
                "quantity": row["quantity"],
                "updated_at": _parse_timestamp(row["updated_at"]),
            }
            for row in rows
        ]

    def insert_quality_inspection(
        self,
        inspection_id: str,
        item_id: str,
        passed: bool,
        *,
        notes: str = "",
        inspected_at: Optional[datetime] = None,
    ) -> None:
        """Insert a quality inspection linked to an existing production item."""

        timestamp = _serialize_timestamp(inspected_at or datetime.now(timezone.utc))
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO quality_inspections
                    (inspection_id, item_id, passed, notes, inspected_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (inspection_id, item_id, int(passed), notes, timestamp),
            )

    def get_quality_inspection(
        self, inspection_id: str
    ) -> Optional[dict[str, Any]]:
        """Retrieve a quality inspection by identifier."""

        with self.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM quality_inspections WHERE inspection_id = ?",
                (inspection_id,),
            ).fetchone()
        if row is None:
            return None
        return self._inspection_from_row(row)

    def list_quality_inspections(
        self, item_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Retrieve inspections, optionally filtered by production item."""

        query = "SELECT * FROM quality_inspections"
        parameters: tuple[Any, ...] = ()
        if item_id is not None:
            query += " WHERE item_id = ?"
            parameters = (item_id,)
        query += " ORDER BY inspected_at, inspection_id"
        with self.read_connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._inspection_from_row(row) for row in rows]

    def update_quality_inspection(
        self,
        inspection_id: str,
        *,
        passed: bool,
        notes: str,
        inspected_at: datetime,
    ) -> bool:
        """Update an inspection's result and timestamp."""

        timestamp = _serialize_timestamp(inspected_at)
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE quality_inspections
                SET passed = ?, notes = ?, inspected_at = ?
                WHERE inspection_id = ?
                """,
                (int(passed), notes, timestamp, inspection_id),
            )
        return cursor.rowcount > 0

    @staticmethod
    def _inspection_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "inspection_id": row["inspection_id"],
            "item_id": row["item_id"],
            "passed": bool(row["passed"]),
            "notes": row["notes"],
            "inspected_at": _parse_timestamp(row["inspected_at"]),
        }

    def insert_fault(self, fault: Fault) -> None:
        """Insert a fault record."""

        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO fault_records
                    (fault_id, severity, description, code, machine_id, timestamp)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    fault.fault_id,
                    fault.severity.value,
                    fault.description,
                    fault.code,
                    fault.machine_id,
                    _serialize_timestamp(fault.timestamp),
                ),
            )

    def get_fault(self, fault_id: str) -> Optional[Fault]:
        """Retrieve a fault by identifier."""

        with self.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM fault_records WHERE fault_id = ?", (fault_id,)
            ).fetchone()
        return None if row is None else self._fault_from_row(row)

    def list_faults(self, machine_id: Optional[str] = None) -> list[Fault]:
        """Retrieve faults, optionally filtered by machine."""

        query = "SELECT * FROM fault_records"
        parameters: tuple[Any, ...] = ()
        if machine_id is not None:
            query += " WHERE machine_id = ?"
            parameters = (machine_id,)
        query += " ORDER BY timestamp, fault_id"
        with self.read_connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._fault_from_row(row) for row in rows]

    def update_fault(self, fault: Fault) -> bool:
        """Update a fault record; return whether a row was changed."""

        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE fault_records
                SET severity = ?, description = ?, code = ?, machine_id = ?,
                    timestamp = ?
                WHERE fault_id = ?
                """,
                (
                    fault.severity.value,
                    fault.description,
                    fault.code,
                    fault.machine_id,
                    _serialize_timestamp(fault.timestamp),
                    fault.fault_id,
                ),
            )
        return cursor.rowcount > 0

    def insert_event(self, event: FactoryEvent) -> None:
        """Insert a factory event."""

        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO factory_events (event_id, timestamp, event_type, details_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    _serialize_timestamp(event.timestamp),
                    event.event_type,
                    json.dumps(event.details),
                ),
            )

    def get_event(self, event_id: str) -> Optional[FactoryEvent]:
        """Retrieve a factory event by identifier."""

        with self.read_connection() as connection:
            row = connection.execute(
                "SELECT * FROM factory_events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return None if row is None else self._event_from_row(row)

    def list_events(self, limit: Optional[int] = None) -> list[FactoryEvent]:
        """Retrieve events ordered by timestamp, optionally capped by limit."""

        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        query = "SELECT * FROM factory_events ORDER BY timestamp, event_id"
        parameters: tuple[Any, ...] = ()
        if limit is not None:
            query += " LIMIT ?"
            parameters = (limit,)
        with self.read_connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._event_from_row(row) for row in rows]