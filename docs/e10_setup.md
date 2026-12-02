# E10 telemetry, Grafana dashboards, and alerts

## Architecture

The existing operator HMI remains the only owner of the authoritative
`ProductionEngine`. With `E10_ENABLED=true`, its worker reads machine/job
snapshots, inventory, fault/interruption history, and persisted factory events.
It never changes production state, schedules jobs, or creates another engine.
The producer samples at a configurable interval; InfluxDB writes run on a
separate background thread so network outages do not block production updates.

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

Set these variables in the environment of the HMI process to enable telemetry:

| Variable | Default | Description |
| --- | --- | --- |
| `E10_ENABLED` | `false` | Opt into telemetry in the operator HMI |
| `INFLUX_URL` | required when enabled | InfluxDB base URL, such as `http://localhost:8086` |
| `INFLUX_TOKEN` | required when enabled | InfluxDB API token |
| `INFLUX_ORG` | required when enabled | InfluxDB organization |
| `INFLUX_BUCKET` | required when enabled | Target bucket |
| `E10_BUFFER_PATH` | `data/e10-telemetry.db` | Persistent local outbox path |
| `E10_SAMPLE_INTERVAL_SECONDS` | `5` | Snapshot sampling interval |
| `E10_RETRY_INTERVAL_SECONDS` | `5` | Retry delay after a failure or empty queue |
| `E10_BATCH_SIZE` | `500` | Maximum points in one write batch |
| `INFLUX_TIMEOUT_MS` | `10000` | InfluxDB request timeout |

PowerShell example after setting up the monitoring containers:

```powershell
$env:E10_ENABLED = "true"
$env:INFLUX_URL = "http://localhost:8086"
$env:INFLUX_TOKEN = "<your-token>"
$env:INFLUX_ORG = "smart-lamp"
$env:INFLUX_BUCKET = "lamp-telemetry"
python hmi.py
```

The telemetry feature is opt-in. Missing or invalid settings are reported by the
HMI, and production remains available. InfluxDB connection or write failures
are reported and buffered records are retried.

The operator HMI includes a read-only **E10 Monitoring** page. It shows the
latest local InfluxDB connection and delivery state, pending outbox count, last
successful write, recent local errors, and current M01-M07 snapshots. Use
**Open Grafana** to open `GRAFANA_URL`. This page does not create another
`ProductionEngine` and exposes no production controls.

## InfluxDB and Grafana with Docker Compose

Copy `.env.example` to `.env`, then replace every placeholder password and
token with values appropriate for the local environment. Do not commit `.env`.
The InfluxDB token used by Grafana and the HMI must have access to the configured
organization and bucket. The HMI needs write permission; Grafana needs read
permission.

The Compose file intentionally references the existing external resources
`e10_influx-data`, `e10_grafana-data`, and `e10_default`, and pins the running
service versions `influxdb:2.7` and `grafana/grafana:11.0.0`. It does not declare
replacement volumes. The provisioning and dashboard bind mounts are now
project-relative (`e10/grafana/provisioning` and `e10/grafana/dashboards`).

**Do not run `up`, `down`, or another container lifecycle command against the
currently running `influxdb` and `grafana` containers until the migration below
is reviewed and scheduled.** The current containers have bind mounts into the
previous Ball Pen workspace. Editing this repository's Compose file does not
change the mounts of already-running containers. An `up` can attempt to
reconcile/recreate named containers and must not be used as an ad-hoc migration.

For a new environment with no running containers, make sure the required
external network and named volumes already exist, copy `.env.example` to `.env`,
and validate only (this does not start services):

```powershell
docker compose --env-file .env -f e10/docker-compose.yml config --quiet
```

After confirming no conflicting containers are running, start and inspect the
services manually:

```powershell
docker compose --env-file .env -f e10/docker-compose.yml up -d
docker compose --env-file .env -f e10/docker-compose.yml ps
```

For the existing running services, schedule a maintenance window and:

1. Record `docker inspect` output for `influxdb` and `grafana`, including their
   image versions, network, volume names, bind sources, and published ports.
2. Make and verify backups of both named data volumes. Preserve the existing
   `e10_influx-data` and `e10_grafana-data` contents; do not remove or rename
   them.
3. Confirm that the provisioned datasource org, bucket, and token match the
   current InfluxDB setup. Provisioning does not change InfluxDB's existing
   setup or the password stored in an initialized Grafana data volume.
4. Update the Grafana provisioning/dashboard bind mounts to this repository's
   directories in the controlled deployment plan. Keep Grafana's existing
   `/var/lib/grafana` data volume and the existing Docker network.
5. Apply only the reviewed Grafana mount/provisioning change under operator
   control, then verify Grafana's provisioning logs, datasource health, and
   dashboard/alert list before considering InfluxDB changes.

The Compose file includes both services and shares the existing network and
volumes, but is not a live-container migration tool. Do not run these commands
as part of a migration until the resulting effects on the existing named
containers have been reviewed. The HMI never starts or stops Docker services.

## Grafana access, dashboards, and alerts

Grafana is available at `http://localhost:3000`. For a newly initialized Grafana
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

- **Compose reports a missing external resource:** confirm that `e10_default`,
  `e10_influx-data`, and `e10_grafana-data` exist; do not create replacements
  before checking the running deployment.
- **Datasource unavailable:** verify Grafana and InfluxDB share `e10_default`,
  that `INFLUX_ORG`, `INFLUX_BUCKET`, and `INFLUX_TOKEN` refer to the existing
  InfluxDB setup, and inspect Grafana provisioning logs.
- **Dashboard is empty:** confirm `E10_ENABLED=true` in the HMI process, the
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
