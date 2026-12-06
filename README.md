# Adaptive Smart Desk Lamp Production Line

A deterministic Python simulation of a seven-machine smart desk lamp production
line. The PySide6 operator HMI monitors production, quality, inventory, and
machine status. Starting the line creates a Basic Lamp demonstration run of 10
logical orders with 6 lamps each (60 lamps total). The demo
automatically replenishes shortages for its configured assembly and packaging
materials and runs component quality, assembly, final testing, and packaging
through the existing production engine.

## Contents

- [Project overview](#project-overview)
- [Products and production line](#products-and-production-line)
- [Production workflow](#production-workflow)
- [HMI interface and controls](#hmi-interface-and-controls)
- [Project structure](#project-structure)
- [Technologies and dependencies](#technologies-and-dependencies)
- [Database](#database)
- [Installation and execution](#installation-and-execution)
- [Testing](#testing)
- [Scope](#scope)

## Project overview

The simulation models production of three lamp variants—Basic, Smart, and
Premium—using persisted production orders and the same production services.
The production engine controls job scheduling, machine state transitions,
simulation pacing, and fault response. SQLite stores production and operational
history.

The normal HMI is the primary application. It has six operator pages, a
separate Fault Dashboard, production controls, and an automatic Basic-only
demonstration workflow. The demo uses the existing production engine, quality,
inventory, rework, testing, packaging, and fault-management services.

## Products and production line

The production model supports **Basic**, **Smart**, and **Premium** variants.
Variant-specific assembly and packaging BOMs and final-test criteria can be
configured through the production services. Each finished lamp requires one
aluminium base, adjustable arm, plastic housing, and LED module.

| Machine | Station | Responsibility |
| --- | --- | --- |
| M01 | Aluminium Base | Manufactures the aluminium base |
| M02 | Adjustable Arm | Manufactures the adjustable arm |
| M03 | Plastic Housing | Manufactures the plastic housing |
| M04 | LED Module | Manufactures and electrically tests the LED module |
| M05 | Final Assembly | Assembles a lamp from approved components |
| M06 | Final Testing | Runs configured functional, stability, appearance, and variant-specific tests |
| M07 | Packaging | Packages lamps after a passing final test and records shipping information |

### Production workflow

1. A production order creates component jobs for M01–M04.
2. Manufactured component batches are inspected through the existing quality
   service. The Basic demo records deterministic simulated measurements; its
   default healthy inputs pass inspection. Failed batches follow the existing
   rework or scrap rules, with replacement demand queued within the configured
   limit. Approved batches enter matching FIFO component BINs, and scrapped
   batches are never approved.
3. M05 assembles the lamp only when all required approved components and
   configured assembly materials are available.
4. M06 performs every configured test operation and records simulated results
   against configured criteria. Failed demo tests use bounded repair/retest or
   scrap handling.
5. M07 packages a lamp only after it has passed final testing and required
   packaging material is available. The demo replenishes missing Basic Lamp
   assembly and packaging materials through inventory receipts.
6. The engine persists production status, inventory transactions, quality
   records, fault events, interruptions, and completed packaging.

The automatic Basic demo follows these same services and records its simulated
quality decisions. Other production orders continue to use explicit operator
quality and final-test inputs. Configured bills of materials and fault handling
remain in effect.

## HMI interface and controls

| Page | Purpose |
| --- | --- |
| **Overview** | Live engine state, packaged output, machine count, faults, pacing, and Basic demo progress |
| **Production Line** | Machine flow, component BIN levels, order stages, and shipping metadata |
| **Machine Monitoring** | Seven machine states, active operations, and individual machine controls |
| **Quality Control** | Automatic demo inspection/test history and any manual decisions required by other orders |
| **Inventory & BINs** | Production component BINs and persisted raw/purchased material stock |
| **Production History** | Completed lamps, component genealogy, production records, fault history, and interruptions |

The toolbar provides **Start**, **Stop (graceful)**, **Force Stop**, **Reset**,
**Pause**, **Resume**, and simulation-speed controls. Machine-specific pause
and resume actions are available from Machine Monitoring. Force Stop and Reset
require confirmation. The separate **Fault Dashboard** displays fault records
and provides authorization-gated fault actions.

Start creates or resumes the current Basic Lamp demo run. Each of its 10
logical orders is represented by six unit orders, matching the engine's
one-lamp-per-production-order lifecycle. Repeated Start actions do not
duplicate demand, and a new run is created after the previous run is terminal.
Completed and scrapped records remain in production history. Overview and
Production Line show the run quantity, logical-order count, packaged lamps,
remaining quantity, and calculated runtime.

At 12x, the configured M05 cycle and release interval are both 69 simulated
seconds. Parallel component startup is 40 simulated seconds, and the final
M05–M07 pipeline is 149 simulated seconds. The calculated 60-lamp runtime
estimate is:

- `40 + (60 - 1) × 69 + 149 = 4,260` simulated seconds.
- `4,260 / 12 = 355` real seconds (**5 minutes 55 seconds**).

M05 is the throughput bottleneck. This is a calculated estimate, not a measured
wall-clock runtime.

The global **Clear Previous Orders** action remains an explicit, safety-checked
order cleanup and retains its existing audit behavior; it does not reset the
factory. The normal **Reset** control remains non-destructive and preserves
production history. There is no Factory Reset control.

## Project structure

```text
.
├── HMI/
│   ├── pages/
│   ├── widgets/
│   ├── demo_production.py
│   ├── fault_dashboard.py
│   ├── main_window.py
│   ├── styles.py
│   └── workers.py
├── src/
│   └── lampline/
│       ├── core/          # Engine, machine runtime, models, state, and events
│       ├── production/    # Components, QC, inventory, assembly, testing, packaging, faults
│       └── storage/       # SQLite production database
├── tests/                 # Unit, integration, and HMI tests
├── docs/
│   ├── architecture.md
│   └── project_overview.md
├── data/                  # Local, Git-ignored SQLite database
├── hmi.py                 # Normal HMI entry point
├── prod.py                # Compatibility entry point
├── anim.py                # Compatibility entry point
└── requirements.txt
```

`hmi.py` launches the operator HMI. The `HMI/pages/` directory contains the
production pages, while `HMI/workers.py` owns worker-thread runtime services.
`src/lampline/core/` contains the production engine and machine state model;
`src/lampline/production/` contains the production workflow services.
`prod.py` and `anim.py` remain available as compatibility entry points.

## Technologies and dependencies

The dependencies declared in `requirements.txt` are:

- **PySide6** — Qt desktop HMI.
- **pytest** — automated testing.

Production persistence uses **SQLite** through Python's standard-library
`sqlite3`. The application and simulation use Python's standard library for
dataclasses, enums, JSON handling, timestamps, and worker support.

## Database

The default MAIN production database is:

```text
data/main-production.db
```

Its location is resolved from the project source path, so launching from a
different current working directory does not create a second default database.
The database stores production orders and jobs, machine and operation history,
components, inventory transactions, inspections, rework and scrap, assemblies,
test results, packages, faults, and interruptions. Database schema versioning
is handled by the production storage module.

The application does not include credentials or database contents in this
documentation.

## Installation and execution

Use the existing global Python 3.12.4 installation. From PowerShell, run these
commands in the repository root.

Check the Python installation:

```powershell
py -3.12 --version
```

Install dependencies:

```powershell
py -3.12 -m pip install -r requirements.txt
```

Run the normal HMI:

```powershell
py -3.12 hmi.py
```

The HMI and database runtime paths are based on the project files. No virtual
environment or separate server is required by this project workflow.

## Testing

Run the complete test suite:

```powershell
py -3.12 -m pytest -q
```

Compile the application and tests:

```powershell
py -3.12 -m compileall -q src HMI hmi.py prod.py anim.py tests
```

The tests cover production models and services, seven-machine operation,
inventory and BIN handling, quality and rework, final testing and packaging,
fault management, database persistence and migrations, end-to-end production
flows, and HMI navigation and worker behavior.

## Scope

This is the standalone **MAIN production-line and operator-HMI** project. MES,
E10 telemetry, Grafana, and CMMS maintenance extensions are not included in
MAIN. The Basic Lamp demo creates demand through `ProductionEngine`; it does
not add customer-order management, advanced work orders, genealogy dashboards,
or reporting features.
