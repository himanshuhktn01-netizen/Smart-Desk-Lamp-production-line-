# Adaptive Smart Desk Lamp Production Line

A Python 3.12 production-line simulation for Basic, Smart, and Premium desk lamps. One authoritative `ProductionEngine` runs a seven-machine line, while a separate MES manages customer demand, work orders, tracking, genealogy, and reports.

## Production line

| Machine | Role |
| --- | --- |
| M01 | Aluminium base manufacture |
| M02 | Adjustable arm manufacture |
| M03 | Plastic housing manufacture |
| M04 | LED module manufacture |
| M05 | Final assembly |
| M06 | Final testing |
| M07 | Packaging |

M01-M04 operate independently. Components await QC and enter FIFO approved-component BINs before assembly. M05 uses the configured variant BOM, M06 records final test results, and M07 packages products only after a passing final test. Packaged lamps are the authoritative finished-output count. Production, material movements, quality decisions, interruptions, and product genealogy are persisted.

The three variants are **Basic Lamp**, **Smart Lamp**, and **Premium Lamp**. Their assembly and packaging requirements use the configurable inventory BOM service. Default electronic/material quantities and test criteria are simulation examples, not engineering-approved manufacturing specifications; configure and validate BOMs and test criteria for any non-demo use.

## Install and verify

Use the global Python 3.12.4 installation. The project pins `pysqlite3==0.6.2`, using its bundled SQLite driver consistently for the shared WAL database. Startup rejects SQLite runtimes older than 3.51.3.

```powershell
py -3.12 -m pip install -r requirements.txt
py -3.12 --version
py -3.12 -c "import sys; sys.path.insert(0, 'src'); from lampline.storage.sqlite_driver import SQLITE_RUNTIME_VERSION; print('SQLite', SQLITE_RUNTIME_VERSION)"
```

Do not open the application's live database with standard-library `sqlite3` or another SQLite driver. Application services share the same configured database and bundled driver.

## Start both applications

Open separate terminals in the project directory:

```powershell
py -3.12 hmi.py
py -3.12 mes_hmi.py
```

The normal operator HMI and MES HMI are distinct applications. Either can initiate automatic production, and both communicate with the same Engine Host. The normal HMI connects to or starts the host during its startup; the MES starts/discovers it when production is requested. The Engine Host is the sole owner of the production engine, machine timing/state, runtime queues, and execution. It communicates with each HMI over the local IPC interface. MES does not construct an engine; closing MES only closes its own database connection and worker. The operator HMI owns machine controls, fault handling, and graceful production shutdown.

## Automatic and manual operation

Automatic Demo Mode is enabled by default:

- The normal HMI starts a **Basic-only** automatic run; the MES HMI starts a **multi-variant** run. A running run keeps the profile chosen by its first accepted Start request, even if the other HMI also requests Start.
- Each run creates at most **10 demo customer orders**, one at a time as eligible work completes. Each order contains **2 or 3 lamps total**. Multi-variant runs cycle through Basic, Smart, and Premium orders; Basic-only runs contain only Basic Lamps.
- Eligible confirmed genuine customer orders are released ahead of generated demo demand. Confirmed orders are translated into MES work orders and released through the existing engine integration. Repeated Start requests reuse the persisted active run and do not duplicate orders.
- Demo inventory initialization adds clearly labelled simulation stock only where appropriate and configures defaults only when BOMs or test criteria are not already configured. Low-stock replenishment records supplier receipt transactions and factory events.
- Automatic demo QC generates deterministic component measurements and evaluates them against configured inspection criteria. Failed batches follow the configured rework/reinspection or scrap-and-replacement path; the replacement limit prevents endless retries. Automatic M06 testing records deterministic measurements and evaluates the configured variant criteria. Failed lamps are reworked and retested once or scrapped; M07 packages only passing lamps.
- Run order counts, profile, packaged quantity, and completion state are persisted. Actual completed quantity comes from successful packaging records. When all 10 orders are fully completed, the Engine Host requests a graceful stop; a later Start creates a new run. Both HMIs display the persisted profile, run progress, and current order when available.

The default simulation speed is 12x, M05 release interval is 360 simulated seconds (10 lamps/hour pacing target), machine capacity is 1, and approved BIN capacity is 10. The legacy `sample_order_quantity` setting is retained for database compatibility but does not control bounded automatic run orders. These are simulation settings, not physical equipment guarantees.

Turn Auto Demo Mode off for manual QC and final-test decisions. Operators can create genuine customer orders in the MES, confirm them, generate/queue work orders, and authorize release. Customer ordered quantities are not edited through work-order planning. Queueing alone does not start production; release requires authorization, and the engine's existing inventory/BOM checks still apply. The normal HMI's Start and Stop controls remain production-line controls.

