# CMMS and Preventive Maintenance

The CMMS is an additive maintenance feature integrated into the normal PySide6
HMI. The HMI remains the application entry point (`python hmi.py`); this phase
does not add a web server or a second process.

## Structure

- `config.py` derives the machine registry from the production line's static
  station configuration and defines the independent database path.
- `database/` owns versioned SQLite initialization and scoped connections.
- `models.py` defines maintenance records, statuses, and validated transitions.
- `repositories/` contains SQL and atomic history writes.
- `services/` contains maintenance operations and dashboard summaries.
- `analytics.py` derives dashboard KPIs, maintenance analytics, and machine-wise
  history from CMMS records.
- `reporting.py` exports the seven maintenance report types to CSV and paginated
  PDF without adding dependencies.
- `scheduling.py` defines the deterministic factory calendar and default
  weekly preventive plans.
- `services/preventive_scheduler.py` generates recurring work orders using the
  persisted production simulation clock.
- `controllers/` composes maintenance data with read-only live machine states.
- `HMI/pages/maintenance.py` displays the dashboard, seven machines, work orders,
  preventive schedules and lifecycle groups, classified breakdowns, corrective
  work, technicians and assignments, checklists, spare parts, machine history,
  analytics, notifications, and report exports.

## Database and integration

The default production database is the project-root `data/cmms-production.db`
(schema version 6). The default maintenance database is the project-root
`data/cmms.db` (schema version 4), separate from production data. The MES
database at `data/lampline.db` is not opened or migrated by this branch. Both
paths are resolved from the project files rather than the current working
directory. The maintenance schema is versioned and enables foreign keys for
every connection. Machine records are seeded idempotently from `STATIONS`.

The existing HMI worker constructs one `ProductionEngine` and one
`MaintenanceService`. It reads production states from that engine and passes
plain snapshots to the UI; CMMS writes never change machine state or production
records. The controller and service are reusable by later interfaces, but no
Flask routes, templates, or static web assets are needed in this Qt-only
project.

Corrective intake reads durable production factory events with an independent
CMMS cursor. Only faults explicitly marked `requires_maintenance` and classified
as Warning, Critical, or Emergency create corrective work; Information events
and unclassified warnings do not. Fault classification defaults to false.
Insertion-order event traversal plus a transactionally advanced cursor handles
same-timestamp events and safe replay after restarts.

The CMMS schema is version 4. Its additive migrations retain preventive plans,
generated orders, scheduling progress, and history while adding fault links and
intake cursors, technician skills and availability, checklist records,
maintenance-only spare-part stock, reservations and movements, plus persistent
production-engine maintenance interlocks. Phase 5 adds no schema migration.
Corrective orders require a completed mandatory checklist, completion summary,
and assigned technician sign-off. Stock reservations and consumption are
transactional and do not touch production inventory.

## Simulated calendar and schedule

The factory calendar maps engine simulation second zero to Monday,
`2024-01-01T00:00:00+00:00`. Each 86,400 simulated seconds is one factory day.
The HMI worker passes `ProductionEngine.simulation_time_seconds` to the
scheduler; schedule dates never depend on the computer clock. Engine simulation
speed therefore scales schedule time, while stopped or held production does not
advance it.

The initial enabled weekly plans are:

| Simulated weekday | Machine | Planned duration |
| --- | --- | ---: |
| Monday | M01 | 25 minutes |
| Monday | M02 | 20 minutes |
| Tuesday | M03 | 30 minutes |
| Tuesday | M04 | 25 minutes |
| Wednesday | M05 | 20 minutes |
| Wednesday | M06 | 30 minutes |
| Thursday | M07 | 15 minutes |

Plans recur every seven simulated factory days by default. Work orders are
created transactionally with a unique plan-and-occurrence key and a persisted
per-plan cursor, so repeated scheduler ticks and HMI restarts do not duplicate
occurrences. Work-order schedules retain their original duration, instructions,
priority, and scheduled factory time when plans are edited. `UPCOMING`, `DUE`,
and `OVERDUE` are derived from simulation time; completion and cancellation
remain explicit operator actions and are not changed by the scheduler.

Database schema version 2 added plan configuration, scheduled-occurrence
metadata, a schedule cursor table, and schedule indexes through an in-place
SQLite migration. Version 3 extends that schema without replacing existing
records. Scheduling and corrective workflows only create and audit CMMS
records; they do not stop machines, change engine state, or interrupt
production.

Maintenance-driven machine transitions and release-after-maintenance remain
owned by the existing ProductionEngine. Requests survive restarts in the CMMS
database, and machine release remains an explicit engine action after the
existing fault and work-order checks.

## Dashboard metrics, history, and reports

The Maintenance Dashboard reads its KPI values from CMMS records and live
machine states supplied by the existing engine controller. Registered machine
count is based on the CMMS machine registry. Active corrective maintenance
counts work orders in `OPEN`, `IN_PROGRESS`, or `ON_HOLD`; active breakdowns
count corrective requests in `OPEN` or `UNDER_REVIEW`. Open work orders include
all work types in those active statuses. Awaiting release counts persisted
engine requests in `COMPLETED_AWAITING_RELEASE`, and low stock counts parts
whose available quantity (on hand minus reserved) is at or below minimum.
“Due maintenance” counts preventive work orders in their simulated due window;
“Overdue maintenance” combines overdue preventive windows in simulated factory
time with corrective work orders whose due timestamp has passed in UTC.

Preventive compliance is completed, non-cancelled preventive work orders
scheduled at or before the current simulated factory time divided by all
non-cancelled preventive work orders scheduled at or before that time. Future
occurrences and cancelled work orders are excluded; an empty denominator is
displayed as “No data.” Preventive due/overdue dates use the persisted
simulation clock and factory calendar. Work-order activity, completion,
assignment, breakdown intake, and stock movement timestamps use real UTC.
These time bases are shown separately in the dashboard and report metadata;
they are never mixed to calculate MTTR.

MTTR is the arithmetic mean of recorded actual durations for completed
corrective work orders, using only records with an actual duration. It does not
include simulated production time. Per-technician recorded duration attributes
the whole work-order duration to every assigned technician, so shared work may
overlap in technician totals. Spare-part consumption is calculated from
persisted `CONSUMPTION` movements. Production downtime is not currently stored
as a CMMS measurement and is labeled “Not recorded,” rather than inferred from
maintenance duration.

Machine history joins work orders, corrective requests, execution requests,
technician assignments, checklist results, consumed parts, and immutable audit
events. It supports machine, type, status, and date-range filters. Reports
support date, machine, and work-order filters and export in CSV or PDF:

1. Maintenance Summary Report
2. Preventive Maintenance Report
3. Corrective Maintenance and Breakdown Report
4. Machine Maintenance History Report
5. Technician Workload and Activity Report
6. Spare Parts Consumption and Low-Stock Report
7. Maintenance Work Order Detail Report

PDF output uses the existing PySide6 dependency and paginates readable
landscape tables with report metadata and page numbers. CSV output includes
report metadata, totals, column headings, and the matching persisted records.
Reports never query production credentials or include secret configuration.
History reads and exports run in background workers; refreshing the dashboard
does not create notification records, so persisted-state notifications do not
duplicate on refresh or restart.
