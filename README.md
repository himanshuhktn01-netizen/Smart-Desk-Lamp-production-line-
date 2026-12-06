# Smart Desk Lamp Production Line with Integrated CMMS

A deterministic Python simulation of a seven-machine smart desk lamp production
line, operated through a PySide6 HMI and extended with an integrated
Computerized Maintenance Management System (CMMS).

The normal production HMI remains the main application. CMMS adds a Maintenance
tab to that HMI; it does not replace production pages or create a second
production engine. One `ProductionEngine` owns production scheduling, machine
states, operations, and fault handling. Production and maintenance records are
stored in separate SQLite databases.

## Table of contents

- [Project overview](#project-overview)
- [Products and production line](#products-and-production-line)
- [CMMS capabilities](#cmms-capabilities)
- [HMI interface](#hmi-interface)
- [Project structure](#project-structure)
- [Database architecture](#database-architecture)
- [Installation and setup](#installation-and-setup)
- [Testing](#testing)
- [Technologies](#technologies)
- [Architecture and safety](#architecture-and-safety)
- [Project status and future work](#project-status-and-future-work)

## Project overview

The application models production of Basic, Smart, and Premium desk lamp
variants through machines M01–M07. The HMI provides production controls,
machine and line monitoring, quality and inventory views, production history,
and maintenance workflows.

CMMS is integrated into the existing operator HMI as an additional
**Maintenance / CMMS** page. Both production and maintenance workflows use the
same runtime and production engine, while their persistent data remains
isolated in separate databases.

## Products and production line

The production model supports three lamp variants: **Basic**, **Smart**, and
**Premium**. Variant-aware assembly, final-test criteria, and packaging records
are implemented. Each lamp requires an aluminium base, adjustable arm, plastic
housing, and LED module.

| Machine | Station | Responsibility |
| --- | --- | --- |
| M01 | Aluminium Base | Manufactures the aluminium base component |
| M02 | Adjustable Arm | Manufactures the adjustable arm component |
| M03 | Plastic Housing | Manufactures the plastic housing component |
| M04 | LED Module | Manufactures and electrically tests the LED module |
| M05 | Final Assembly | Assembles approved components into a lamp |
| M06 | Final Testing | Runs configured functional, stability, appearance, and variant-specific tests |
| M07 | Packaging | Packages lamps that have passed final testing and records shipment information |

M01–M04 manufacture components independently. Quality inspections determine
whether component batches pass, require rework, or are scrapped. Approved
components enter FIFO bins and feed final assembly at M05. The downstream flow
continues through final testing at M06 and packaging at M07.

Production inventory tracks raw materials, bills of materials, component
inventory, approved BIN contents, and material transactions. The production
engine coordinates jobs and machine transitions. The HMI exposes production
status and machine monitoring, while production records retain order, component,
quality, rework, scrap, testing, packaging, inventory, and fault information.

## CMMS capabilities

The integrated Maintenance area provides:

- Preventive plans and a default weekly schedule covering M01–M07.
- A simulated factory calendar and recurring work-order generation based on
  persisted production simulation time.

| Day | Machine | Duration |
| --- | --- | ---: |
| Monday | M01 | 25 min |
| Monday | M02 | 20 min |
| Tuesday | M03 | 30 min |
| Tuesday | M04 | 25 min |
| Wednesday | M05 | 20 min |
| Wednesday | M06 | 30 min |
| Thursday | M07 | 15 min |

- Corrective requests and automatic intake of eligible production faults.
  Corrective intake is limited to faults explicitly classified as requiring
  maintenance; it is not an automatic work order for every fault.
- Maintenance work orders with priorities, technician assignment, status
  transitions, and completion details.
- Technician records and assignment history.
- Work-order checklists, required-item validation, and technician sign-off.
- A separate spare-parts inventory with reservations, consumption, and
  movement history.
- Engine-managed maintenance requests, safe machine transitions, and explicit
  machine release.
- Machine-wise maintenance history and append-only maintenance activity
  history.
- Record-backed dashboard KPIs, analytics, notifications, and history filters.
- Seven downloadable report types in CSV and PDF:
  1. Maintenance Summary Report
  2. Preventive Maintenance Report
  3. Corrective Maintenance and Breakdown Report
  4. Machine Maintenance History Report
  5. Technician Workload and Activity Report
  6. Spare Parts Consumption and Low-Stock Report
  7. Maintenance Work Order Detail Report

Preventive schedule dates use simulated factory time. Maintenance activity
timestamps and corrective maintenance duration metrics use UTC records; these
time bases are kept distinct. Production downtime is not currently recorded as
a CMMS measurement and is not inferred from maintenance duration.

## HMI interface

The normal Smart Desk Lamp HMI retains its production navigation and adds the
integrated Maintenance page:

| HMI page | Purpose |
| --- | --- |
| **Overview** | Production summary and line-level indicators |
| **Production Line** | Production flow, station activity, and order progress |
| **Machine Monitoring** | Individual machine state and controls |
| **Quality Control** | Component and final-test quality records and decisions |
| **Inventory & BINs** | Production inventory, component BINs, and material status |
| **Production History** | Production records, genealogy, faults, and interruption history |
| **Maintenance / CMMS** | Preventive and corrective work, technicians, checklists, spare parts, analytics, history, and reports |

A separate Fault Dashboard is also available from the HMI. Maintenance is an
additional page in the existing application; it does not replace Overview,
Production Line, Machine Monitoring, Quality Control, Inventory, or Production
History.

### Demo production lifecycle

Opening the HMI does not start production or create demo demand. The line is
ready until the operator explicitly selects **Start**. Start creates a new
25-lamp Basic demo run with a unique run ID and production order, then submits
the demand to the existing `ProductionEngine`. The engine creates and schedules
the component and downstream jobs; M01–M07 status and progress shown in the HMI
come from engine execution.

The demo worker submits passing component-inspection and final-test results
through the engine's existing quality APIs so the simulated run can continue.
These are deterministic demo inputs, not results from physical inspection or
test equipment. Completion is reported only after the target is packaged and
the required production jobs, approved component BINs, quality records, tests,
and assembly genealogy are verified. The engine then stops scheduling work and
the HMI reports **COMPLETED**.

Starting after completion creates a fresh run and order without reopening the
previous completed orders or resetting cumulative production history. Starting
after a graceful stop resumes an unfinished demo run. An unresolved force-stop
interruption blocks Start until the existing recovery process resolves it.
Overview distinguishes the current run's packaged quantity from cumulative
database output and shows the run ID, order ID, target, production state, and
machine execution status.

## Project structure

The following is the source and documentation layout. Runtime SQLite files in
`data/` are local application data and are ignored by Git.

```text
.
├── HMI/
│   ├── mes/
│   ├── pages/
│   ├── widgets/
│   ├── demo_production.py
│   ├── fault_dashboard.py
│   ├── main_window.py
│   ├── styles.py
│   └── workers.py
├── CMMS/
│   ├── controllers/
│   ├── database/
│   ├── repositories/
│   ├── services/
│   ├── analytics.py
│   ├── config.py
│   ├── models.py
│   ├── reporting.py
│   └── scheduling.py
├── src/
│   └── lampline/
│       ├── core/
│       ├── production/
│       └── storage/
├── tests/
├── docs/
│   ├── architecture.md
│   └── project_overview.md
├── data/                 # Local runtime databases; Git-ignored
├── e10/                  # Existing E10-related project files
├── anim.py
├── hmi.py
├── prod.py
└── requirements.txt
```

### CMMS modules

| Module | Responsibility |
| --- | --- |
| `CMMS/models.py` | Maintenance entities, statuses, and validated domain transitions |
| `CMMS/database/` | Maintenance SQLite connection handling and versioned schema initialization |
| `CMMS/repositories/` | SQL persistence, queries, and transactional maintenance-history updates |
| `CMMS/services/` | Preventive scheduling and maintenance workflows |
| `CMMS/controllers/` | Combines maintenance records with read-only live machine state from the HMI runtime |
| `CMMS/analytics.py` | Dashboard metrics, maintenance analytics, and filtered machine history |
| `CMMS/scheduling.py` | Simulated factory calendar and default recurring schedule definitions |
| `CMMS/reporting.py` | CSV and PDF report construction and export |

The production domain and engine are under `src/lampline/`; HMI presentation,
workers, and navigation are under `HMI/`. The `tests/` directory contains
production, HMI, database, and CMMS test coverage. Project architecture notes
are in `docs/`.

## Database architecture

The CMMS branch uses two independent SQLite databases, resolved relative to the
project files:

| Database | Default path | Schema version | Purpose |
| --- | --- | ---: | --- |
| Production | `data/cmms-production.db` | 6 | Production orders, operations, inventory, quality, packaging, faults, and machine history |
| Maintenance | `data/cmms.db` | 4 | Maintenance plans, work orders, requests, technicians, checklists, spare parts, and audit history |

The MES database at `data/lampline.db` is **not** used as the CMMS branch's
production database. Production and maintenance data are not combined.

## Installation and setup

The project workflow uses Python 3.12.4 and the existing global Python
installation. In PowerShell, run these commands from the repository root:

Check Python:

```powershell
py -3.12 --version
```

Install the declared dependencies:

```powershell
py -3.12 -m pip install -r requirements.txt
```

Launch the normal production HMI, including the Maintenance / CMMS page:

```powershell
py -3.12 hmi.py
```

The declared packages are PySide6 for the Qt HMI and PDF output, and pytest for
testing. SQLite is provided by Python's standard library. The application
creates and initializes its default local databases on startup as needed.

## Testing

Run the full test suite:

```powershell
py -3.12 -m pytest -q
```

Compile the application and test Python files:

```powershell
py -3.12 -m compileall -q src HMI CMMS hmi.py prod.py anim.py tests
```

Tests cover production domain behavior and end-to-end flows, database schema
and migrations, HMI navigation and runtime construction, CMMS scheduling and
work-order lifecycles, safe maintenance interlocks, database isolation,
analytics, history, and CSV/PDF reports.

## Technologies

- **Python 3.12.4** — application and simulation implementation.
- **PySide6 / Qt** — desktop HMI, worker threads, and PDF generation.
- **SQLite** — production and maintenance persistence through Python's
  standard-library `sqlite3`.
- **pytest** — automated unit and integration testing.

## Architecture and safety

The HMI runtime constructs one `ProductionEngine`. It remains the authority for
production scheduling, machine availability and states, active operations,
and fault-related transitions. CMMS reads live machine information through the
integrated runtime and requests maintenance through engine APIs rather than
directly changing production state or writing to production tables.

Preventive maintenance requests are persisted and idempotent. A machine with
an active operation finishes that operation before it enters Maintenance; a
pending maintenance interlock prevents it from receiving another production
job. Other machines can continue operating. After the work order is completed
and validated, machine release remains an explicit action through the
ProductionEngine. An application restart does not automatically release a
machine that was under maintenance.

Critical and Emergency production faults retain the production fault manager's
administrative resolution and operator recovery requirements. A maintenance
work order does not itself clear an unresolved fault or restart an unsafe
machine. Maintenance requests and maintenance audit history persist in the
separate CMMS database.

## Project status and future work

This branch integrates a functioning seven-machine production simulation and
the CMMS workflows listed above in the normal desktop HMI. Automated tests
cover the production and maintenance behavior, including the shared-engine
architecture and separation of the production and maintenance databases.

Potential future work includes integration with physical machine controllers
or external enterprise systems, operational backup and restore procedures,
and recording actual maintenance-related production downtime where that
measurement is available. These are possible extensions, not capabilities
claimed as implemented here.
