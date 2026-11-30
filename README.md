# Adaptive Smart Desk Lamp Production Line

A deterministic Python production-line simulation for manufacturing Basic, Smart, and Premium desk lamps through M01-M07.

## Implemented system

- M01-M04 manufacture independent components in parallel.
- Component quality control records explicit pass, rework, or scrap decisions.
- Approved FIFO BINs feed M05 assembly.
- M05, M06, and M07 perform assembly, final testing, and packaging.
- ProductionEngine owns machine state, scheduling, pacing, faults, and line controls.
- SQLite persists orders, genealogy, inventory, testing, packaging, faults, and machine history.
- The PySide6 HMI provides six operator pages and a separate fault dashboard.

## Setup

```powershell
python -m venv .venv
.\\.venv\\Scripts\\Activate.ps1
python -m pip install -r requirements.txt
```

## Run the HMI

From the repository root:

```powershell
python hmi.py
```

The application uses `data/lampline.db` by default.

## Run tests

```powershell
python -m pytest
python -m compileall -q src HMI hmi.py prod.py anim.py tests
```

## Project scope

This repository is the core production-line and operator-HMI implementation. MES, E10, and CMMS capabilities are separate extensions and are not implemented here.
