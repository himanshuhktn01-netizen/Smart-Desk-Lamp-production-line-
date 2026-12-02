# Project Overview

The Adaptive Smart Desk Lamp Production Line is a Python 3.12 manufacturing simulation with a seven-machine production line, a normal operator HMI, and a separate Manufacturing Execution System (MES) HMI.

## Products and manufacturing flow

The supported lamp variants are Basic, Smart, and Premium. Variant-specific assembly and packaging BOM requirements and M06 final-test criteria are configured through the shared production services. BOMs include purchased electronic components. The default demo BOM/material values and test criteria are simulation examples; they are configurable and are not validated manufacturing instructions.

| Station | Function |
| --- | --- |
| M01 | Aluminium base |
| M02 | Adjustable arm |
| M03 | Plastic housing |
| M04 | LED module |
| M05 | Final assembly |
| M06 | Final testing |
| M07 | Packaging |

M01-M04 work independently. Produced components wait for their QC decision; approved components enter corresponding FIFO BINs, and assembly consumes the required components and variant materials from configured BOMs. A full component BIN blocks its relevant upstream route. M06 test records determine whether a product can proceed to M07. A lamp counts as completed only when packaging succeeds.

## Applications and responsibilities

Start the applications separately:

```powershell
py -3.12 hmi.py
py -3.12 mes_hmi.py
```

The **operator HMI** is responsible for machine execution controls, monitoring, production timing/state, faults, recovery actions, inventory/QC views, and production history.

The **MES HMI** is responsible for customer orders, work orders, planning/queue management, authorized production release, progress tracking, product genealogy, reports, and notifications. It provides dashboard, Production Line, customer-order, work-order, production-queue, live-tracking, genealogy, and reporting pages. Its Production Line view reuses the operator machine cards and shared snapshot to show M01–M07 state/operations, four approved BIN levels/capacities, and current order/variant progress. It supports PDF, CSV, and XLSX reports through the existing reporting service.

Either HMI may initiate automatic production. Both applications use the same local Engine Host and its one authoritative `ProductionEngine`; the MES HMI does not create an engine or execute machine work. The normal HMI connects to or starts the host during startup; MES requests host startup when production is requested. The host is locked per database. MES displays an unavailable state and retains pending release requests if it cannot communicate with the engine. Closing MES does not stop production. The operator HMI's active-production close flow asks for a graceful stop and waits asynchronously for STOPPED; canceling that prompt leaves the HMI open.

## Order and production modes

Automatic Demo Mode is enabled by default. The normal HMI requests a Basic-only run, while the MES HMI requests a multi-variant run. The profile selected by the first accepted Start request stays with the active run; subsequent Start requests reuse it. Each run creates no more than 10 demo customer orders, one at a time after eligible production demand completes. Each generated order contains two or three lamps total. Multi-variant runs cycle among Basic, Smart, and Premium orders; Basic-only runs contain only Basic Lamps. Eligible confirmed genuine orders are released ahead of generated demo orders and do not count toward the 10-order limit. Work orders are generated and authorized release is submitted through the existing MES integration.

Run profile, generated and completed order counts, packaged quantity, timestamps, order sequence, and status are persisted. Completion is based on actual packaged production. After all 10 generated orders are completed, the Engine Host requests a graceful stop; the next operator Start begins a new run. Both HMIs display the persisted run profile/progress and current active order where available. Duplicate or simultaneous Start requests do not create duplicate runs or demo orders.

Demo inventory initialization runs once and avoids replacing existing nonzero stock or user-configured BOMs/test criteria. Low stock can be replenished automatically to configured simulation targets, with persisted material receipts and factory events. The default demo material and purchased-component quantities are intentionally illustrative simulation values, not supplier data or validated manufacturing quantities.

With Auto Demo Mode disabled, operators can create genuine customer orders in MES, confirm them, generate work orders, queue them, and authorize release. Queueing alone does not start the production line. Manual component QC and final-test decisions are retained. Automatic demo mode supplies normal-flow QC and final-test PASS decisions, but does not erase existing rejected, rework, or scrap outcomes. Product completion remains based on actual persisted packaging records.

The MES Customer Orders page includes protected deletion for only unlinked demo/sample orders in Draft or Cancelled status, plus bulk deletion for eligible unlinked Cancelled demo orders. Genuine customer orders and orders linked to work, release, packaging, production, or genealogy history cannot be deleted.

Both HMIs expose **Factory Reset – Clear All Production Data** through the single Engine Host. It requires a STOPPED engine with no active operations and the exact typed phrase `CLEAR ALL DATA`. The reset transaction clears production, MES, stock/transactions, QC, rework/scrap, fault, notification, IPC release-request, and run data; generated MES reports are removed. Machine/BIN definitions, BOMs, test criteria, simulation/application configuration, replenishment rules, and the schema/migrations are preserved. Raw-material stock is zeroed and demo inventory is marked uninitialized. Reset does not create an order or start production; the next Start creates a new run and first demo order using the selected application's profile.

Default simulation settings: 12x speed, an M05 release interval of 360 simulated seconds, target pacing of 10 lamps/hour, capacity 1 per machine, and approved BIN capacity 10. The older `sample_order_quantity` setting remains stored for database compatibility but does not set the quantity of bounded automatic run orders. These are simulation defaults rather than physical performance specifications.

## Persistence, migrations, and events

SQLite schema version is **14**. Migration 14 adds `demo_production_runs` and optional run/order-sequence references for automatic demo customer orders. Factory Reset changes no schema version or schema objects. Older production and MES records are preserved by migrations and are deleted only through explicit operator confirmation. The centralized database service stores production orders and runtime state, inventory and BOMs, component batches, assembly/testing/packaging records, quality/rework/scrap, faults and interruptions, MES orders/work orders/queue/tracking/genealogy, Engine Host IPC requests, demo settings, run progress, factory events, and notifications.

The applications use pinned `pysqlite3==0.6.2` consistently for the shared SQLite WAL database. The compatibility module rejects SQLite versions below 3.51.3; Python 3.12.4 with the pinned package was verified to provide SQLite 3.54.1. Do not mix SQLite drivers against the live database.

Production and MES records persist across application restart. Notifications in both HMIs derive from persisted, deduplicated factory events. MES tracking synchronizes from persisted engine/production data and preserves order status history, interruptions, and traceability. The product genealogy links the finished lamp to its customer/work/engine orders, component batches, assembly, final test, packaging, and associated quality history where available.

## Development checks

Install the pinned dependencies and run the complete checks from the repository root:

```powershell
py -3.12 -m pip install -r requirements.txt
py -3.12 -m pytest -q
py -3.12 -m compileall -q .
git diff --check
```

## Scope and known limitations

This project is a simulation. No physical machines are controlled, and automatic PASS outcomes and demo supply quantities are not real-world validation. Machine safety, BOM quantities, test limits, and supply rules require engineering validation before any production deployment. After an unclean host restart, run progress persists but interrupted operations require operator recovery. E10 and CMMS are not implemented.
