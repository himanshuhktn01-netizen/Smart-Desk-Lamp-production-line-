# Architecture

## Core packages

- `src/lampline/core`: production engine, machine runtimes, state manager, models, and events.
- `src/lampline/production`: inventory, component manufacture, QC, rework, assembly, final testing, packaging, pacing, fault management, and station configuration.
- `src/lampline/storage`: SQLite schema, migrations, transactions, WAL, and read-only connections.
- `HMI`: PySide6 window, pages, worker thread, machine cards, and fault dashboard.

## Authority and concurrency

`ProductionEngine` is the authority for machine lifecycle, job scheduling, simulation pacing, full-BIN blocking, and stop/fault transitions. `HMIWorker` owns database-backed services on a dedicated Qt thread and publishes immutable-by-convention snapshots through Qt signals.

## Persistence

SQLite uses a retained writer connection and URI read-only connections for reads. Schema migrations are transactional and preserve existing records. Foreign keys remain enabled. Components, lamps, test records, packages, faults, and operation history have persistent identifiers and relationships.

## Startup

`hmi.py` inserts `src` into `sys.path`, creates `QApplication`, and constructs `MainWindow` with a worker-owned database and engine factory. Database and engine initialization run on the HMI worker thread. Closing the window shuts down the worker and database connection.

## E10 telemetry

When `E10_ENABLED=true`, the existing HMI worker samples its one
`ProductionEngine` through public machine/job snapshots, inventory services,
fault history, and persisted factory events. Collection is read-only and the
InfluxDB writer runs in a separate background thread. A separate SQLite outbox
stores pending points and the event cursor; it does not migrate or modify the
production database. Delivery retries after connection failures, and deterministic
measurement timestamps/identifiers make replay idempotent where InfluxDB points
share the same measurement, tags, and timestamp. Docker Compose provides
independently managed InfluxDB and Grafana services with six provisioned
dashboards and threshold-based alerts; it is not started by the HMI. The
operator HMI includes a read-only E10 Monitoring page for local delivery health
and machine snapshots. Variant is not present in the producer schema, so
dashboard variant filtering is not available.
See [e10_setup.md](e10_setup.md) for configuration and operation.