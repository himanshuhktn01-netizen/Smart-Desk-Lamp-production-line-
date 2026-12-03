"""InfluxDB delivery and durable buffering for read-only factory telemetry."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional, Protocol, Sequence
from urllib.parse import urlsplit


LOGGER = logging.getLogger(__name__)
DEFAULT_BUFFER_PATH = Path("data") / "e10-telemetry.db"


def redact_telemetry_secrets(message: str) -> str:
    """Redact secret-valued process settings before telemetry errors are exposed."""

    for name, value in os.environ.items():
        upper_name = name.upper()
        if value and (
            upper_name == "INFLUX_URL"
            or any(
                marker in upper_name
                for marker in ("TOKEN", "PASSWORD", "SECRET", "API_KEY")
            )
        ):
            message = message.replace(value, "[REDACTED]")
    return message


FieldValue = str | int | float | bool


class TelemetryError(RuntimeError):
    """Base error for E10 collection, buffering, and delivery."""


class TelemetryBufferError(TelemetryError):
    """The durable telemetry queue could not be read or written."""


class TelemetryDeliveryError(TelemetryError):
    """InfluxDB could not validate its connection or accept a batch."""


@dataclass(frozen=True)
class TelemetryConfig:
    """Validated InfluxDB and producer settings loaded from the environment."""

    url: str
    token: str = field(repr=False)
    org: str
    bucket: str
    buffer_path: Path = DEFAULT_BUFFER_PATH
    sample_interval_seconds: float = 5.0
    retry_interval_seconds: float = 5.0
    batch_size: int = 500
    timeout_ms: int = 10_000

    def __post_init__(self) -> None:
        parsed_url = urlsplit(self.url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            raise ValueError("INFLUX_URL must be an absolute http or https URL")
        for name, value in (
            ("INFLUX_TOKEN", self.token),
            ("INFLUX_ORG", self.org),
            ("INFLUX_BUCKET", self.bucket),
        ):
            if not value.strip():
                raise ValueError(f"{name} must not be empty")
        for name, value in (
            ("E10_SAMPLE_INTERVAL_SECONDS", self.sample_interval_seconds),
            ("E10_RETRY_INTERVAL_SECONDS", self.retry_interval_seconds),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{name} must be a finite positive number")
        if (
            isinstance(self.batch_size, bool)
            or not isinstance(self.batch_size, int)
            or self.batch_size <= 0
        ):
            raise ValueError("E10_BATCH_SIZE must be a positive integer")
        if (
            isinstance(self.timeout_ms, bool)
            or not isinstance(self.timeout_ms, int)
            or self.timeout_ms <= 0
        ):
            raise ValueError("INFLUX_TIMEOUT_MS must be a positive integer")

    @classmethod
    def from_environment(
        cls, environ: Optional[Mapping[str, str]] = None
    ) -> TelemetryConfig:
        """Create settings from process environment or an explicit mapping."""

        values = os.environ if environ is None else environ
        missing = [
            key
            for key in ("INFLUX_URL", "INFLUX_TOKEN", "INFLUX_ORG", "INFLUX_BUCKET")
            if not values.get(key, "").strip()
        ]
        if missing:
            raise ValueError(f"missing E10 settings: {', '.join(missing)}")
        try:
            return cls(
                url=values["INFLUX_URL"].strip(),
                token=values["INFLUX_TOKEN"].strip(),
                org=values["INFLUX_ORG"].strip(),
                bucket=values["INFLUX_BUCKET"].strip(),
                buffer_path=Path(
                    values.get("E10_BUFFER_PATH", str(DEFAULT_BUFFER_PATH))
                ),
                sample_interval_seconds=float(
                    values.get("E10_SAMPLE_INTERVAL_SECONDS", "5")
                ),
                retry_interval_seconds=float(
                    values.get("E10_RETRY_INTERVAL_SECONDS", "5")
                ),
                batch_size=int(values.get("E10_BATCH_SIZE", "500")),
                timeout_ms=int(values.get("INFLUX_TIMEOUT_MS", "10000")),
            )
        except (TypeError, ValueError) as error:
            raise ValueError(f"invalid E10 telemetry configuration: {error}") from error


@dataclass(frozen=True)
class TelemetryPoint:
    """One validated, timestamped InfluxDB measurement."""

    record_id: str
    measurement: str
    tags: Mapping[str, str]
    fields: Mapping[str, FieldValue]
    timestamp: datetime

    def __post_init__(self) -> None:
        if not self.record_id.strip() or not self.measurement.strip():
            raise ValueError("telemetry record and measurement IDs must not be empty")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("telemetry timestamps must be timezone-aware")
        if not self.fields:
            raise ValueError("telemetry points must contain at least one field")
        for name, value in self.fields.items():
            if not name or not isinstance(value, (str, int, float, bool)):
                raise ValueError(f"unsupported telemetry field: {name}")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError(f"telemetry field {name} must be finite")
        if any(
            not isinstance(key, str)
            or not isinstance(value, str)
            or not key
            or not value
            for key, value in self.tags.items()
        ):
            raise ValueError("telemetry tag keys and values must not be empty")

    def to_line_protocol(self) -> str:
        """Serialize this point deterministically using Influx line protocol."""

        identity = _escape_identifier(self.measurement)
        for key, value in sorted(self.tags.items()):
            identity += f",{_escape_identifier(key)}={_escape_identifier(value)}"
        encoded_fields = ",".join(
            f"{_escape_identifier(key)}={_format_field(value)}"
            for key, value in sorted(self.fields.items())
        )
        timestamp = self.timestamp.astimezone(timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        elapsed = timestamp - epoch
        nanoseconds = (
            (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000_000
            + elapsed.microseconds * 1_000
        )
        return f"{identity} {encoded_fields} {nanoseconds}"

    def to_json(self) -> str:
        """Serialize a point for the durable queue."""

        return json.dumps(
            {
                "record_id": self.record_id,
                "measurement": self.measurement,
                "tags": dict(self.tags),
                "fields": dict(self.fields),
                "timestamp": self.timestamp.isoformat(),
            },
            separators=(",", ":"),
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, payload: str) -> TelemetryPoint:
        value = json.loads(payload)
        return cls(
            record_id=value["record_id"],
            measurement=value["measurement"],
            tags=value["tags"],
            fields=value["fields"],
            timestamp=datetime.fromisoformat(value["timestamp"]),
        )


def _escape_identifier(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(",", "\\,")
        .replace(" ", "\\ ")
        .replace("=", "\\=")
    )


def _format_field(value: FieldValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("InfluxDB fields cannot contain non-finite numbers")
        return format(value, ".17g")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\r", "\\r").replace("\n", "\\n")
    return f'"{escaped}"'


@dataclass(frozen=True)
class BufferedTelemetry:
    """A queued point together with its stable buffer identifier."""

    record_id: str
    point: TelemetryPoint


class PersistentTelemetryBuffer:
    """SQLite-backed outbox; independent of the production database schema."""

    def __init__(self, path: str | Path = DEFAULT_BUFFER_PATH) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._closed = False
        connection: sqlite3.Connection | None = None
        try:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                self.path,
                timeout=5.0,
                check_same_thread=False,
            )
            self._connection = connection
            self._connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA foreign_keys = ON")
            if self.path != ":memory:":
                connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS pending_telemetry (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telemetry_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                INSERT OR IGNORE INTO telemetry_state (key, value)
                VALUES ('factory_event_rowid', '0');
                """
            )
            connection.commit()
        except sqlite3.Error as error:
            if connection is not None:
                connection.close()
            raise TelemetryBufferError(f"could not initialize telemetry buffer: {error}") from error
        except OSError as error:
            if connection is not None:
                connection.close()
            raise TelemetryBufferError(f"could not create telemetry buffer: {error}") from error

    @property
    def event_cursor(self) -> int:
        with self._lock:
            connection = self._connection_or_raise()
            try:
                row = connection.execute(
                    "SELECT value FROM telemetry_state WHERE key = 'factory_event_rowid'"
                ).fetchone()
                return int(row["value"])
            except (sqlite3.Error, TypeError, ValueError) as error:
                raise TelemetryBufferError(f"could not read telemetry event cursor: {error}") from error

    def enqueue_batch(
        self, points: Sequence[TelemetryPoint], *, event_cursor: Optional[int] = None
    ) -> None:
        """Persist a sample batch and its event cursor atomically."""

        now = datetime.now(timezone.utc).isoformat()
        rows = [(point.record_id, point.to_json(), now) for point in points]
        with self._lock:
            connection = self._connection_or_raise()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO pending_telemetry
                        (record_id, payload_json, created_at)
                    VALUES (?, ?, ?)
                    """,
                    rows,
                )
                if event_cursor is not None:
                    if event_cursor < 0:
                        raise ValueError("event cursor must be non-negative")
                    connection.execute(
                        """
                        INSERT INTO telemetry_state (key, value)
                        VALUES ('factory_event_rowid', ?)
                        ON CONFLICT(key) DO UPDATE SET value =
                            CAST(MAX(
                                CAST(telemetry_state.value AS INTEGER),
                                CAST(excluded.value AS INTEGER)
                            ) AS TEXT)
                        """,
                        (str(event_cursor),),
                    )
                connection.commit()
            except (sqlite3.Error, ValueError) as error:
                connection.rollback()
                raise TelemetryBufferError(f"could not queue telemetry batch: {error}") from error

    def pending_batch(self, limit: int = 500) -> tuple[BufferedTelemetry, ...]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("batch limit must be a positive integer")
        with self._lock:
            connection = self._connection_or_raise()
            try:
                rows = connection.execute(
                    """
                    SELECT record_id, payload_json FROM pending_telemetry
                    ORDER BY sequence LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return tuple(
                    BufferedTelemetry(row["record_id"], TelemetryPoint.from_json(row["payload_json"]))
                    for row in rows
                )
            except (sqlite3.Error, ValueError, TypeError, KeyError) as error:
                raise TelemetryBufferError(f"could not read queued telemetry: {error}") from error

    def acknowledge(self, record_ids: Sequence[str]) -> None:
        """Remove only records that the sink has accepted."""

        if not record_ids:
            return
        with self._lock:
            connection = self._connection_or_raise()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.executemany(
                    "DELETE FROM pending_telemetry WHERE record_id = ?",
                    ((record_id,) for record_id in record_ids),
                )
                connection.commit()
            except sqlite3.Error as error:
                connection.rollback()
                raise TelemetryBufferError(f"could not acknowledge telemetry: {error}") from error

    @property
    def pending_count(self) -> int:
        with self._lock:
            connection = self._connection_or_raise()
            try:
                row = connection.execute(
                    "SELECT COUNT(*) AS count FROM pending_telemetry"
                ).fetchone()
                return int(row["count"])
            except sqlite3.Error as error:
                raise TelemetryBufferError(f"could not count queued telemetry: {error}") from error

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._connection.close()
            self._closed = True

    def _connection_or_raise(self) -> sqlite3.Connection:
        if self._closed:
            raise TelemetryBufferError("telemetry buffer is closed")
        return self._connection


