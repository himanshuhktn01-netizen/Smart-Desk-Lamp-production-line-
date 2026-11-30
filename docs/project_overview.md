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

The HMI is launched with `python hmi.py`. It exposes Overview, Production Line, Machine Monitoring, Quality Control, Inventory & BINs, and Production History pages. Line controls and fault administration are routed through the worker-thread `ProductionEngine`.