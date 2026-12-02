# Project Overview

The Adaptive Smart Desk Lamp Production Line is a deterministic simulation of an integrated manufacturing line.

## Production flow

Raw and purchased materials are maintained by the inventory service. M01-M04 run configured component operations independently and in parallel. Completed batches wait for explicit component QC decisions. Passed batches enter their matching FIFO approved-component BIN. M05 consumes one approved batch of each component plus the variant assembly BOM. M06 receives the finished lamp and waits for explicit operation results. A passing latest test permits M07 packaging, which consumes the variant packaging BOM. The persisted package record is the source of actual finished-product counts.

## Supported variants

- Basic
- Smart
- Premium

Variant-specific assembly and packaging BOMs, final-test criteria, and station operation sequences are supplied through the existing production configuration and services.

## Operator HMI

The HMI is launched with `python hmi.py`. It exposes Overview, Production Line, Machine Monitoring, Quality Control, Inventory & BINs, Production History, and read-only E10 Monitoring pages. Line controls and fault administration are routed through the worker-thread `ProductionEngine`.

## E10 telemetry

The optional E10 producer samples actual M01-M07 states and operations, machine
job progress, packaged output, fault/interruption history, approved BIN levels,
raw and purchased inventory, and persisted factory events. It reads from the
existing authoritative engine and production database; it creates no second
engine and cannot change machine state. Pending InfluxDB writes are stored in a
separate durable SQLite outbox and retried after reconnecting. Grafana is included
as a separately managed Docker service with six provisioned dashboards and
configurable alerts. The HMI's E10 page displays connection and delivery health,
pending records, last successful delivery, and current machine status. Product
variant is not part of the current telemetry schema and cannot be used as a
dashboard filter.

See [e10_setup.md](e10_setup.md) for the monitoring setup and commands.