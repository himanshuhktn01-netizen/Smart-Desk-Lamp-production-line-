# Architecture

## Applications and service boundaries

The project has two independent PySide6 applications:

- `py -3.12 hmi.py` starts the operator HMI. It provides line monitoring and controls, machine pause/resume, quality and inventory access, production history, notifications, and fault administration.
- `py -3.12 mes_hmi.py` starts the MES HMI. It provides a dashboard, Production Line, customer orders, work orders, production queue, live tracking, genealogy search, reports/exports, and notifications.

The normal HMI remains the machine-operations interface; the MES HMI does not replace it. Database-backed GUI operations run on Qt worker threads and communicate with the windows through signals and slots.

## Single production authority

`EngineHostRunner` in `src/lampline/core/engine_host.py` owns the single authoritative `ProductionEngine` for a database. The Engine Host owns machine execution, runtime queues, scheduling, simulation timing, lifecycle transitions, and recovery. A per-database engine lock prevents a second host from claiming the same database.

The HMIs are clients of this engine through `src/lampline/core/engine_ipc.py`. IPC supports status/snapshot queries, operator controls, and MES release requests with persisted request identities and idempotent resubmission. The normal HMI connects to or starts the host during its startup; MES startup alone does not construct an engine or change engine state, and MES requests host startup only when production is requested. If the host is unavailable, MES shows the unavailable connection and pending release requests instead of creating a fallback engine.

MES owns customer orders, work orders, queue organization, production tracking, genealogy, reporting, and event synchronization. Authorized release requests pass through the existing engine interface, where inventory and BOM validation remain authoritative. Queueing an order does not itself start the line. Either HMI can initiate automatic production, but only the host executes it.

Both HMIs send Factory Reset through the Engine Host; neither constructs an engine or clears production data independently. Reset requires the authoritative engine to be stopped with no running machine jobs and the exact operator confirmation `CLEAR ALL DATA`. Transactional records are deleted in one SQLite transaction. The immutable genealogy trigger is temporarily removed and recreated within that same transaction so rollback restores it automatically. Generated report files are staged so database failure restores them. After commit, the existing engine instance clears its in-memory runtime queues and state. Configuration and schema/migrations remain intact. Reset does not create demand or initialize inventory; the next Start creates a new profile-specific demo run and first order, then initializes demo stock as required.

The normal HMI requests graceful shutdown when the operator closes it during active production and waits asynchronously for the engine to reach STOPPED. Closing MES does not stop production. An unexpected host restart invokes the engine's persisted interrupted-operation recovery; this is distinct from ordinary graceful shutdown.

## Production and data flow

M01-M04 manufacture aluminium bases, adjustable arms, plastic housings, and LED modules independently. Quality-approved components enter FIFO approved BINs. M05 assembles the configured variant BOM, M06 records the final test, and M07 packages only passing lamps. A persisted packaging record is the source of actual finished output.

Configurable inventory BOMs and test criteria are shared by production and MES; MES has no duplicate execution BOM. Automatic demo mode can initialize demo inventory once, replenish configured low stock, and record automatic QC/final-test results. Its default stock, quantities, criteria, and pass behavior are simulation data only, not validated production specifications. Manual mode retains operator quality and final-test decisions. Rework, scrap, fault, interruption, and genealogy records are retained.

`src/lampline/core/auto_production.py` coordinates persisted, profile-specific demo runs. The normal HMI requests `BASIC_ONLY`; the MES HMI requests `MULTI_VARIANT`. The first accepted Start request establishes the profile for an active run, and further requests reuse that run. Each run has a persisted limit of 10 generated customer orders; each order contains two or three lamps total. Multi-variant runs cycle through Basic, Smart, and Premium. Eligible genuine orders are released ahead of demo orders and do not consume the run limit. The coordinator generates the next demo order only after current eligible demand completes. At 10/10 completed orders it requests the engine's graceful stop; a later Start creates a new run. Profile, order sequence, completed-order count, packaged quantity, timestamps, and run status are persisted for restart recovery. Notifications derive from deduplicated run and order events.

## Persistence and migrations

`src/lampline/storage/database.py` manages SQLite schema version **14**, including controlled migrations, transactions, foreign-key enforcement, and WAL configuration. Migration 14 adds `demo_production_runs` and nullable run/order sequence links on generated demo customer orders; older production, MES, and customer-order history is preserved. The database contains core production orders/runtime, materials and transactions, BOM requirements, component/finished-product genealogy, quality, packaging, fault and interruption history, MES orders/work orders/queue/tracking, persisted engine IPC requests, demo settings/bootstrap state, run history, factory events, and notifications.

Factory Reset adds no migration and does not change schema version 14. The MES Production Line view reuses the operator HMI's machine-card widgets and the same Engine Host snapshot, including machine states/operations, four BIN levels/capacities, and current order progress.

Every application database connection uses the shared `pysqlite3` adapter in `src/lampline/storage/sqlite_driver.py`. `requirements.txt` pins `pysqlite3==0.6.2`; startup checks that bundled SQLite is at least 3.51.3. The validated Python 3.12.4 environment reported SQLite 3.54.1. Do not mix standard-library SQLite connections with the application's live WAL database.

Factory events are persisted by production and MES services. `FactoryNotificationService` maps supported events to deduplicated persisted notifications, consumed by both HMIs. MES tracking synchronizes from persisted production records/events rather than inventing completed counts; only successful packaging increments actual completed output.

## Reporting

`MESReportingService` in `src/lampline/reporting.py` supplies customer order, production, variant, quality, genealogy, daily, and weekly reports. It exports PDF, CSV, and XLSX. The MES HMI calls this implementation from its worker thread instead of duplicating report-generation logic.

## Startup and tests

Install dependencies and check the Python/SQLite environment:

```powershell
py -3.12 -m pip install -r requirements.txt
py -3.12 --version
py -3.12 -c "import sys; sys.path.insert(0, 'src'); from lampline.storage.sqlite_driver import SQLITE_RUNTIME_VERSION; print(SQLITE_RUNTIME_VERSION)"
```

Run each application in its own terminal using `py -3.12 hmi.py` and `py -3.12 mes_hmi.py`. Either application may initiate automatic production against the shared Engine Host.

Run tests and static checks:

```powershell
py -3.12 -m pytest -q
py -3.12 -m compileall -q .
git diff --check
```

## Limitations

The software simulates production; it does not operate or validate physical equipment. Default demo material quantities, BOMs, test criteria, pacing, and automatic PASS outcomes are not engineering-approved. An unclean host restart records active operations as interrupted; persisted run progress is retained, but interrupted operations require the existing operator recovery workflow before they can proceed. A reachable Engine Host is necessary to execute production. E10 and CMMS are outside the current project scope.
