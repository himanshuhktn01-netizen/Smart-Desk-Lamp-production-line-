# E10 telemetry, Grafana dashboards, and alerts

## Architecture

The existing operator HMI remains the only owner of the authoritative
`ProductionEngine`. With `E10_ENABLED=true`, its worker reads machine/job
snapshots, inventory, fault/interruption history, and persisted factory events.
It never changes production state, schedules jobs, or creates another engine.
The producer samples at a configurable interval; InfluxDB writes run on a
separate background thread so network outages do not block production updates.

The E10 branch's production database defaults to `data/e10-production.db`.
`hmi.py`, the worker runtime, `Database`, the engine, and its production
services share this single path and initialize it using this branch's schema.
The former `data/lampline.db` path is not opened, copied, downgraded, or migrated;
an existing MES database at that path remains untouched. The durable telemetry
outbox defaults separately to `data/e10-telemetry.db` and is not the production
database.

Telemetry is buffered in a separate SQLite file (`data/e10-telemetry.db` by
default), not in the production database. Samples are committed before delivery.
Factory event IDs and the persisted row cursor prevent re-enqueueing already
captured events. Failed writes remain pending and are retried after reconnecting.
InfluxDB points are written with stable measurement, tag, and timestamp values
from the buffer, so replay after an ambiguous acknowledgement is idempotent for
the same point identity.

Machine telemetry includes machine and engine state, operation, progress,
cycle time, completed job count, active fault count, interrupted downtime, and
simulation time. Separate measurements include packaged lamp/order counts,
approved BIN quantity/capacity, material inventory, and factory events.
Downtime represents persisted machine interruption records; idle and blocked
time are not inferred as fault downtime.

## Python dependency and configuration

Install the pinned client with the project requirements:

```powershell
python -m pip install -r requirements.txt
```

When `hmi.py` starts, it loads the project-root `.env` file before importing
the HMI services. The file is located relative to `hmi.py`, so it works from
any terminal directory. Copy `.env.example` to `.env`, then set the InfluxDB
settings there. Set `E10_ENABLED=true` to enable telemetry; leaving it false
keeps telemetry disabled. Existing process environment variables take
precedence over `.env`.

| Variable | Default | Description |
| --- | --- | --- |
| `E10_ENABLED` | `false` | Opt into telemetry in the operator HMI |
| `INFLUX_URL` | required when enabled | InfluxDB base URL, such as `http://localhost:8087` |
| `INFLUX_TOKEN` | required when enabled | InfluxDB API token |
| `INFLUX_ORG` | required when enabled | InfluxDB organization |
| `INFLUX_BUCKET` | required when enabled | Target bucket |
| `E10_BUFFER_PATH` | `data/e10-telemetry.db` | Persistent local outbox path |
| `E10_SAMPLE_INTERVAL_SECONDS` | `5` | Snapshot sampling interval |
| `E10_RETRY_INTERVAL_SECONDS` | `5` | Retry delay after a failure or empty queue |
| `E10_BATCH_SIZE` | `500` | Maximum points in one write batch |
| `INFLUX_TIMEOUT_MS` | `10000` | InfluxDB request timeout |

For example, the project-root `.env` should contain:

```dotenv
E10_ENABLED=true
INFLUX_URL=http://localhost:8087
INFLUX_TOKEN=your-token
INFLUX_ORG=smart-lamp
INFLUX_BUCKET=lamp-telemetry
```

The telemetry feature is opt-in. Missing or invalid settings are reported by the
HMI, and production remains available. InfluxDB connection or write failures
are reported without exposing credential values, and buffered records are
retried.

The operator HMI includes a read-only **E10 Monitoring** page. It shows the
latest local InfluxDB connection and delivery state, pending outbox count, last
successful write, recent local errors, and current M01-M07 snapshots. Use
**Open Grafana** to open `GRAFANA_URL`. This page does not create another
`ProductionEngine` and exposes no production controls.

## Basic Lamp demo production

The normal HMI **Start** action creates or resumes a persisted Basic Lamp demo
run using the same `ProductionEngine` that supplies telemetry. Each run has 10
logical demo orders containing 2 or 3 lamps each. The operator HMI displays the
run ID, order-level packaged quantities, and total packaged progress. A run
gracefully stops after every lamp has passed the engine's component inspection
and final-test records and has been packaged. **Start** after completion creates
a fresh run; completed orders remain in production history.

