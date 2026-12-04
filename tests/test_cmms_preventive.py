"""Regression coverage for simulated-time preventive maintenance scheduling."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from CMMS.database import MaintenanceDatabase
from CMMS.errors import DuplicateRecordError
from CMMS.models import (
    PlanStatus,
    PreventiveScheduleStatus,
    WorkOrderStatus,
    WorkOrderType,
)
from CMMS.database.schema import MIGRATION_2, SCHEMA_STATEMENTS
from CMMS.scheduling import (
    FACTORY_CALENDAR_ORIGIN,
    SECONDS_PER_FACTORY_DAY,
    Weekday,
    factory_datetime,
)
from CMMS.services.maintenance_service import MaintenanceService
from HMI.workers import create_runtime_services
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.storage.database import Database


FIXED_REAL_TIME = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)


def make_service(tmp_path, *, simulation_seconds: float = 0.0) -> MaintenanceService:
    return MaintenanceService(
        tmp_path / "cmms.db",
        production_database_path=tmp_path / "production.db",
        simulation_seconds=simulation_seconds,
        clock=lambda: FIXED_REAL_TIME,
    )


def test_default_plans_cover_all_seven_machines_and_expected_weekdays(tmp_path) -> None:
    service = make_service(tmp_path)
    plans = service.list_preventive_plans()

    assert len(plans) == 7
    assert {plan.machine_id for plan in plans} == {
        f"M{index:02d}" for index in range(1, 8)
    }
    expected = {
        "M01": (Weekday.MONDAY, 25),
        "M02": (Weekday.MONDAY, 20),
        "M03": (Weekday.TUESDAY, 30),
        "M04": (Weekday.TUESDAY, 25),
        "M05": (Weekday.WEDNESDAY, 20),
        "M06": (Weekday.WEDNESDAY, 30),
        "M07": (Weekday.THURSDAY, 15),
    }
    for plan in plans:
        weekday, duration = expected[plan.machine_id]
        assert plan.schedule_weekday == weekday
        assert plan.estimated_duration_minutes == duration
        assert plan.recurrence_interval_days == 7
        assert plan.enabled
        assert plan.priority.value == "NORMAL"

    assert FACTORY_CALENDAR_ORIGIN.weekday() == 0
    assert FACTORY_CALENDAR_ORIGIN.isoformat() == "2024-01-01T00:00:00+00:00"


def test_scheduler_generates_only_occurrences_that_have_arrived(tmp_path) -> None:
    service = make_service(tmp_path)

    assert service.run_preventive_scheduler(SECONDS_PER_FACTORY_DAY - 1) == 2
    assert {
        order.machine_id for order in service.list_work_orders()
    } == {"M01", "M02"}
    assert service.run_preventive_scheduler(SECONDS_PER_FACTORY_DAY - 1) == 0

    assert service.run_preventive_scheduler(SECONDS_PER_FACTORY_DAY) == 2
    orders = service.list_work_orders()
    tuesday = [
        order for order in orders
        if order.machine_id in {"M03", "M04"}
    ]
    assert len(tuesday) == 2
    assert all(order.status is WorkOrderStatus.OPEN for order in tuesday)
    assert all(order.work_type is WorkOrderType.PREVENTIVE for order in orders)
    assert all(order.planned_duration_minutes is not None for order in orders)
    assert all(order.scheduled_simulation_seconds is not None for order in orders)
    assert all(order.due_at is not None for order in orders)
    assert {order.priority.value for order in orders} == {"NORMAL"}
    assert service.run_preventive_scheduler(SECONDS_PER_FACTORY_DAY) == 0


def test_upcoming_summary_shows_next_plan_occurrence_without_premature_orders(
    tmp_path,
) -> None:
    service = make_service(tmp_path)
    service.run_preventive_scheduler(0)

    snapshot = service.dashboard_snapshot(0)
    upcoming = snapshot["upcoming_schedules"]
    assert len(upcoming) == 7
    assert snapshot["preventive_summary"]["upcoming"] == 7
    assert all(
        order.scheduled_simulation_seconds == 0
        for order in service.list_work_orders()
    )
    next_occurrences = {
        occurrence["machine_id"]: occurrence["scheduled_simulation_seconds"]
        for occurrence in upcoming
    }
    assert next_occurrences["M01"] == 7 * SECONDS_PER_FACTORY_DAY
    assert next_occurrences["M03"] == SECONDS_PER_FACTORY_DAY


def test_occurrences_repeat_every_seven_simulated_days(tmp_path) -> None:
    service = make_service(tmp_path)
    service.run_preventive_scheduler(0)
    assert service.run_preventive_scheduler(7 * SECONDS_PER_FACTORY_DAY - 1) == 5

    monday_orders = [
        order for order in service.list_work_orders()
        if order.machine_id in {"M01", "M02"}
    ]
    assert len(monday_orders) == 2
    assert service.run_preventive_scheduler(7 * SECONDS_PER_FACTORY_DAY) == 2
    monday_orders = [
        order for order in service.list_work_orders()
        if order.machine_id in {"M01", "M02"}
    ]
    assert len(monday_orders) == 4
    assert {
        order.scheduled_simulation_seconds for order in monday_orders
    } == {0, 7 * SECONDS_PER_FACTORY_DAY}


def test_occurrences_and_progress_survive_service_restart(tmp_path) -> None:
    service = make_service(tmp_path)
    assert service.run_preventive_scheduler(0) == 2
    original_ids = {
        order.work_order_id for order in service.list_work_orders()
    }

    reopened = make_service(tmp_path)
    assert reopened.run_preventive_scheduler(0) == 0
    assert {
        order.work_order_id for order in reopened.list_work_orders()
    } == original_ids

    assert reopened.run_preventive_scheduler(7 * SECONDS_PER_FACTORY_DAY) == 7
    reopened_again = make_service(tmp_path)
    assert reopened_again.run_preventive_scheduler(7 * SECONDS_PER_FACTORY_DAY) == 0
    assert len(reopened_again.list_work_orders()) == 9


def test_simulated_statuses_due_overdue_completed_and_cancelled(tmp_path) -> None:
    service = make_service(tmp_path)
    service.run_preventive_scheduler(0)
    monday_order = next(
        order for order in service.list_work_orders() if order.machine_id == "M01"
    )
    assert monday_order.preventive_status(0) is PreventiveScheduleStatus.DUE

    service.run_preventive_scheduler(25 * 60 + 1)
    assert service.repository.get_work_order(
        monday_order.work_order_id
    ).schedule_status is PreventiveScheduleStatus.OVERDUE
    assert service.dashboard_snapshot(25 * 60 + 1)["preventive_summary"][
        "overdue"
    ] == 2

    cancelled = next(
        order for order in service.list_work_orders() if order.machine_id == "M02"
    )
    service.transition_work_order(
        cancelled.work_order_id,
        WorkOrderStatus.CANCELLED,
        actor_id="operator",
        simulation_seconds=25 * 60 + 1,
    )
    completed = service.transition_work_order(
        monday_order.work_order_id,
        WorkOrderStatus.IN_PROGRESS,
        actor_id="technician",
        simulation_seconds=25 * 60 + 1,
    )
    for item in service.list_work_order_checklist(monday_order.work_order_id):
        service.record_checklist_result(
            item.checklist_item_id,
            "COMPLETED",
            completed_by="technician",
        )
    completed = service.transition_work_order(
        completed.work_order_id,
        WorkOrderStatus.COMPLETED,
        actor_id="technician",
        simulation_seconds=25 * 60 + 1,
    )
    assert completed.schedule_status is PreventiveScheduleStatus.COMPLETED
    assert service.repository.get_work_order(
        cancelled.work_order_id
    ).schedule_status is PreventiveScheduleStatus.CANCELLED
    assert service.dashboard_snapshot(100 * SECONDS_PER_FACTORY_DAY)[
        "preventive_summary"
    ]["overdue"] == 0
    actions = [item.action for item in service.list_history()]
    assert "schedule_status_changed" in actions
    assert actions.count("status_changed") >= 3


def test_plan_editing_preserves_generated_order_and_validates_recurrence(tmp_path) -> None:
    service = make_service(tmp_path)
    service.run_preventive_scheduler(0)
    original = next(
        order for order in service.list_work_orders() if order.machine_id == "M01"
    )
    plan = next(plan for plan in service.list_preventive_plans() if plan.machine_id == "M01")

    changed = service.update_preventive_plan(
        plan.plan_id,
        simulation_seconds=100,
        actor_id="maintenance-manager",
        schedule_weekday=int(Weekday.FRIDAY),
        estimated_duration_minutes=45,
        recurrence_interval_days=14,
        instructions="Inspect revised station components.",
    )
    assert changed.schedule_weekday == Weekday.FRIDAY
    assert changed.estimated_duration_minutes == 45
    assert changed.recurrence_interval_days == 14
    unchanged_order = service.repository.get_work_order(original.work_order_id)
    assert unchanged_order.planned_duration_minutes == 25
    assert unchanged_order.instructions == "Inspect and service the aluminium base station."

    with pytest.raises(ValueError, match="multiple of 7"):
        service.update_preventive_plan(
            plan.plan_id,
            simulation_seconds=100,
            actor_id="maintenance-manager",
            recurrence_interval_days=10,
        )
    with pytest.raises(ValueError, match="positive"):
        service.update_preventive_plan(
            plan.plan_id,
            simulation_seconds=100,
            actor_id="maintenance-manager",
            estimated_duration_minutes=0,
        )

    service.update_preventive_plan(
        plan.plan_id,
        simulation_seconds=100,
        actor_id="maintenance-manager",
        enabled=False,
    )
    service.run_preventive_scheduler(14 * SECONDS_PER_FACTORY_DAY)
    m01_count_while_disabled = sum(
        order.machine_id == "M01" for order in service.list_work_orders()
    )
    service.update_preventive_plan(
        plan.plan_id,
        simulation_seconds=14 * SECONDS_PER_FACTORY_DAY,
        actor_id="maintenance-manager",
        enabled=True,
    )
    service.run_preventive_scheduler(18 * SECONDS_PER_FACTORY_DAY)
    assert sum(
        order.machine_id == "M01" for order in service.list_work_orders()
    ) == m01_count_while_disabled + 1


def test_duplicate_active_schedules_are_rejected(tmp_path) -> None:
    service = make_service(tmp_path)
    plan = service.create_preventive_plan(
        machine_id="M02",
        name="Duplicate Monday plan",
        estimated_duration_minutes=10,
        schedule_weekday=int(Weekday.MONDAY),
        enabled=True,
    )
    with pytest.raises(DuplicateRecordError, match="active schedule"):
        service.transition_preventive_plan(
            plan.plan_id,
            PlanStatus.ACTIVE,
            actor_id="manager",
            simulation_seconds=0,
        )


def test_schedule_uses_persisted_engine_simulation_time_not_wall_clock(tmp_path) -> None:
    production_path = tmp_path / "production.db"
    maintenance_path = tmp_path / "cmms.db"
    with Database(production_path) as database:
        engine = ProductionEngine(database)
        service = MaintenanceService(
            maintenance_path,
            production_database_path=production_path,
            simulation_seconds=engine.simulation_time_seconds,
            clock=lambda: datetime(2099, 1, 1, tzinfo=timezone.utc),
        )
        engine.set_simulation_speed(2)
        engine.start()
        engine.advance(SECONDS_PER_FACTORY_DAY / 2)
        assert engine.simulation_time_seconds == SECONDS_PER_FACTORY_DAY
        assert service.run_preventive_scheduler(
            engine.simulation_time_seconds
        ) == 4
        assert service.dashboard_snapshot(
            engine.simulation_time_seconds
        )["factory_time"] == factory_datetime(
            SECONDS_PER_FACTORY_DAY
        ).isoformat()


def test_stopped_engine_time_does_not_advance_maintenance_schedule(tmp_path) -> None:
    production_path = tmp_path / "production.db"
    with Database(production_path) as database:
        engine = ProductionEngine(database)
        service = MaintenanceService(
            tmp_path / "cmms.db",
            production_database_path=production_path,
        )
        assert engine.status is EngineStatus.STOPPED
        assert engine.advance(7 * SECONDS_PER_FACTORY_DAY) == 0
        assert service.run_preventive_scheduler(engine.simulation_time_seconds) == 2
        assert engine.simulation_time_seconds == 0
        assert service.run_preventive_scheduler(engine.simulation_time_seconds) == 0
        assert len(service.list_work_orders()) == 2


def test_maintenance_scheduler_does_not_change_engine_or_production_records(
    tmp_path,
) -> None:
    production_path = tmp_path / "production.db"
    with Database(production_path) as database:
        engine = ProductionEngine(database)
        initial_states = {
            station.machine_id: engine.machine_state(station.machine_id)
            for station in engine.configuration.stations
        }
        service = MaintenanceService(
            tmp_path / "cmms.db",
            production_database_path=production_path,
        )
        service.run_preventive_scheduler(0)
        assert engine.status is EngineStatus.STOPPED
        assert {
            machine_id: engine.machine_state(machine_id)
            for machine_id in initial_states
        } == initial_states
        with database.read_connection() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM production_orders"
            ).fetchone()[0] == 0
            assert connection.execute(
                """
                SELECT COUNT(*) FROM sqlite_master
                WHERE type = 'table' AND name = 'maintenance_work_orders'
                """
            ).fetchone()[0] == 0
        assert service.database.path != database.path.resolve()


def test_phase_three_migration_preserves_phase_one_schema_and_adds_phase_two_and_three_fields(
    tmp_path,
) -> None:
    database_path = tmp_path / "legacy-phase-one.db"
    connection = sqlite3.connect(database_path)
    try:
        for statement in SCHEMA_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    finally:
        connection.close()

    reopened = MaintenanceDatabase(
        database_path,
        production_database_path=tmp_path / "production.db",
    )
    with reopened.read_connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        plan_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(preventive_maintenance_plans)")
        }
        order_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(maintenance_work_orders)")
        }
        spare_part_movement_table_count = connection.execute(
            """
            SELECT COUNT(*) FROM sqlite_master
            WHERE type = 'table' AND name = 'maintenance_spare_part_movements'
            """
        ).fetchone()[0]
    assert {
        "schedule_weekday",
        "recurrence_interval_days",
        "enabled",
        "schedule_time_seconds",
    } <= plan_columns
    assert {
        "scheduled_simulation_seconds",
        "planned_duration_minutes",
        "instructions",
        "schedule_status",
    } <= order_columns
    assert {
        "work_description",
        "repair_instructions",
        "source_fault_id",
        "signoff_technician_id",
    } <= order_columns
    assert spare_part_movement_table_count == 1


def test_phase_three_migration_preserves_phase_two_records(tmp_path) -> None:
    database_path = tmp_path / "legacy-phase-two.db"
    connection = sqlite3.connect(database_path)
    try:
        for statement in SCHEMA_STATEMENTS:
            connection.execute(statement)
        for statement in MIGRATION_2:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 2")
        connection.execute(
            """
            INSERT INTO maintenance_machines
                (machine_id, name, created_at, updated_at)
            VALUES ('M01', 'Legacy Machine', '2026-01-01', '2026-01-01')
            """
        )
        connection.execute(
            """
            INSERT INTO preventive_maintenance_plans
                (plan_id, machine_id, name, description, status,
                 estimated_duration_minutes, created_at, updated_at,
                 schedule_weekday, recurrence_interval_days, enabled,
                 instructions, priority, schedule_time_seconds)
            VALUES ('legacy-plan', 'M01', 'Legacy weekly inspection', '',
                    'ACTIVE', 25, '2026-01-01', '2026-01-01',
                    0, 7, 1, 'Check guards', 'NORMAL', 0)
            """
        )
        connection.execute(
            """
            INSERT INTO maintenance_work_orders
                (work_order_id, machine_id, work_type, status, plan_id,
                 scheduled_occurrence_id, due_at, completed_at, created_at, updated_at,
                 scheduled_simulation_seconds, planned_duration_minutes,
                 priority, instructions, schedule_status)
            VALUES ('legacy-order', 'M01', 'PREVENTIVE', 'COMPLETED',
                    'legacy-plan', 'legacy-occurrence', '2026-01-05',
                    '2026-01-05', '2026-01-01', '2026-01-05', 345600, 25, 'NORMAL',
                    'Check guards', 'COMPLETED')
            """
        )
        connection.execute(
            """
            INSERT INTO maintenance_schedule_progress
                (plan_id, next_occurrence_day, updated_at)
            VALUES ('legacy-plan', 7, '2026-01-05')
            """
        )
        connection.commit()
    finally:
        connection.close()

    migrated = MaintenanceDatabase(
        database_path,
        production_database_path=tmp_path / "production.db",
    )
    with migrated.read_connection() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert connection.execute(
            "SELECT name FROM preventive_maintenance_plans WHERE plan_id = 'legacy-plan'"
        ).fetchone()["name"] == "Legacy weekly inspection"
        assert connection.execute(
            "SELECT work_order_id FROM maintenance_work_orders "
            "WHERE work_order_id = 'legacy-order'"
        ).fetchone()["work_order_id"] == "legacy-order"
        assert connection.execute(
            "SELECT next_occurrence_day FROM maintenance_schedule_progress "
            "WHERE plan_id = 'legacy-plan'"
        ).fetchone()["next_occurrence_day"] == 7


def test_hmi_runtime_reuses_persisted_sim_time_after_restart(tmp_path) -> None:
    production_path = tmp_path / "production.db"
    maintenance_path = tmp_path / "cmms.db"
    first = create_runtime_services(
        production_path,
        maintenance_database_path=maintenance_path,
    )
    try:
        assert first.maintenance_service is not None
        first.engine.set_simulation_speed(2)
        first.engine.start()
        first.engine.advance(SECONDS_PER_FACTORY_DAY / 2)
        simulated_time = first.engine.simulation_time_seconds
        first.maintenance_service.run_preventive_scheduler(simulated_time)
    finally:
        first.database.close()

    restarted = create_runtime_services(
        production_path,
        maintenance_database_path=maintenance_path,
    )
    try:
        assert restarted.maintenance_service is not None
        assert restarted.engine.simulation_time_seconds == simulated_time
        assert restarted.maintenance_service.run_preventive_scheduler(
            restarted.engine.simulation_time_seconds
        ) == 0
        assert len(restarted.maintenance_service.list_work_orders()) == 4
    finally:
        restarted.database.close()


def test_existing_generated_work_order_has_simulated_schedule_and_audit(tmp_path) -> None:
    service = make_service(tmp_path)
    service.run_preventive_scheduler(0)
    order = next(
        item for item in service.list_work_orders() if item.machine_id == "M01"
    )
    assert order.due_at == FACTORY_CALENDAR_ORIGIN.isoformat()
    assert order.scheduled_occurrence_id == f"{order.plan_id}:0"
    assert order.instructions == "Inspect and service the aluminium base station."
    entry = next(
        item for item in service.list_history()
        if item.work_order_id == order.work_order_id
        and item.action == "preventive_work_order_created"
    )
    assert entry.actor_id == "preventive-scheduler"
    assert entry.new_status == "DUE"