class InfluxDBTelemetrySink:
    """Synchronous batched InfluxDB writer with reconnect-on-failure behavior."""

    def __init__(
        self,
        config: TelemetryConfig,
        *,
        client_factory: Optional[Callable[..., object]] = None,
    ) -> None:
        self.config = config
        self._client_factory = client_factory
        self._client: object | None = None
        self._write_api: object | None = None
        self._lock = threading.Lock()

    def validate_connection(self) -> bool:
        """Ping InfluxDB and raise an explicit error if it is unavailable."""

        with self._lock:
            try:
                client = self._connect()
                if not client.ping():
                    raise TelemetryDeliveryError("InfluxDB ping returned unavailable")
                return True
            except TelemetryDeliveryError:
                self._disconnect()
                raise
            except Exception as error:
                self._disconnect()
                raise TelemetryDeliveryError(f"InfluxDB connection failed: {error}") from error

    def write_batch(self, points: Sequence[TelemetryPoint]) -> None:
        """Write a batch in one request; failed batches remain in the outbox."""

        if not points:
            return
        with self._lock:
            try:
                if self._client is None:
                    client = self._connect()
                    if not client.ping():
                        raise TelemetryDeliveryError("InfluxDB ping returned unavailable")
                if self._write_api is None:
                    raise TelemetryDeliveryError("InfluxDB write API is unavailable")
                from influxdb_client import WritePrecision

                self._write_api.write(
                    bucket=self.config.bucket,
                    org=self.config.org,
                    record=[point.to_line_protocol() for point in points],
                    write_precision=WritePrecision.NS,
                )
            except TelemetryDeliveryError:
                self._disconnect()
                raise
            except Exception as error:
                self._disconnect()
                raise TelemetryDeliveryError(f"InfluxDB batch write failed: {error}") from error

    def close(self) -> None:
        with self._lock:
            self._disconnect()

    def _connect(self) -> object:
        if self._client is not None:
            return self._client
        try:
            if self._client_factory is None:
                from influxdb_client import InfluxDBClient

                factory: Callable[..., object] = InfluxDBClient
            else:
                factory = self._client_factory
            client = factory(
                url=self.config.url,
                token=self.config.token,
                org=self.config.org,
                timeout=self.config.timeout_ms,
            )
            from influxdb_client.client.write_api import SYNCHRONOUS

            self._client = client
            self._write_api = client.write_api(write_options=SYNCHRONOUS)
            return client
        except Exception as error:
            self._disconnect()
            raise TelemetryDeliveryError(f"could not connect to InfluxDB: {error}") from error

    def _disconnect(self) -> None:
        write_api, client = self._write_api, self._client
        self._write_api = None
        self._client = None
        close_errors: list[Exception] = []
        try:
            if write_api is not None:
                write_api.close()
        except Exception as error:
            close_errors.append(error)
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception as error:
                    close_errors.append(error)
        if close_errors:
            raise TelemetryDeliveryError(
                "InfluxDB client shutdown failed: "
                + "; ".join(str(error) for error in close_errors)
            ) from close_errors[0]