The demo supplies its default assembly and packaging BOMs only when those BOMs
are not already configured, and replenishes the required materials through the
engine inventory service. Existing configured BOM quantities are respected.
The demo submits pass decisions through the engine's QC and final-test APIs; it
does not manufacture components outside the M01-M04 flow, bypass FIFO BINs, or
write packaged-output counters directly. All demo product variants are Basic
Lamp.

## Interrupted production recovery

If the engine process restarts while machine work is active, the HMI displays
**RECOVERY REQUIRED** and blocks Start and new production requests. Open
**Production Recovery** to inspect each original job, its recorded operation
progress, completed operations, material use, genealogy, interruption reason,
and timestamp. Enter an operator ID and inspection notes, then explicitly
confirm **Inspect & Resume**. Recovery requeues the same job ID and preserves
its progress and production history; it does not create replacement orders.

The current quality/scrap workflow supports QC-dispositioned component batches,
not interrupted machine work, so the recovery page does not offer scrap for
these interruptions. Do not use Reset as a substitute for inspecting and
resolving interrupted work. When all unresolved interruptions are approved,
the existing run continues; it completes and stops after all 25 lamps are
packaged.

## InfluxDB and Grafana with Docker Compose

Copy `.env.example` to `.env` and replace all credential placeholders with
unique strong values. `.env` is ignored by Git; do not commit it.

```powershell
Copy-Item .env.example .env
```

This Compose configuration creates an independent stack. It does not reference,
reuse, modify, or remove the Ball Pen containers, volumes, or network:

| Resource | Name |
| --- | --- |
| Compose project | `smartlamp-e10` |
| InfluxDB service | `smartlamp-influxdb` (`influxdb:2.7`) |
| Grafana service | `smartlamp-grafana` (`grafana/grafana:11.0.0`) |
| Docker network | `smartlamp-e10-network` |
| InfluxDB data volume | `smartlamp_influx_data` |
| Grafana data volume | `smartlamp_grafana_data` |
| InfluxDB host/container ports | `8087:8086` |
| Grafana host/container ports | `3001:3000` |

Services have no fixed `container_name`, so Docker Compose generates project-
scoped container names. The dedicated network and volumes are created by
Compose. Health checks gate Grafana startup on InfluxDB health and check
Grafana's local health endpoint.

Validate without starting containers:

```powershell
docker compose -p smartlamp-e10 -f e10/docker-compose.yml config
```

Start and inspect only this independent stack:

```powershell
docker compose -p smartlamp-e10 -f e10/docker-compose.yml up -d
docker compose -p smartlamp-e10 -f e10/docker-compose.yml ps
```

InfluxDB is available from the host at `http://localhost:8087`; Grafana is at
`http://localhost:3001`. Grafana's provisioned datasource connects over the
private stack network at `http://smartlamp-influxdb:8086`, not through localhost.
Provisioning and dashboard mounts use the Smart Desk Lamp project-relative
paths `e10/grafana/provisioning` and `e10/grafana/dashboards`.

The Python producer runs outside Docker and should use
`INFLUX_URL=http://localhost:8087` (also set in `.env.example`). The Python HMI
and Docker Compose both read the project-root `.env`; credentials are never
shown in HMI telemetry errors or telemetry logs.

Stop only this stack while preserving its named volumes:

```powershell
docker compose -p smartlamp-e10 -f e10/docker-compose.yml down
```

Do not add `--volumes`/`-v`; that would delete the new Smart Lamp stack's
persistent data. These commands do not target the separately named Ball Pen
stack. The HMI never starts or stops Docker services.

## Grafana access, dashboards, and alerts

Grafana is available at `http://localhost:3001`. For a newly initialized Grafana
database, the configured `GRAFANA_ADMIN_USER` and
`GRAFANA_ADMIN_PASSWORD` are used. Existing Grafana data retains its current
account credentials; changing the environment variable does not reset a
persisted account password. Do not reset the existing Grafana data volume to
change credentials.

Provisioning registers the Flux datasource **E10 InfluxDB** and these dashboards:

