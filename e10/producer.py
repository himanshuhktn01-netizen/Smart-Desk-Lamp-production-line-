"""Read-only production snapshot and factory-event telemetry collection."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Mapping, Optional
from uuid import uuid4

from lampline.core.engine import ProductionEngine
from lampline.core.machine import RuntimeJobStatus
from lampline.storage.database import Database

from e10.telemetry import PersistentTelemetryBuffer, TelemetryPoint


class TelemetryProducer:
    """Collect actual engine, inventory, fault, and persisted event observations."""

    def __init__(
        self,
        database: Database,
        buffer: PersistentTelemetryBuffer,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        event_batch_limit: int = 1000,
    ) -> None:
        if event_batch_limit <= 0:
            raise ValueError("event batch limit must be positive")
        self.database = database
        self.buffer = buffer
        self._clock = clock
        self.event_batch_limit = event_batch_limit

    def collect(self, engine: ProductionEngine) -> tuple[TelemetryPoint, ...]:
        """Persist one telemetry sample and return the points captured."""

        timestamp = self._utc_datetime(self._clock())
        simulation_seconds = engine.simulation_time_seconds
        points: list[TelemetryPoint] = []
        faults = engine.fault_manager.list_faults(active_only=True)
        faults_by_machine: dict[str, int] = {}
        for fault in faults:
            if fault.machine_id is not None:
                faults_by_machine[fault.machine_id] = (
                    faults_by_machine.get(fault.machine_id, 0) + 1
                )
            points.append(
                self._point(
                    "active_fault",
                    {
                        "fault_id": fault.fault_id,
                        "machine_id": fault.machine_id or "unassigned",
                    },
                    {
                        "severity": fault.severity.value,
                        "code": fault.code,
                        "description": fault.description,
                        "acknowledged": fault.acknowledged_at is not None,
                        "operator_recovery_required": fault.requires_operator_recovery,
                        "simulation_time_seconds": simulation_seconds,
                    },
                    timestamp,
                )
            )

        completed_jobs, downtime_seconds = self._machine_history(timestamp)
        for station in engine.configuration.stations:
            jobs = engine.machine_jobs(station.machine_id)
            active_job = next(
                (job for job in jobs if job.status is RuntimeJobStatus.RUNNING),
                next(
                    (
                        job
                        for job in jobs
                        if job.status
                        not in {
                            RuntimeJobStatus.COMPLETED,
                            RuntimeJobStatus.SCRAPPED,
                            RuntimeJobStatus.INTERRUPTED,
                        }
                    ),
                    None,
                ),
            )
            cycle_time = engine.machine_cycle_time(station.machine_id)
            state_since = engine.state_manager.state_since(station.machine_id)
            state_duration = max(
                0.0,
                (timestamp - state_since.astimezone(timezone.utc)).total_seconds(),
            )
            operation_index = (
                None if active_job is None else active_job.current_operation_index
            )
            operation_duration = (
                None
                if operation_index is None or operation_index >= len(station.operations)
                else station.operations[operation_index].duration_seconds
            )
            progress = 0.0
            if active_job is not None:
                progress = (
                    100.0
                    if operation_duration is None
                    else min(
                        100.0,
                        active_job.operation_elapsed_seconds
                        / operation_duration
                        * 100.0,
                    )
                )
            points.append(
                self._point(
                    "machine_telemetry",
                    {
                        "line": "main",
                        "machine_id": station.machine_id,
                        "machine_name": station.name,
                    },
                    {
                        "machine_state": engine.machine_state(station.machine_id).value,
                        "engine_state": engine.status.value,
                        "operation": (
                            "" if active_job is None else active_job.current_operation_name or ""
                        ),
                        "operation_elapsed_seconds": (
                            0.0 if active_job is None else active_job.operation_elapsed_seconds
                        ),
                        "operation_cycle_seconds": operation_duration or 0,
                        "job_status": "" if active_job is None else active_job.status.value,
                        "order_id": "" if active_job is None else active_job.order_id,
                        "operation_progress_percent": progress,
                        "cycle_time_seconds": cycle_time,
                        "state_duration_seconds": state_duration,
                        "completed_job_count": completed_jobs.get(station.machine_id, 0),
                        "active_fault_count": faults_by_machine.get(station.machine_id, 0),
                        "interrupted_downtime_seconds": downtime_seconds.get(
                            station.machine_id, 0.0
                        ),
                        "simulation_time_seconds": simulation_seconds,
                    },
                    timestamp,
                )
            )

        for component_bin in engine.inventory.list_bins():
            points.append(
                self._point(
                    "approved_bin",
                    {
                        "component": component_bin.component_type.value,
                        "machine_id": component_bin.machine_id,
                    },
                    {
                        "quantity": component_bin.quantity,
                        "capacity": component_bin.capacity,
                        "available_capacity": component_bin.available_capacity,
                        "simulation_time_seconds": simulation_seconds,
                    },
                    timestamp,
                )
            )

        for stock in engine.inventory.list_material_stock():
            points.append(
                self._point(
                    "inventory",
                    {"material": stock.material_name},
                    {
                        "quantity": stock.quantity,
                        "unit": stock.unit,
                        "simulation_time_seconds": simulation_seconds,
                    },
                    timestamp,
                )
            )

        orders = engine.list_orders()
        points.append(
            self._point(
                "production_metrics",
                {"line": "main"},
                {
                    "engine_state": engine.status.value,
                    "simulation_time_seconds": simulation_seconds,
                    "packaged_lamp_count": engine.actual_output_count(),
                    "order_count": len(orders),
                    "active_order_count": sum(
                        order.status.value not in {"PACKAGED", "SCRAPPED"}
                        for order in orders
                    ),
                    "active_fault_count": len(faults),
                },
                timestamp,
            )
        )

        event_points, new_cursor = self._factory_events(
            self.buffer.event_cursor, timestamp, simulation_seconds
        )
        points.extend(event_points)
        self.buffer.enqueue_batch(points, event_cursor=new_cursor)
        return tuple(points)

    def close(self) -> None:
        """Close the producer's durable queue after its sender has stopped."""

        self.buffer.close()

    def _factory_events(
        self, cursor: int, sample_timestamp: datetime, simulation_seconds: float
    ) -> tuple[list[TelemetryPoint], int]:
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT rowid AS event_rowid, event_id, timestamp, event_type, details_json
                FROM factory_events
                WHERE rowid > ?
                ORDER BY rowid
                LIMIT ?
                """,
                (cursor, self.event_batch_limit),
            ).fetchall()
        points: list[TelemetryPoint] = []
        next_cursor = cursor
        for row in rows:
            next_cursor = int(row["event_rowid"])
            points.append(
                TelemetryPoint(
                    record_id=f"event:{row['event_id']}",
                    measurement="factory_event",
                    tags={
                        "event_id": row["event_id"],
                        "event_type": row["event_type"],
                    },
                    fields={
                        "details_json": row["details_json"],
                        "sample_simulation_time_seconds": simulation_seconds,
                    },
                    timestamp=self._parse_timestamp(row["timestamp"], sample_timestamp),
                )
            )
        return points, next_cursor

    def _machine_history(
        self, now: datetime
    ) -> tuple[dict[str, int], dict[str, float]]:
        completed: dict[str, int] = {}
        downtime: dict[str, float] = {}
        with self.database.read_connection() as connection:
            rows = connection.execute(
                """
                SELECT machine_id, COUNT(*) AS completed_count
                FROM machine_runtime_jobs
                WHERE status = 'COMPLETED'
                GROUP BY machine_id
                """
            ).fetchall()
            for row in rows:
                completed[row["machine_id"]] = int(row["completed_count"])
            interruptions = connection.execute(
                """
                SELECT machine_id, interrupted_at, resolved_at
                FROM machine_interruption_records
                """
            ).fetchall()
        for row in interruptions:
            started = self._parse_timestamp(row["interrupted_at"], now)
            ended = (
                now
                if row["resolved_at"] is None
                else self._parse_timestamp(row["resolved_at"], now)
            )
            downtime[row["machine_id"]] = downtime.get(row["machine_id"], 0.0) + max(
                0.0, (ended - started).total_seconds()
            )
        return completed, downtime

    @staticmethod
    def _point(
        measurement: str,
        tags: Mapping[str, str],
        fields: Mapping[str, str | int | float | bool],
        timestamp: datetime,
    ) -> TelemetryPoint:
        return TelemetryPoint(
            record_id=str(uuid4()),
            measurement=measurement,
            tags=tags,
            fields=fields,
            timestamp=timestamp,
        )

    @staticmethod
    def _parse_timestamp(value: str, fallback: datetime) -> datetime:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return fallback
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _utc_datetime(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("telemetry clock must return a timezone-aware timestamp")
        return value.astimezone(timezone.utc)