class TelemetrySink(Protocol):
    """Minimal interface required by the background delivery worker."""

    def write_batch(self, points: Sequence[TelemetryPoint]) -> None: ...

    def close(self) -> None: ...


class TelemetryHealth:
    """Thread-safe last-known Influx delivery state for the operator HMI."""

    def __init__(self, *, enabled: bool = False) -> None:
        self._lock = threading.Lock()
        self._enabled = enabled
        self._influx_status = "Waiting" if enabled else "Disabled"
        self._delivery_status = "Idle" if enabled else "Disabled"
        self._last_successful_at: str | None = None
        self._recent_errors: deque[dict[str, str]] = deque(maxlen=10)

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = enabled
            self._influx_status = "Waiting" if enabled else "Disabled"
            self._delivery_status = "Idle" if enabled else "Disabled"

    def record_attempt(self) -> None:
        with self._lock:
            self._influx_status = "Connecting"
            self._delivery_status = "Sending"

    def record_success(self, occurred_at: datetime) -> None:
        with self._lock:
            self._influx_status = "Connected"
            self._delivery_status = "Delivered"
            self._last_successful_at = occurred_at.astimezone(timezone.utc).isoformat()

    def record_error(self, message: str) -> None:
        message = redact_telemetry_secrets(message)
        with self._lock:
            self._influx_status = "Unavailable"
            self._delivery_status = "Retrying"
            if not self._recent_errors or self._recent_errors[-1]["message"] != message:
                self._recent_errors.append(
                    {
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "message": message,
                    }
                )

    def snapshot(self, pending_count: int) -> dict[str, object]:
        with self._lock:
            return {
                "enabled": self._enabled,
                "influx_status": self._influx_status,
                "delivery_status": self._delivery_status,
                "pending_buffer_count": pending_count,
                "last_successful_at": self._last_successful_at,
                "recent_errors": tuple(dict(item) for item in self._recent_errors),
            }