The MES Customer Orders page also permits deletion of only unlinked sample/demo orders in Draft or Cancelled status. Bulk cleanup is limited to unlinked Cancelled demo orders. Genuine customer orders and any orders with work or production history are protected.

The ordinary **Reset** control resets operational state only; it preserves production, quality, fault, inventory, and MES history. **Force Stop** immediately aborts active machine jobs and marks affected unfinished orders aborted; **Stop (graceful)** finishes active operations first. **Clear Previous Orders** is a separate, safety-checked operator action for eligible standalone engine orders. MES-linked customer/work-order records and protected quality, fault, scrap, rework, genealogy, and unrelated production history are retained.

In MES, **Discard Current Order** cancels only the active customer's unfinished quantity. Already packaged lamps, their packaging and traceability records, quality history, genealogy, inventory movements, and the associated work-order packaged count remain preserved. The discard operation clears active machine assignments and queue demand, aborts unfinished runtime work, and cancels the remaining work-order quantity consistently. When the discarded order belongs to an automatic demo run, MES records the unfinished quantities and automatically generates a confirmed replacement customer order in the discarded order's demo-run slot. Completed quantities are not copied into the replacement order.

## MES features

The separate MES application provides customer order management, work-order and queue management, live tracking, genealogy lookup by finished lamp/work order/customer order, and reporting. Its Production Line page reuses the normal HMI's machine cards and shared engine snapshots to show M01–M07 states and operations, four approved BIN levels/capacities, current order/variant, and packaged progress. Actual completed quantities come from packaged production records. Reports cover customer orders, production, variants, quality, genealogy, daily production, and weekly production; export formats are PDF, CSV, and XLSX. The Reporting page includes a **Save Location** field, defaulting to `reports`; entering a valid folder directs the existing filename-based PDF, CSV, or XLSX export to that folder and displays invalid or unwritable paths as clear export errors. Notifications are persisted and deduplicated from factory events and are visible to both applications.

## Database and architecture

SQLite schema version is **14**. Migration 14 adds persistent demo-run records and nullable run/order sequence links for generated demo orders; existing customer orders and production history are preserved. Database initialization applies controlled, transactional migrations. The schema contains production, inventory/BOM, testing, packaging, fault, MES, runtime, IPC/release-request, settings, run history, factory-event, and notification data.

- `src/lampline/core/engine_host.py` owns the authoritative engine process and its per-database lock.
- `src/lampline/core/engine_ipc.py` carries engine status, control, and MES production-release requests.
- `src/lampline/core/auto_production.py` coordinates persisted Basic-only and multi-variant demo runs, eligible work orders, graceful run completion, and next-run creation.
- `src/lampline/core/demo_bootstrap.py` handles demo-only stock initialization and replenishment.
- `src/lampline/mes.py` and `src/lampline/work_orders.py` implement MES services; `reporting.py` supplies exports.
- The normal operator UI is launched from `hmi.py`; the separate MES UI is launched from `mes_hmi.py`.
- The Engine Host writes diagnostic lifecycle, execution-failure, recovery, and shutdown information to the rotating `data/logs/engine-host.log` file. It also exposes recent recovery and coordinator diagnostics to the HMIs.

Engine Host startup reconciles stale interrupted jobs before loading persisted runtime jobs into the scheduler. Legacy or orphan interrupted Force Stop work is marked aborted, linked production/work-order dispositions are updated consistently, affected machines are released, and aborted jobs are never resumed. Interruption records without an existing persisted record are created as explicit audit records using the runtime-job metadata. Separately, interrupted work attributable to an unexpected Engine Host restart is evaluated for resumption only when its persisted output is absent and the interrupted stage can be safely requeued; completed stages and already-recorded QC, assembly, test, or packaging output are not replayed. Force Stop is not the same as unexpected-restart recovery: Force Stop remains immediately terminal and is never resumed.

## Validation

```powershell
py -3.12 -m pytest -q
py -3.12 -m compileall -q .
git diff --check
```

## Scope and limitations

This is a deterministic software simulation, not a connection to physical machines, a validated manufacturing recipe, or a substitute for production safety qualification. Demo material amounts, BOMs, test criteria, pacing, and simulated measurements are for simulation only and require engineering review before real-world use. Unexpected Engine Host restart recovery resumes only verified safe interrupted work; stale interrupted Force Stop work is reconciled as aborted and is never resumed. Engine Host availability is required for production execution; MES reports its unavailable state and retains pending release requests when it cannot connect. E10 and CMMS are not implemented.
