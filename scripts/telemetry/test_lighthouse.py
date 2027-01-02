"""Offline checks for the synthetic Lighthouse projection."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
)

from import_otlp import replay
from lighthouse import project
from otlp_fixture import collector_json
from recording_fixture import examples
from store import LEGACY, connect, iso, utc

NOW = datetime(2026, 1, 12, 0, 1, tzinfo=timezone.utc)
VERSION = "12345678-abcd-abcd-abcd-000000000001"
FIXTURE = [
    (service, json.loads(item["message"]) | {"traffic": "synthetic"})
    for service, item in examples(NOW - timedelta(seconds=67))
]
START = next(row for _, row in FIXTURE if row["event_name"] == "capture.started")
END = next(row for _, row in FIXTURE if row["event_name"] == "end")


def attr(obj, key, value):
    field = obj.attributes.add(key=key).value
    if isinstance(value, str):
        field.string_value = value
    else:
        field.int_value = value


def add(batch, row, *, service=None, env="local", version=VERSION, scope="misty"):
    group = batch.resource_logs.add()
    attr(group.resource, "service.name", service or row.get("service", "discord-bot"))
    attr(group.resource, "deployment.environment.name", env)
    attr(group.resource, "service.instance.id", "private-canary")
    if version:
        attr(group.resource, "service.version", version)
    logs = group.scope_logs.add()
    logs.scope.name = scope
    record = logs.log_records.add()
    when = utc(row["ts"])
    record.time_unix_nano = int(when.timestamp()) * 10**9 + when.microsecond * 1000
    record.event_name = record.body.string_value = row["event_name"]
    record.trace_id = bytes.fromhex(row["trace_id"])
    record.span_id = bytes.fromhex(row["span_id"])
    for key, value in row.items():
        if key not in ("trace_id", "span_id"):
            attr(record, key, value)
    return record


def logs(body):
    return json.loads(body)["resourceLogs"][0]["scopeLogs"][0]["logRecords"]


def fields(log):
    return {
        a["key"]: a["value"].get("stringValue", a["value"].get("intValue"))
        for a in log["attributes"]
    }


class LighthouseTest(unittest.TestCase):
    def test_receipt_clock_cannot_hide_fractional_nanoseconds(self):
        with (
            TemporaryDirectory() as folder,
            closing(connect(Path(folder) / "report.sqlite", "local")) as db,
        ):
            archive = Path(folder) / "receipts.jsonl"
            for suffix in (".123456123Z", ",123456001Z", "+00:00:00.000000001"):
                batch = ExportLogsServiceRequest()
                add(batch, dict(START, ts="2026-01-11T23:59:59" + suffix))
                with self.subTest(suffix=suffix):
                    self.assertEqual(project(batch, "local", NOW), ([], 1))
                    archive.write_text(collector_json(batch) + "\n")
                    with self.assertRaisesRegex(ValueError, "precision"):
                        replay(db, archive, "local", NOW)
            batch = ExportLogsServiceRequest()
            add(batch, dict(START, ts="2026-01-11T23:59:59.123456000Z"))
            self.assertEqual(project(batch, "local", NOW)[1], 0)
            archive.write_text(collector_json(batch) + "\n")
            self.assertEqual(replay(db, archive, "local", NOW), {"added": 1})

    def test_archive_rolls_back_incomplete_or_mistimed_lighthouse_evidence(self):
        valid = ExportLogsServiceRequest()
        first = add(valid, START)
        first.observed_time_unix_nano = first.time_unix_nano + 100
        prefix = collector_json(valid) + "\n"
        with (
            TemporaryDirectory() as folder,
            closing(connect(Path(folder) / "report.sqlite", "local")) as db,
        ):
            archive = Path(folder) / "receipts.jsonl"
            for damage in ("time", "record", "scope", "resource"):
                batch = ExportLogsServiceRequest()
                record = add(batch, dict(START, trace_id="f" * 32))
                group = batch.resource_logs[0]
                if damage == "time":
                    record.time_unix_nano += 1
                else:
                    target = {
                        "resource": group.resource,
                        "scope": group.scope_logs[0].scope,
                        "record": record,
                    }[damage]
                    target.dropped_attributes_count = 1
                with self.subTest(damage=damage):
                    self.assertEqual(project(batch, "local", NOW), ([], 1))
                    archive.write_text(prefix + collector_json(batch) + "\n")
                    with self.assertRaises(ValueError):
                        replay(db, archive, "local", NOW)
                    self.assertEqual(
                        db.execute("SELECT count(*) FROM events").fetchone(), (0,)
                    )
            archive.write_text(prefix)
            self.assertEqual(replay(db, archive, "local", NOW), {"added": 1})
            self.assertEqual(replay(db, archive, "local", NOW), {"duplicate": 1})

    def test_deployment_id_takes_precedence_without_changing_replay_identity(self):
        historical = ExportLogsServiceRequest()
        add(historical, START)
        current = ExportLogsServiceRequest()
        add(current, START, version="v1.0.0")
        attr(current.resource_logs[0].resource, "deployment.id", VERSION)
        self.assertEqual(
            project(current, "local", NOW), project(historical, "local", NOW)
        )
        damaged = ExportLogsServiceRequest()
        add(damaged, START)
        attr(damaged.resource_logs[0].resource, "deployment.id", "invalid-deployment")
        self.assertEqual(project(damaged, "local", NOW), ([], 1))
        attr(current.resource_logs[0].resource, "deployment.id", VERSION)
        self.assertEqual(project(current, "local", NOW), ([], 1))

    def test_fixture_replays_across_midnight_and_batch_boundaries(self):
        batch = ExportLogsServiceRequest()
        for service, row in reversed(FIXTURE):
            add(batch, row, service=service)
        bodies, filtered = project(batch, "local", NOW)
        self.assertEqual(filtered, 0)
        self.assertEqual(project(batch, "local", NOW + timedelta(hours=1)), (bodies, 0))
        self.assertNotIn(b"private-canary", bodies[0])
        refs = set()
        for (service, row), log in zip(reversed(FIXTURE), logs(bodies[0]), strict=True):
            attrs = fields(log)
            self.assertEqual(log["traceId"], row["trace_id"])
            self.assertEqual(log["spanId"], row["span_id"])
            self.assertEqual(attrs["component"], service)
            self.assertEqual(attrs["traffic"], "synthetic")
            self.assertEqual(attrs["event_name"], row["event_name"])
            self.assertEqual(attrs["operation"], row.get("operation", "recording"))
            self.assertEqual(attrs.get("outcome"), row.get("result"))
            for key in ("parent_span_id", "link_trace_id", "link_span_id"):
                self.assertEqual(attrs.get(key), row.get(key))
            if row["schema"] == LEGACY:
                canonical = json.dumps(row, sort_keys=True, separators=(",", ":"))
                self.assertEqual(
                    attrs["event_id"], hashlib.sha256(canonical.encode()).hexdigest()
                )
                self.assertEqual(attrs["deployment"], VERSION)
            else:
                self.assertEqual(attrs["event_id"], row["event_id"])
                self.assertEqual(attrs["deployment"], row["deployment"])
            if row["event_name"] == "capture.started":
                self.assertEqual(
                    attrs["support_ref"], "2026-01-11-" + row["trace_id"][-16:]
                )
                refs.add(attrs["support_ref"])
            else:
                self.assertNotIn("support_ref", attrs)
            alone = ExportLogsServiceRequest()
            add(alone, row)
            self.assertEqual(logs(project(alone, "local", NOW)[0][0])[0], log)
        self.assertEqual(len(refs), 6)

    def test_preserve_only_operational_fields(self):
        batch = ExportLogsServiceRequest()
        row = dict(END, environment="staging", dropped_before=3, elapsed_ms=241)
        record = add(batch, row, env="staging")
        attr(record, "misty.measure.drop_feed_raised", 7)
        record.severity_text = "private-canary"
        record.observed_time_unix_nano = record.time_unix_nano + 100
        bodies, filtered = project(batch, "staging", NOW)
        self.assertEqual(filtered, 0)
        (log,) = logs(bodies[0])
        self.assertEqual(set(log), {"timeUnixNano", "traceId", "spanId", "attributes"})
        self.assertEqual(log["timeUnixNano"], str(record.time_unix_nano))
        self.assertEqual(
            fields(log),
            {
                "component": "meeting",
                "traffic": "synthetic",
                "deployment": "unknown",
                "event_id": row["event_id"],
                "operation": "meeting.finalize",
                "event_name": "end",
                "outcome": "success",
                "parent_span_id": row["parent_span_id"],
                "dropped_before": "3",
                "elapsed_ms": "241",
            },
        )
        for a in log["attributes"]:
            if a["key"] in ("dropped_before", "elapsed_ms"):
                self.assertIn("intValue", a["value"])
        self.assertNotIn(b"private-canary", bodies[0])

    def test_wrong_sources_or_damaged_records_cannot_poison_neighbors(self):
        batch = ExportLogsServiceRequest()
        add(batch, START, env="production")
        add(batch, START, service="meeting")
        add(batch, START, scope="other")
        add(batch, START, version="private-canary")
        add(batch, START, version=1234)
        add(batch, {k: v for k, v in START.items() if k != "traffic"})
        add(batch, dict(START, traffic="member"))
        add(batch, dict(END, traffic="background"))
        add(batch, dict(END, environment="staging"))
        add(batch, dict(END, event_id="0" * 32))
        add(batch, dict(END, link_trace_id="a" * 32))
        add(batch, dict(END, key="private-canary"))
        add(batch, START).body.string_value = "private-canary"
        add(batch, START).event_name = "link.posted"
        add(batch, START).trace_id = bytes(16)
        add(batch, START).span_id = b"short"
        add(batch, START).time_unix_nano += 1
        add(batch, START).dropped_attributes_count = 1
        attr(add(batch, START), "traffic", "synthetic")
        add(batch, START)
        attr(batch.resource_logs[-1].resource, "service.name", "discord-bot")
        add(batch, START, version=None)
        attr(batch.resource_logs[-1].resource, "deployment.environment.name", "local")
        add(batch, START, version=None)
        bodies, filtered = project(batch, "local", NOW)
        self.assertEqual(filtered, len(batch.resource_logs) - 1)
        (log,) = logs(bodies[0])
        self.assertEqual(fields(log)["deployment"], "unknown")
        with self.assertRaises(ValueError):
            project(batch, "production", NOW)

    def test_source_time_boundaries(self):
        batch = ExportLogsServiceRequest()
        mark = dict(
            END, service="discord-bot", operation="answer", event_name="admitted"
        )
        for row, days in (
            (dict(START, event_name="link.failed"), 7),
            (END, 7),
            (mark, 2),
        ):
            cutoff = NOW - timedelta(days=days)
            for delta in (0, 1, 30_000, 30_001):
                add(batch, dict(row, ts=iso(cutoff + timedelta(milliseconds=delta))))
        for delta in (61, 60, 31, 30):
            add(batch, dict(START, ts=iso(NOW + timedelta(seconds=delta))))
        bodies, filtered = project(batch, "local", NOW)
        self.assertEqual(filtered, 12)
        self.assertEqual(
            [fields(log)["event_name"] for log in logs(bodies[0])],
            ["link.failed", "end", "admitted", "capture.started"],
        )

    def test_a_positive_drop_report_outlives_its_raw_workflow_mark(self):
        batch = ExportLogsServiceRequest()
        mark = dict(
            END, service="discord-bot", operation="answer", event_name="admitted"
        )
        for days in (3, 7):
            for drops in (0, 7):
                add(
                    batch,
                    dict(
                        mark, ts=iso(NOW - timedelta(days=days)), dropped_before=drops
                    ),
                )
        bodies, filtered = project(batch, "local", NOW)
        self.assertEqual(filtered, 3)
        (retained,) = logs(bodies[0])
        self.assertEqual(fields(retained)["dropped_before"], "7")

    def test_split_by_count_and_exact_encoded_size(self):
        batch = ExportLogsServiceRequest()
        add(batch, END)
        (body,) = project(batch, "local", NOW)[0]
        with patch("lighthouse.MAX_BYTES", len(body) - 1):
            self.assertEqual(project(batch, "local", NOW), ([], 1))
        add(batch, START)
        (combined,) = project(batch, "local", NOW)[0]
        with patch("lighthouse.MAX_BYTES", len(combined)):
            self.assertEqual(project(batch, "local", NOW), ([combined], 0))
        with patch("lighthouse.MAX_BYTES", len(combined) - 1):
            self.assertEqual(
                [len(logs(b)) for b in project(batch, "local", NOW)[0]], [1, 1]
            )
        for _ in range(255):
            add(batch, END)
        bodies, filtered = project(batch, "local", NOW)
        self.assertEqual(filtered, 0)
        self.assertEqual([len(logs(b)) for b in bodies], [256, 1])
        self.assertTrue(all(len(b) <= 512 * 1024 for b in bodies))
