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