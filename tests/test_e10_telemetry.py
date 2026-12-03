"""Deterministic coverage for optional E10 telemetry collection and delivery."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from HMI.workers import HMIWorker, RuntimeServices, create_runtime_services
from e10.producer import TelemetryProducer
from e10.telemetry import (
    InfluxDBTelemetrySink,
    PersistentTelemetryBuffer,
    TelemetryConfig,
    TelemetryDeliveryError,
    TelemetryDeliveryWorker,
    TelemetryPoint,
)
from lampline.core.engine import EngineStatus, ProductionEngine
from lampline.core.models import FaultSeverity, LampVariant
from lampline.storage.database import Database


class DeterministicClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        value = self.current
        self.current += timedelta(seconds=1)
        return value


def make_engine(database: Database) -> ProductionEngine:
    engine = ProductionEngine(database, clock=DeterministicClock())
    engine.set_simulation_speed(1)
    engine.request_production(
        LampVariant.BASIC,
        shipping_information={"carrier": "Telemetry test"},
    )
    engine.start()
    engine.advance(1)
    return engine


def make_point(record_id: str = "sample-1") -> TelemetryPoint:
    return TelemetryPoint(
        record_id=record_id,
        measurement="machine_telemetry",
        tags={"machine_id": "M01"},
        fields={"machine_state": "Running", "progress": 10.5},
        timestamp=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )


def test_producer_collects_all_machines_operations_inventory_and_events(
    tmp_path,
) -> None:
    with Database(tmp_path / "line.db") as database:
        engine = make_engine(database)
        engine.fault_manager.report_fault(
            FaultSeverity.WARNING,
            "Test fault detail",
            machine_id="M01",
            code="E10-TEST",
        )
        buffer = PersistentTelemetryBuffer(tmp_path / "outbox.db")
        producer = TelemetryProducer(
            database,
            buffer,
            clock=lambda: datetime(2026, 12, 2, tzinfo=timezone.utc),
        )

        points = producer.collect(engine)
        machines = [
            point for point in points if point.measurement == "machine_telemetry"
        ]
        machine_ids = {point.tags["machine_id"] for point in machines}
        assert machine_ids == {f"M{index:02d}" for index in range(1, 8)}
        assert all(point.tags["line"] == "main" for point in machines)
        assert all(point.timestamp.tzinfo is not None for point in machines)
        m01 = next(point for point in machines if point.tags["machine_id"] == "M01")
        assert m01.fields["operation"]
        job = next(
            job
            for job in engine.machine_jobs("M01")
            if job.status.value == "RUNNING"
        )
        operation_duration = engine.configuration.station("M01").operations[
            job.current_operation_index
        ].duration_seconds
        assert m01.fields["operation_progress_percent"] == pytest.approx(
            job.operation_elapsed_seconds / operation_duration * 100
        )
        assert m01.fields["operation_cycle_seconds"] == operation_duration
        assert m01.fields["cycle_time_seconds"] > 0
        assert m01.fields["completed_job_count"] == 0
        assert m01.fields["active_fault_count"] == 1
        assert m01.fields["state_duration_seconds"] >= 0
        active_fault = next(
            point for point in points if point.measurement == "active_fault"
        )
        assert active_fault.fields["description"] == "Test fault detail"
        assert len([point for point in points if point.measurement == "approved_bin"]) == 4
        assert len([point for point in points if point.measurement == "inventory"]) == 4
        assert any(
            point.measurement == "production_metrics"
            and point.fields["packaged_lamp_count"] == 0
            for point in points
        )
        events = [point for point in points if point.measurement == "factory_event"]
        assert events
        assert any(point.tags["event_type"] == "production.started" for point in events)
        assert buffer.pending_count == len(points)
        assert engine.status is EngineStatus.RUNNING

        engine.force_stop("Telemetry downtime test")
        interrupted = producer.collect(engine)
        m01_after_interruption = next(
            point
            for point in interrupted
            if point.measurement == "machine_telemetry"
            and point.tags["machine_id"] == "M01"
        )
        assert m01_after_interruption.fields["interrupted_downtime_seconds"] > 0
        producer.close()


def test_worker_samples_all_seven_idle_machines_periodically(
    tmp_path, monkeypatch
) -> None:
    with Database(tmp_path / "line.db") as database:
        engine = ProductionEngine(database)
        buffer = PersistentTelemetryBuffer(tmp_path / "outbox.db")
        producer = TelemetryProducer(database, buffer)
        services = RuntimeServices(
            database,
            engine,
            engine.fault_manager,
            telemetry_producer=producer,
            telemetry_sample_interval_seconds=5,
        )
        worker = HMIWorker(lambda: services)
        worker._services = services
        ticks = iter((10.0, 16.0))
        monkeypatch.setattr("HMI.workers.time.monotonic", lambda: next(ticks))
        try:
            worker._on_tick()
            worker._on_tick()

            machine_points = [
                record.point
                for record in buffer.pending_batch(1000)
                if record.point.measurement == "machine_telemetry"
            ]
            expected_ids = {f"M{index:02d}" for index in range(1, 8)}
            assert len(machine_points) == 14
            assert {
                point.tags["machine_id"] for point in machine_points
            } == expected_ids
            assert all(point.tags["line"] == "main" for point in machine_points)
            assert all(
                point.fields["machine_state"]
                == engine.machine_state(point.tags["machine_id"]).value
                for point in machine_points
            )
            assert all(point.fields["engine_state"] == "STOPPED" for point in machine_points)
            assert engine.status is EngineStatus.STOPPED
            assert not engine.list_orders()
        finally:
            producer.close()


def test_event_cursor_prevents_duplicate_factory_event_enqueues(tmp_path) -> None:
    with Database(tmp_path / "line.db") as database:
        engine = make_engine(database)
        buffer = PersistentTelemetryBuffer(tmp_path / "outbox.db")
        producer = TelemetryProducer(database, buffer)

        first = producer.collect(engine)
        first_event_ids = {
            point.record_id
            for point in first
            if point.measurement == "factory_event"
        }
        assert first_event_ids
        assert buffer.event_cursor > 0

        second = producer.collect(engine)
        assert not any(point.measurement == "factory_event" for point in second)
        queued_events = {
            record.record_id
            for record in buffer.pending_batch(1000)
            if record.point.measurement == "factory_event"
        }
        assert queued_events == first_event_ids
        producer.close()


def test_outbox_survives_reopen_and_ignores_duplicate_record_ids(tmp_path) -> None:
    path = tmp_path / "outbox.db"
    buffer = PersistentTelemetryBuffer(path)
    point = make_point()
    buffer.enqueue_batch([point], event_cursor=23)
    buffer.enqueue_batch([point], event_cursor=7)
    assert buffer.pending_count == 1
    buffer.close()

    restored = PersistentTelemetryBuffer(path)
    assert restored.event_cursor == 23
    batch = restored.pending_batch()
    assert len(batch) == 1
    assert batch[0].point == point
    restored.acknowledge([point.record_id])
    assert restored.pending_count == 0
    restored.close()


def test_influx_configuration_validation_and_line_protocol_encoding(tmp_path) -> None:
    config = TelemetryConfig.from_environment(
        {
            "INFLUX_URL": "http://localhost:8086",
            "INFLUX_TOKEN": "test-token",
            "INFLUX_ORG": "test-org",
            "INFLUX_BUCKET": "test-bucket",
            "E10_BUFFER_PATH": str(tmp_path / "outbox.db"),
            "E10_BATCH_SIZE": "7",
        }
    )
    assert config.batch_size == 7
    assert config.buffer_path == tmp_path / "outbox.db"
    with pytest.raises(ValueError, match="missing E10 settings"):
        TelemetryConfig.from_environment({})
    with pytest.raises(ValueError, match="absolute http or https"):
        TelemetryConfig(
            url="localhost:8086",
            token="token",
            org="org",
            bucket="bucket",
        )

    point = TelemetryPoint(
        record_id="escaped",
        measurement="machine state",
        tags={"machine_id": "M,01"},
        fields={"state": 'run "ok"', "count": 2, "available": True},
        timestamp=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    line = point.to_line_protocol()
    assert line.startswith(
        'machine\\ state,machine_id=M\\,01 available=true,count=2i,state="run \\"ok\\"" '
    )
    assert line.endswith("1796083200000000000")


def test_influx_connection_failure_is_explicit_and_closes_client() -> None:
    class UnavailableClient:
        closed = False

        def __init__(self, **kwargs) -> None:
            del kwargs

        def ping(self) -> bool:
            return False

        def write_api(self, **kwargs):
            del kwargs
            return self

        def close(self) -> None:
            self.closed = True

    clients: list[UnavailableClient] = []

    def make_client(**kwargs) -> UnavailableClient:
        client = UnavailableClient(**kwargs)
        clients.append(client)
        return client

    config = TelemetryConfig(
        url="http://localhost:8086",
        token="token",
        org="org",
        bucket="bucket",
    )
    sink = InfluxDBTelemetrySink(config, client_factory=make_client)
    with pytest.raises(TelemetryDeliveryError, match="ping returned unavailable"):
        sink.validate_connection()
    assert clients[0].closed


def test_telemetry_error_messages_redact_secret_environment_values(
    tmp_path, monkeypatch, caplog
) -> None:
    token = "test-token-that-must-not-leak"
    monkeypatch.setenv("INFLUX_TOKEN", token)
    monkeypatch.setenv("GRAFANA_ADMIN_PASSWORD", "test-password-that-must-not-leak")
    influx_url = "https://user:password@influx.example.invalid"
    monkeypatch.setenv("INFLUX_URL", influx_url)
    messages: list[str] = []

    class Sink:
        def write_batch(self, _points) -> None:
            return None

        def close(self) -> None:
            return None

    buffer = PersistentTelemetryBuffer(tmp_path / "outbox.db")
    worker = TelemetryDeliveryWorker(
        buffer,
        Sink(),
        on_error=messages.append,
    )
    try:
        worker._report_error(
            TelemetryDeliveryError(
                f"request failed with token {token} and password "
                "test-password-that-must-not-leak at "
                "https://user:password@influx.example.invalid"
            )
        )
        reported = messages[0]
        health_error = worker.health.snapshot(0)["recent_errors"][0]["message"]
    finally:
        buffer.close()

    assert token not in caplog.text
    assert "test-password-that-must-not-leak" not in caplog.text
    assert influx_url not in caplog.text
    assert token not in reported
    assert "test-password-that-must-not-leak" not in reported
    assert influx_url not in reported
    assert token not in health_error
    assert "test-password-that-must-not-leak" not in health_error
    assert influx_url not in health_error


def test_influx_sink_reconnects_and_retries_the_same_batch() -> None:
    class FakeServer:
        write_attempts = 0

    server = FakeServer()

    class FakeWriteApi:
        def __init__(self, client) -> None:
            self.client = client

        def write(self, **kwargs) -> None:
            server.write_attempts += 1
            if server.write_attempts == 1:
                raise OSError("connection dropped")
            self.client.accepted_records = kwargs["record"]

        def close(self) -> None:
            return None

    class RecoveringClient:
        def __init__(self, **kwargs) -> None:
            del kwargs
            self.accepted_records: list[str] = []
            self.closed = False

        def ping(self) -> bool:
            return True

        def write_api(self, **kwargs):
            del kwargs
            return FakeWriteApi(self)

        def close(self) -> None:
            self.closed = True

    clients: list[RecoveringClient] = []

    def make_client(**kwargs) -> RecoveringClient:
        client = RecoveringClient(**kwargs)
        clients.append(client)
        return client

    config = TelemetryConfig(
        url="http://localhost:8086",
        token="token",
        org="org",
        bucket="bucket",
    )
    sink = InfluxDBTelemetrySink(config, client_factory=make_client)
    point = make_point()
    with pytest.raises(TelemetryDeliveryError, match="batch write failed"):
        sink.write_batch([point])
    sink.write_batch([point])
    assert len(clients) == 2
    assert clients[0].closed
    assert clients[1].accepted_records == [point.to_line_protocol()]
    sink.close()


def test_delivery_retries_without_blocking_production_or_losing_points(
    tmp_path,
) -> None:
    class RecoveringSink:
        def __init__(self) -> None:
            self.attempts = 0
            self.accepted_ids: list[str] = []

        def write_batch(self, points) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise TelemetryDeliveryError("offline")
            self.accepted_ids.extend(point.record_id for point in points)

        def close(self) -> None:
            return None

    with Database(tmp_path / "line.db") as database:
        engine = make_engine(database)
        buffer = PersistentTelemetryBuffer(tmp_path / "outbox.db")
        producer = TelemetryProducer(database, buffer)
        producer.collect(engine)
        before = engine.machine_jobs("M01")[0].total_elapsed_seconds
        sink = RecoveringSink()
        delivered = threading.Event()
        worker = TelemetryDeliveryWorker(
            buffer,
            sink,
            batch_size=1000,
            retry_interval_seconds=0.02,
            on_error=lambda _message: None,
        )

        worker.start()
        engine.advance(1)
        assert engine.machine_jobs("M01")[0].total_elapsed_seconds > before
        assert engine.status is EngineStatus.RUNNING

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if buffer.pending_count == 0:
                delivered.set()
                break
            time.sleep(0.01)
        assert delivered.is_set()
        assert sink.attempts >= 2
        assert sink.accepted_ids
        assert len(sink.accepted_ids) == len(set(sink.accepted_ids))
        worker.stop()
        producer.close()


def test_operator_runtime_enables_optional_telemetry_without_another_engine(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("E10_ENABLED", "true")
    monkeypatch.setenv("INFLUX_URL", "http://localhost:8086")
    monkeypatch.setenv("INFLUX_TOKEN", "test-token")
    monkeypatch.setenv("INFLUX_ORG", "test-org")
    monkeypatch.setenv("INFLUX_BUCKET", "test-bucket")
    monkeypatch.setenv("E10_BUFFER_PATH", str(tmp_path / "outbox.db"))

    services = create_runtime_services(tmp_path / "line.db")
    try:
        assert isinstance(services.engine, ProductionEngine)
        assert services.telemetry_producer is not None
        assert services.telemetry_delivery_worker is not None
        assert services.telemetry_error is None
        runtime = RuntimeServices(services.database, services.engine, services.fault_manager)
        assert runtime.engine is services.engine
        worker = HMIWorker(lambda: services)
        worker._services = services
        worker._on_tick()
        assert services.telemetry_producer.buffer.pending_count > 0
    finally:
        if services.telemetry_delivery_worker is not None:
            services.telemetry_delivery_worker.stop()
        if services.telemetry_producer is not None:
            services.telemetry_producer.close()
        services.database.close()


def test_telemetry_collection_failure_does_not_interrupt_demo_production(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("E10_ENABLED", "true")
    monkeypatch.setenv("INFLUX_URL", "http://localhost:8087")
    monkeypatch.setenv("INFLUX_TOKEN", "test-token")
    monkeypatch.setenv("INFLUX_ORG", "test-org")
    monkeypatch.setenv("INFLUX_BUCKET", "test-bucket")
    monkeypatch.setenv("E10_BUFFER_PATH", str(tmp_path / "outbox.db"))

    services = create_runtime_services(tmp_path / "line.db")
    errors: list[str] = []
    worker = HMIWorker(lambda: services)
    worker._services = services
    worker.error_occurred.connect(errors.append)
    try:
        assert services.demo_production is not None
        assert services.telemetry_producer is not None
        assert services.demo_production.engine is services.engine
        services.demo_production.start()

        def fail_collection(_engine: ProductionEngine):
            raise ValueError("simulated telemetry collection failure")

        monkeypatch.setattr(
            services.telemetry_producer, "collect", fail_collection
        )
        worker._on_tick()

        assert services.engine.status is EngineStatus.RUNNING
        assert len(services.engine.list_orders()) == 25
        assert errors and "production continues" in errors[-1]
        assert services.telemetry_health.snapshot(0)["recent_errors"]
    finally:
        if services.telemetry_delivery_worker is not None:
            services.telemetry_delivery_worker.stop()
        if services.telemetry_producer is not None:
            services.telemetry_producer.close()
        services.database.close()


def test_disabled_telemetry_does_not_create_outbox(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("E10_ENABLED", "false")
    monkeypatch.delenv("INFLUX_URL", raising=False)
    monkeypatch.setenv("E10_BUFFER_PATH", str(tmp_path / "outbox.db"))
    services = create_runtime_services(tmp_path / "line.db")
    try:
        assert services.telemetry_producer is None
        assert services.telemetry_delivery_worker is None
        assert not (tmp_path / "data" / "e10-telemetry.db").exists()
    finally:
        services.database.close()


def test_invalid_opt_in_settings_are_reported_without_blocking_engine(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("E10_ENABLED", "true")
    for key in ("INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG", "INFLUX_BUCKET"):
        monkeypatch.delenv(key, raising=False)
    services = create_runtime_services(tmp_path / "line.db")
    try:
        assert isinstance(services.engine, ProductionEngine)
        assert services.telemetry_producer is None
        assert "missing E10 settings" in services.telemetry_error
    finally:
        services.database.close()