class TelemetryDeliveryWorker:
    """Background outbox sender; network failures never block production ticks."""

    def __init__(
        self,
        buffer: PersistentTelemetryBuffer,
        sink: TelemetrySink,
        *,
        batch_size: int = 500,
        retry_interval_seconds: float = 5.0,
        on_error: Optional[Callable[[str], None]] = None,
        health: Optional[TelemetryHealth] = None,
    ) -> None:
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
            raise ValueError("batch size must be positive")
        if (
            isinstance(retry_interval_seconds, bool)
            or not isinstance(retry_interval_seconds, (int, float))
            or not math.isfinite(retry_interval_seconds)
            or retry_interval_seconds <= 0
        ):
            raise ValueError("retry interval must be finite and positive")
        self.buffer = buffer
        self.sink = sink
        self.batch_size = batch_size
        self.retry_interval_seconds = retry_interval_seconds
        self.on_error = on_error
        self.health = health or TelemetryHealth(enabled=True)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None

    def start(self) -> None:
        """Start the single background sender thread."""

        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="e10-telemetry-delivery",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout_seconds: float = 12.0) -> None:
        """Stop after the current bounded delivery attempt has finished."""

        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout_seconds)
            if thread.is_alive():
                raise TelemetryError("telemetry delivery did not stop before timeout")
        self.sink.close()

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                batch = self.buffer.pending_batch(self.batch_size)
                if not batch:
                    self._stop_event.wait(self.retry_interval_seconds)
                    continue
                self.health.record_attempt()
                self.sink.write_batch(tuple(record.point for record in batch))
                self.buffer.acknowledge(tuple(record.record_id for record in batch))
                self.health.record_success(datetime.now(timezone.utc))
                self._last_error = None
            except TelemetryError as error:
                self._report_error(error)
                self._stop_event.wait(self.retry_interval_seconds)
            except sqlite3.Error as error:
                self._report_error(error)
                self._stop_event.wait(self.retry_interval_seconds)

    def _report_error(self, error: Exception) -> None:
        message = redact_telemetry_secrets(str(error))
        self.health.record_error(message)
        if message != self._last_error:
            LOGGER.warning(
                "E10 telemetry delivery failed; queued records will be retried: %s",
                message,
            )
            if self.on_error is not None:
                try:
                    self.on_error(message)
                except Exception as callback_error:
                    LOGGER.error(
                        "E10 telemetry error callback failed: %s",
                        redact_telemetry_secrets(str(callback_error)),
                    )
        else:
            LOGGER.debug("E10 telemetry retry remains unavailable: %s", message)
        self._last_error = message