- **Production Overview** — packaged output, active orders and faults, operation
  progress, and latest machine status.
- **Machine Monitoring (M01-M07)** — current machine/job values, progress, and
  completed job counts.
- **Production Performance and Cycle Times** — machine cycle, operation cycle,
  progress, and packaged output trends.
- **Faults and Downtime** — active fault observations, persisted fault events,
  active fault counts, and recorded interrupted downtime.
- **Inventory and BIN Monitoring** — approved component BIN levels/capacity and
  recorded raw or purchased-material quantities.
- **E10 Telemetry Health** — latest sample age by machine, engine state,
  persisted factory-event rate, and telemetry sample counts.

The producer does not include product variant in any measurement, so variant
filters are intentionally omitted. Machine and component filters are provided
where the measurement schema supports them.

Grafana provisions alerts for active and emergency fault observations, stale
machine telemetry, InfluxDB query errors, full approved BINs, low inventory, and
excessive recorded interruption downtime. The HMI's `active_fault` measurements
are observations; Grafana may keep a fault observation active until its alert
evaluation window expires after a fault is resolved. Normal Idle and Waiting
states are not used as fault conditions. Stale telemetry, inventory, and
downtime thresholds are controlled by:

| Variable | Default | Meaning |
| --- | --- | --- |
| `E10_TELEMETRY_STALE_SECONDS` | `120` | Maximum age allowed for a machine sample |
| `E10_LOW_INVENTORY_THRESHOLD` | `1` | Quantity threshold in each material's recorded unit |
| `E10_ALERT_DOWNTIME_SECONDS` | `300` | Recorded interruption duration threshold |
| `E10_ALERT_WEBHOOK_URL` | `.invalid` placeholder | Replace with an operator-approved notification endpoint |

No email address, real webhook endpoint, or notification routing policy is
provided. Update the placeholder contact point through a reviewed secure
configuration before expecting notifications. The alert rules use an explicit
contact point and do not install a global notification policy that overwrites
existing Grafana routing.

Grafana dashboard and alert provisioning files are read-only bind mounts.
Provisioned dashboards are not UI-editable. Keep changes in the JSON/YAML files
and apply them only through the approved Grafana deployment procedure.

Only use `down` during an approved maintenance window after verifying the
Compose project and container names. Never add `--volumes`/`-v`; preserve the
monitoring data volumes. Docker Compose is separate from application startup
and shutdown; the HMI never starts or stops containers.

## Troubleshooting

- **Datasource unavailable:** verify the Smart Lamp services share
  `smartlamp-e10-network`, that the datasource URL is
  `http://smartlamp-influxdb:8086`, and that `INFLUX_ORG`, `INFLUX_BUCKET`, and
  `INFLUX_TOKEN` match the Smart Lamp InfluxDB initialization values.
- **Dashboard is empty:** confirm `E10_ENABLED=true` in the project-root `.env`
  (or the HMI process environment), the
  HMI is running, its outbox is draining, the configured bucket is correct, and
  the dashboard time range includes recent points.
- **HMI shows pending points or errors:** production can continue while E10
  buffers data. Check network connectivity, token permissions, disk space for
  `E10_BUFFER_PATH`, and the recent errors shown on the E10 page.
- **Alerts do not notify:** the example webhook is deliberately invalid. Set an
  approved endpoint, then verify the `e10-operator-placeholder` contact point
  and rule state in Grafana.

## Tests

Run the full Python suite with:

```powershell
python -m pytest -q
```

E10 tests use deterministic clocks, temporary production databases, and
temporary outbox files. They do not require a live InfluxDB or Docker daemon.

## Current limitations

- This iteration measures persisted interrupted-job duration as downtime; it
  does not infer general idle or blocked durations.
- The producer samples from the normal operator HMI worker when enabled. It is
  not a standalone service process.
- Grafana's live provisioning and alert delivery require deployment against
  the existing containers; validation in the source tree does not contact them.
- Product variant is not captured in telemetry, so dashboards cannot filter or
  group by variant.
- Outbox delivery is at-least-once; deterministic Influx point identity makes
  retries idempotent for the same measurement, tags, and timestamp.
- The outbox intentionally has no drop/size cap so pending points are retained;
  operators must ensure the buffer volume has adequate free disk space.
