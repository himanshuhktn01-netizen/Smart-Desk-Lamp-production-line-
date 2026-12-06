# Adaptive Smart Desk Lamp Production Line

A deterministic Python production-line simulation. The E10 branch's automatic
demo profile produces Basic Lamps through M01-M07.

## Implemented system

- M01-M04 manufacture independent components in parallel.
- Component quality control records explicit pass, rework, or scrap decisions.
- Approved FIFO BINs feed M05 assembly.
- M05, M06, and M07 perform assembly, final testing, and packaging.
- ProductionEngine owns machine state, scheduling, pacing, faults, and line controls.
- SQLite persists orders, genealogy, inventory, testing, packaging, faults, and machine history.
- The PySide6 HMI provides eight operator pages, including read-only E10
  monitoring and Production Recovery, plus a separate fault dashboard.
- Optional E10 telemetry samples the authoritative engine and persists unsent points
  locally before retrying delivery to InfluxDB. E10 does not control production.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## Run the HMI

From the repository root:

```powershell
python hmi.py
```

Click **Start** to create or resume the E10 Basic Lamp demo run; no separate
order-entry step is needed. A complete run contains 10 demo orders: five
containing 2 lamps and five containing 3, for 25 lamps total. The HMI shows
packaged quantities and run progress, and the engine gracefully stops after
the production stages are verified complete and all lamps are packaged.
Starting again after completion creates a fresh run while retaining prior
production history. After an unexpected restart, the Production Recovery page
requires explicit operator inspection before interrupted work can resume. The
demo uses the same M01–M07 engine, inventory, quality checks, assembly, testing,
and packaging path as production; it does not create a second engine.

The E10 branch uses `data/e10-production.db` by default. It does not open or
migrate a database from another branch.

## Run tests

```powershell
python -m pytest
python -m compileall -q .
```

## Project scope

E10 telemetry collection, durable InfluxDB delivery, six provisioned Grafana
dashboards, configurable Grafana alerts, and a read-only E10 Monitoring page in
the operator HMI are implemented. The telemetry schema does not include product
variant, so Grafana cannot filter by variant. MES and CMMS are not included in
this branch.

## E10 monitoring services

See [docs/e10_setup.md](docs/e10_setup.md) for environment configuration,
telemetry buffering, dashboard and alert descriptions, and Docker Compose
commands and the Basic Lamp demo run behavior. The E10 page reports local
delivery health and links to Grafana.
Docker is operated manually; opening or closing the HMI never starts or stops
monitoring containers. Existing Docker resources must be migrated during an
operator-controlled maintenance window; do not run Compose against the already
running containers before following the preservation instructions.
