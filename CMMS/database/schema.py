"""Versioned CMMS-only SQLite schema."""

SCHEMA_VERSION = 4

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS maintenance_machines (
        machine_id TEXT PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        description TEXT NOT NULL DEFAULT '',
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS preventive_maintenance_plans (
        plan_id TEXT PRIMARY KEY,
        machine_id TEXT NOT NULL
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        description TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('DRAFT', 'ACTIVE', 'RETIRED')),
        estimated_duration_minutes INTEGER
            CHECK (estimated_duration_minutes IS NULL OR estimated_duration_minutes > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corrective_maintenance_requests (
        request_id TEXT PRIMARY KEY,
        machine_id TEXT NOT NULL
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        summary TEXT NOT NULL CHECK (length(trim(summary)) > 0),
        description TEXT NOT NULL DEFAULT '',
        priority TEXT NOT NULL CHECK (
            priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT')
        ),
        status TEXT NOT NULL CHECK (
            status IN ('OPEN', 'UNDER_REVIEW', 'CONVERTED', 'CANCELLED')
        ),
        source_event_id TEXT UNIQUE,
        reported_by TEXT NOT NULL CHECK (length(trim(reported_by)) > 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_work_orders (
        work_order_id TEXT PRIMARY KEY,
        machine_id TEXT NOT NULL
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        work_type TEXT NOT NULL CHECK (work_type IN ('PREVENTIVE', 'CORRECTIVE')),
        status TEXT NOT NULL CHECK (
            status IN ('OPEN', 'IN_PROGRESS', 'ON_HOLD', 'COMPLETED', 'CANCELLED')
        ),
        plan_id TEXT
            REFERENCES preventive_maintenance_plans(plan_id) ON DELETE RESTRICT,
        request_id TEXT UNIQUE
            REFERENCES corrective_maintenance_requests(request_id) ON DELETE RESTRICT,
        scheduled_occurrence_id TEXT UNIQUE,
        due_at TEXT,
        started_at TEXT,
        completed_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (
            (work_type = 'PREVENTIVE' AND plan_id IS NOT NULL AND request_id IS NULL)
            OR
            (work_type = 'CORRECTIVE' AND request_id IS NOT NULL AND plan_id IS NULL)
        ),
        CHECK (
            (status = 'COMPLETED' AND completed_at IS NOT NULL)
            OR (status != 'COMPLETED' AND completed_at IS NULL)
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_technicians (
        technician_id TEXT PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        role TEXT NOT NULL DEFAULT '',
        email TEXT UNIQUE,
        status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'INACTIVE')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_work_order_assignments (
        assignment_id TEXT PRIMARY KEY,
        work_order_id TEXT NOT NULL
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        technician_id TEXT NOT NULL
            REFERENCES maintenance_technicians(technician_id) ON DELETE RESTRICT,
        assigned_by TEXT NOT NULL,
        assigned_at TEXT NOT NULL,
        unassigned_at TEXT,
        CHECK (unassigned_at IS NULL OR unassigned_at >= assigned_at)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_cmms_current_work_order_assignment
    ON maintenance_work_order_assignments(work_order_id, technician_id)
    WHERE unassigned_at IS NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_activity_history (
        history_id TEXT PRIMARY KEY,
        entity_type TEXT NOT NULL CHECK (
            entity_type IN (
                'MACHINE', 'PREVENTIVE_PLAN', 'CORRECTIVE_REQUEST',
                'WORK_ORDER', 'TECHNICIAN', 'CONFIGURATION'
            )
        ),
        entity_id TEXT NOT NULL,
        machine_id TEXT
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        work_order_id TEXT
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        action TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        previous_status TEXT,
        new_status TEXT,
        details_json TEXT NOT NULL DEFAULT '{}',
        occurred_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS cmms_history_no_update
    BEFORE UPDATE ON maintenance_activity_history
    BEGIN
        SELECT RAISE(ABORT, 'maintenance history is immutable');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS cmms_history_no_delete
    BEFORE DELETE ON maintenance_activity_history
    BEGIN
        SELECT RAISE(ABORT, 'maintenance history is immutable');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_configuration (
        config_key TEXT PRIMARY KEY,
        config_value TEXT NOT NULL,
        updated_by TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_plans_machine_status
    ON preventive_maintenance_plans(machine_id, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_requests_machine_status
    ON corrective_maintenance_requests(machine_id, status, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_work_orders_machine_status
    ON maintenance_work_orders(machine_id, status, due_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_history_entity
    ON maintenance_activity_history(entity_type, entity_id, occurred_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_history_machine
    ON maintenance_activity_history(machine_id, occurred_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_history_work_order
    ON maintenance_activity_history(work_order_id, occurred_at)
    """,
)

MIGRATION_2 = (
    """
    ALTER TABLE preventive_maintenance_plans
    ADD COLUMN schedule_weekday INTEGER NOT NULL DEFAULT 0
        CHECK (schedule_weekday BETWEEN 0 AND 6)
    """,
    """
    ALTER TABLE preventive_maintenance_plans
    ADD COLUMN recurrence_interval_days INTEGER NOT NULL DEFAULT 7
        CHECK (
            recurrence_interval_days > 0
            AND recurrence_interval_days % 7 = 0
        )
    """,
    """
    ALTER TABLE preventive_maintenance_plans
    ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))
    """,
    """
    ALTER TABLE preventive_maintenance_plans
    ADD COLUMN instructions TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE preventive_maintenance_plans
    ADD COLUMN priority TEXT NOT NULL DEFAULT 'NORMAL'
        CHECK (priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT'))
    """,
    """
    ALTER TABLE preventive_maintenance_plans
    ADD COLUMN schedule_time_seconds INTEGER NOT NULL DEFAULT 0
        CHECK (schedule_time_seconds >= 0 AND schedule_time_seconds < 86400)
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN scheduled_simulation_seconds REAL
        CHECK (
            scheduled_simulation_seconds IS NULL
            OR scheduled_simulation_seconds >= 0
        )
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN planned_duration_minutes INTEGER
        CHECK (planned_duration_minutes IS NULL OR planned_duration_minutes > 0)
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN priority TEXT NOT NULL DEFAULT 'NORMAL'
        CHECK (priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT'))
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN instructions TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN schedule_status TEXT
        CHECK (
            schedule_status IS NULL
            OR schedule_status IN (
                'UPCOMING', 'DUE', 'OVERDUE', 'IN_PROGRESS', 'COMPLETED',
                'CANCELLED'
            )
        )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_schedule_progress (
        plan_id TEXT PRIMARY KEY
            REFERENCES preventive_maintenance_plans(plan_id) ON DELETE RESTRICT,
        next_occurrence_day INTEGER NOT NULL CHECK (next_occurrence_day >= 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_work_order_schedule
    ON maintenance_work_orders(work_type, scheduled_simulation_seconds, status)
    """,
)

MIGRATION_3 = (
    """
    ALTER TABLE corrective_maintenance_requests
    ADD COLUMN source_fault_id TEXT
    """,
    """
    ALTER TABLE corrective_maintenance_requests
    ADD COLUMN source_fault_severity TEXT
    """,
    """
    ALTER TABLE corrective_maintenance_requests
    ADD COLUMN source_fault_code TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE corrective_maintenance_requests
    ADD COLUMN source_reason TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE corrective_maintenance_requests
    ADD COLUMN source_timestamp TEXT
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_cmms_request_source_fault
    ON corrective_maintenance_requests(source_fault_id)
    WHERE source_fault_id IS NOT NULL
    """,
    """
    ALTER TABLE maintenance_technicians
    ADD COLUMN skills_json TEXT NOT NULL DEFAULT '[]'
    """,
    """
    ALTER TABLE maintenance_technicians
    ADD COLUMN phone TEXT
    """,
    """
    ALTER TABLE maintenance_technicians
    ADD COLUMN availability TEXT NOT NULL DEFAULT 'AVAILABLE'
        CHECK (availability IN ('AVAILABLE', 'BUSY', 'UNAVAILABLE'))
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN status_detail TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN work_description TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN repair_instructions TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN inspection_findings TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN completion_summary TEXT NOT NULL DEFAULT ''
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN actual_duration_minutes INTEGER
        CHECK (actual_duration_minutes IS NULL OR actual_duration_minutes >= 0)
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN signoff_technician_id TEXT
        REFERENCES maintenance_technicians(technician_id) ON DELETE RESTRICT
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN source_fault_id TEXT
    """,
    """
    ALTER TABLE maintenance_work_orders
    ADD COLUMN source_event_id TEXT
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_work_order_source_fault
    ON maintenance_work_orders(source_fault_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_fault_event_cursors (
        source_key TEXT PRIMARY KEY,
        last_timestamp TEXT,
        last_event_id TEXT,
        updated_at TEXT NOT NULL,
        CHECK (
            (last_timestamp IS NULL AND last_event_id IS NULL)
            OR (last_timestamp IS NOT NULL AND last_event_id IS NOT NULL)
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_processed_fault_events (
        source_event_id TEXT PRIMARY KEY,
        source_fault_id TEXT,
        event_type TEXT NOT NULL,
        eligible INTEGER NOT NULL CHECK (eligible IN (0, 1)),
        request_id TEXT
            REFERENCES corrective_maintenance_requests(request_id) ON DELETE RESTRICT,
        work_order_id TEXT
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        processed_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_processed_fault_id
    ON maintenance_processed_fault_events(source_fault_id, processed_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_checklist_templates (
        template_id TEXT PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        description TEXT NOT NULL DEFAULT '',
        work_type TEXT NOT NULL CHECK (work_type IN ('PREVENTIVE', 'CORRECTIVE')),
        machine_id TEXT
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_checklist_template_items (
        template_item_id TEXT PRIMARY KEY,
        template_id TEXT NOT NULL
            REFERENCES maintenance_checklist_templates(template_id) ON DELETE RESTRICT,
        item_order INTEGER NOT NULL CHECK (item_order >= 0),
        description TEXT NOT NULL CHECK (length(trim(description)) > 0),
        is_required INTEGER NOT NULL DEFAULT 1 CHECK (is_required IN (0, 1)),
        UNIQUE(template_id, item_order)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_work_order_checklist_items (
        checklist_item_id TEXT PRIMARY KEY,
        work_order_id TEXT NOT NULL
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        template_item_id TEXT
            REFERENCES maintenance_checklist_template_items(template_item_id)
            ON DELETE RESTRICT,
        description TEXT NOT NULL CHECK (length(trim(description)) > 0),
        is_required INTEGER NOT NULL DEFAULT 1 CHECK (is_required IN (0, 1)),
        result TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (result IN ('PENDING', 'COMPLETED', 'FAILED')),
        notes TEXT NOT NULL DEFAULT '',
        corrective_action TEXT NOT NULL DEFAULT '',
        completed_by TEXT,
        updated_at TEXT NOT NULL,
        UNIQUE(work_order_id, template_item_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_checklist_work_order
    ON maintenance_work_order_checklist_items(work_order_id, result)
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_spare_parts (
        part_id TEXT PRIMARY KEY,
        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
        description TEXT NOT NULL DEFAULT '',
        on_hand INTEGER NOT NULL DEFAULT 0 CHECK (on_hand >= 0),
        minimum_stock INTEGER NOT NULL DEFAULT 0 CHECK (minimum_stock >= 0),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_spare_part_compatibility (
        part_id TEXT NOT NULL
            REFERENCES maintenance_spare_parts(part_id) ON DELETE RESTRICT,
        machine_id TEXT NOT NULL
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        PRIMARY KEY(part_id, machine_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_spare_part_reservations (
        reservation_id TEXT PRIMARY KEY,
        work_order_id TEXT NOT NULL
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        part_id TEXT NOT NULL
            REFERENCES maintenance_spare_parts(part_id) ON DELETE RESTRICT,
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        status TEXT NOT NULL CHECK (status IN ('RESERVED', 'CONSUMED', 'RELEASED')),
        reserved_by TEXT NOT NULL,
        reserved_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_cmms_active_part_reservation
    ON maintenance_spare_part_reservations(work_order_id, part_id)
    WHERE status = 'RESERVED'
    """,
    """
    CREATE TABLE IF NOT EXISTS maintenance_spare_part_movements (
        movement_id TEXT PRIMARY KEY,
        part_id TEXT NOT NULL
            REFERENCES maintenance_spare_parts(part_id) ON DELETE RESTRICT,
        work_order_id TEXT
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        reservation_id TEXT
            REFERENCES maintenance_spare_part_reservations(reservation_id)
            ON DELETE RESTRICT,
        movement_type TEXT NOT NULL CHECK (
            movement_type IN ('RECEIPT', 'ADJUSTMENT', 'CONSUMPTION')
        ),
        quantity_delta INTEGER NOT NULL CHECK (quantity_delta != 0),
        actor_id TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        occurred_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_part_movements
    ON maintenance_spare_part_movements(part_id, occurred_at, movement_id)
    """,
)

MIGRATION_4 = (
    """
    CREATE TABLE IF NOT EXISTS maintenance_engine_requests (
        request_id TEXT PRIMARY KEY,
        work_order_id TEXT NOT NULL UNIQUE
            REFERENCES maintenance_work_orders(work_order_id) ON DELETE RESTRICT,
        machine_id TEXT NOT NULL
            REFERENCES maintenance_machines(machine_id) ON DELETE RESTRICT,
        status TEXT NOT NULL CHECK (
            status IN (
                'REQUESTED', 'WAITING_FOR_OPERATION', 'READY_FOR_MAINTENANCE',
                'BLOCKED_BY_FAULT', 'IN_MAINTENANCE',
                'COMPLETED_AWAITING_RELEASE', 'RELEASED', 'CANCELLED'
            )
        ),
        requested_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        completed_at TEXT,
        released_at TEXT,
        blocking_reason TEXT NOT NULL DEFAULT '',
        CHECK (
            (status != 'RELEASED' AND released_at IS NULL)
            OR (status = 'RELEASED' AND released_at IS NOT NULL)
        )
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_cmms_one_active_engine_request_per_machine
    ON maintenance_engine_requests(machine_id)
    WHERE status NOT IN ('RELEASED', 'CANCELLED')
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_cmms_engine_requests_status
    ON maintenance_engine_requests(status, machine_id, updated_at)
    """,
)
