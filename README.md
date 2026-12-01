# Adaptive Smart Desk Lamp Production Line

A deterministic Python production-line simulation for manufacturing Basic, Smart, and Premium desk lamps through M01-M07.

## Implemented system

- M01-M04 manufacture independent components in parallel.
- Component quality control records explicit pass, rework, or scrap decisions.
- Approved FIFO BINs feed M05 assembly.
- M05, M06, and M07 perform assembly, final testing, and packaging.
- ProductionEngine owns machine state, scheduling, pacing, faults, and line controls.
- SQLite persists orders, genealogy, inventory, testing, packaging, faults, and machine history.
- The MES backend tracks completion from packaged products and exports customer, production, quality, genealogy, variant, daily, and weekly reports as PDF, CSV, or XLSX.
- Completed orders expose an operator-confirmed next-order workflow for manual customer orders or built-in demonstrations.
- The PySide6 HMI provides six operator pages and a separate fault dashboard.
- A separate PySide6 MES application provides customer order, work order, queue, tracking, genealogy, and reporting pages.

## Setup

Use Python 3.12.4 for this branch. The pinned `pysqlite3==0.6.2` driver
bundles SQLite; the application rejects SQLite runtimes older than 3.51.3.

```powershell
python -m venv .venv
.\\.venv\\Scripts\\Activate.ps1
python -m pip install -r requirements.txt
python --version
python -c "import sys; sys.path.insert(0, 'src'); from lampline.storage.sqlite_driver import SQLITE_RUNTIME_VERSION; print('SQLite', SQLITE_RUNTIME_VERSION)"
```

The supported verification environment reports Python 3.12.4 and SQLite
3.54.1. Both HMI applications and the test suite use this same driver for the
shared WAL database; do not use standard-library `sqlite3` connections against
that database.

## Run the HMI

From the repository root:

```powershell
python hmi.py
```

The application uses `data/lampline.db` by default.

## Run the MES application

The MES HMI uses the same database as the operator HMI and communicates with its
single authoritative production engine over a local IPC endpoint:

```powershell
python mes_hmi.py
```

Start `python hmi.py` first. If the operator HMI is unavailable, the MES HMI
shows the disconnected state and retains release requests as pending. The
operator HMI remains responsible for machine execution and line controls;
queueing work does not start production, and MES release requests do not start
the engine. A per-database lock prevents a second operator HMI from constructing
a competing engine.

## Run tests

```powershell
python -m pytest
python -m compileall -q src HMI hmi.py mes_hmi.py prod.py anim.py tests
```

## Project scope

This repository includes the production-line engine, operator HMI, dedicated MES HMI, and MES backend for customer orders, controlled production release, progress tracking, product traceability, and reporting. E10 and CMMS are not implemented.
