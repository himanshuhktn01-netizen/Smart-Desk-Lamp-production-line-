"""Provisioning and telemetry-schema checks for the E10 Grafana setup."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

import yaml

from e10.producer import TelemetryProducer
from e10.telemetry import PersistentTelemetryBuffer
from lampline.core.engine import ProductionEngine
from lampline.core.models import FaultSeverity, LampVariant
from lampline.storage.database import Database


ROOT = Path(__file__).resolve().parents[1]
GRAFANA = ROOT / "e10" / "grafana"


def collect_schema(tmp_path: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Capture real producer fields and tags for one deterministic engine state."""

    fields: dict[str, set[str]] = defaultdict(set)
    tags: dict[str, set[str]] = defaultdict(set)
    with Database(tmp_path / "line.db") as database:
        engine = ProductionEngine(database)
        engine.request_production(
            LampVariant.BASIC,
            shipping_information={"carrier": "Grafana schema test"},
        )
        engine.start()
        engine.fault_manager.report_fault(
            FaultSeverity.EMERGENCY,
            "Grafana schema test emergency",
            machine_id="M01",
            code="GRAFANA-TEST",
        )
        buffer = PersistentTelemetryBuffer(tmp_path / "outbox.db")
        producer = TelemetryProducer(
            database,
            buffer,
        )
        try:
            for point in producer.collect(engine):
                fields[point.measurement].update(point.fields)
                tags[point.measurement].update(point.tags)
        finally:
            producer.close()
    return fields, tags


def assert_query_matches_schema(
    query: str, fields: dict[str, set[str]], tags: dict[str, set[str]]
) -> None:
    """Reject query references to measurements, fields, or tags absent in producer output."""

    measurements = set(re.findall(r'r\._measurement\s*==\s*"([^"]+)"', query))
    for measurement in measurements:
        assert measurement in fields, f"unknown telemetry measurement: {measurement}"
        requested_fields = set(
            re.findall(r'r\._field\s*==\s*"([^"]+)"', query)
        )
        assert requested_fields <= fields[measurement], (
            f"{measurement} query references unsupported fields: "
            f"{requested_fields - fields[measurement]}"
        )
        requested_tags = set(
            re.findall(r'\b(?:r\.([A-Za-z][A-Za-z0-9_]*)|tag:\s*"([^"]+)")', query)
        )
        normalized_tags = {
            tag_name or schema_tag
            for tag_name, schema_tag in requested_tags
            if (tag_name or schema_tag) not in {"_measurement", "_field", "_value", "_time"}
        }
        assert normalized_tags <= tags[measurement], (
            f"{measurement} query references unsupported tags: "
            f"{normalized_tags - tags[measurement]}"
        )


def test_dashboards_and_provisioning_are_valid_and_match_producer_schema(
    tmp_path: Path,
) -> None:
    """Validate all six dashboard files, datasource, provider and Flux references."""

    fields, tags = collect_schema(tmp_path)
    provisioning_files = sorted((GRAFANA / "provisioning").rglob("*.yaml"))
    assert provisioning_files
    provisioning = {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in provisioning_files
    }
    assert all(isinstance(document, dict) for document in provisioning.values())
    assert provisioning["influxdb.yaml"]["datasources"][0]["uid"] == "e10-influxdb"
    assert provisioning["dashboards.yaml"]["providers"][0]["options"]["path"] == (
        "/var/lib/grafana/dashboards"
    )

    dashboard_files = sorted((GRAFANA / "dashboards").glob("*.json"))
    dashboards = [
        json.loads(path.read_text(encoding="utf-8")) for path in dashboard_files
    ]
    assert {dashboard["title"] for dashboard in dashboards} == {
        "Production Overview",
        "Machine Monitoring (M01–M07)",
        "Production Performance and Cycle Times",
        "Faults and Downtime",
        "Inventory and BIN Monitoring",
        "E10 Telemetry Health",
    }
    assert len(dashboards) == 6

    for dashboard in dashboards:
        for variable in dashboard.get("templating", {}).get("list", []):
            query = variable.get("query", "")
            for measurement in re.findall(
                r'r\._measurement\s*==\s*"([^"]+)"', query
            ):
                tag = re.search(r'tag:\s*"([^"]+)"', query)
                assert measurement in tags
                assert tag is not None and tag.group(1) in tags[measurement]
        for panel in dashboard["panels"]:
            for target in panel.get("targets", []):
                query = target.get("query", "")
                assert_query_matches_schema(query, fields, tags)


def test_alert_rules_use_real_fields_safe_states_and_placeholder_destination(
    tmp_path: Path,
) -> None:
    """Alerts cover requested fault, stale, datasource, BIN, stock, and downtime cases."""

    fields, tags = collect_schema(tmp_path)
    alert_dir = GRAFANA / "provisioning" / "alerting"
    docs = {
        path.name: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in alert_dir.glob("*.yaml")
    }
    rules_doc = docs["rules.yaml"]
    rules = [
        rule
        for group in rules_doc["groups"]
        for rule in group["rules"]
    ]
    titles = {rule["title"] for rule in rules}
    assert {
        "Active machine fault",
        "Emergency fault",
        *(f"Stale telemetry M{index:02d}" for index in range(1, 8)),
        "InfluxDB query error",
        "Approved component BIN full",
        "Low inventory",
        "Excessive recorded downtime",
    } <= titles

    for rule in rules:
        for target in rule["data"]:
            query = target.get("model", {}).get("query", "")
            if query:
                assert_query_matches_schema(query, fields, tags)
        if rule["title"] in {"Active machine fault", "Emergency fault"}:
            combined_query = "\n".join(
                target.get("model", {}).get("query", "")
                for target in rule["data"]
            )
            assert 'r._measurement == "active_fault"' in combined_query
            assert '"Idle"' not in combined_query
            assert '"Waiting"' not in combined_query

    contact_points = docs["contact-points.yaml"]["contactPoints"]
    webhook_url = contact_points[0]["receivers"][0]["settings"]["url"]
    assert webhook_url == "$E10_ALERT_WEBHOOK_URL"
    assert "replace-me.invalid" in (ROOT / ".env.example").read_text(
        encoding="utf-8"
    )
    assert "policies" not in docs
