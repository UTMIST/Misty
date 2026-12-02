"""Offline reader and writer acceptance. No Railway network traffic."""

from datetime import datetime, timedelta, timezone
import io
from itertools import permutations, product
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import collect
from store import SHARED, connect, iso

NOW = datetime(2026, 1, 12, 12, tzinfo=timezone.utc)
TS = iso(NOW - timedelta(seconds=30))
SOURCE = "12345678-abcd-abcd-abcd-000000000001"
ENV = "87654321-abcd-abcd-abcd-000000000002"


def event(**changes):
    return dict(
        dict(
            schema=SHARED,
            trace_id="1" * 32,
            span_id="2" * 16,
            event_id="3" * 32,
            process_id="4" * 16,
            operation="meeting.finalize",
            service="meeting",
            traffic="synthetic",
            environment="local",
            deployment="unknown",
            ts=TS,
            elapsed_ms=10,
            event_name="end",
            result="success",
            dropped_before=2,
        ),
        **changes,
    )


def outer(p):
    return dict(timestamp=TS, message=json.dumps(p))


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.file = self.path / "input"
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.args = collect.argparse.Namespace(
            command="import",
            environment="local",
            service="meeting",
            traffic="synthetic",
            until=iso(NOW),
            available_since=None,
            input=self.file,
            environment_id=ENV,
            service_id=SOURCE,
            window_seconds=60,
            overlap_seconds=5,
        )

    def write(self, *rows):
        self.file.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def read(self, when=NOW):
        return collect.pull(self.db, self.args, when)

    def test_provider_usage_counts_starts_and_joins_late_units(self):
        self.args.service = "llm"
        start = event(
            service="llm",
            operation="provider.chat",
            provider="openai",
            model="gpt-6.1-sol",
            event_name="start",
            result="started",
        )
        retry = dict(start, event_id="5" * 32, span_id="6" * 16)
        later = NOW + timedelta(days=1)
        end = dict(
            start,
            event_id="7" * 32,
            ts=iso(later),
            event_name="end",
            result="failed",
            measures={"input_tokens": 10, "output_tokens": 0},
        )
        self.args.until = iso(later)
        self.write({"timestamp": iso(later), "message": json.dumps(end)})
        self.assertEqual(self.read(later)["added"], 1)
        query = (
            "select started_at, input_tokens, output_tokens from provider_attempt_usage "
            "order by span_id"
        )
        self.assertEqual(self.db.execute(query).fetchall(), [])
        self.write(outer(start), outer(retry), outer(end))
        counts = self.read(later)
        self.assertEqual((counts["added"], counts["duplicate"]), (2, 1))
        self.assertEqual(
            self.db.execute(query).fetchall(), [(TS, 10, 0), (TS, None, None)]
        )
        collect.prune(self.db, NOW + timedelta(days=29))
        self.assertEqual(self.db.execute(query).fetchall(), [])

    def test_existing_embedding_and_speech_events_visible_after_store_upgrade(self):
        # Simulate a collector that still has the earlier view definition.
        self.db.execute("drop view provider_attempt_usage")
        self.db.execute("create view provider_attempt_usage as select 1 as stale")
        for index, (service, operation, provider, model, measures) in enumerate(
            (
                (
                    "llm",
                    "provider.embed",
                    "openai",
                    "openai-embed-3-small",
                    {"input_tokens": 0},
                ),
                (
                    "meeting",
                    "provider.speech",
                    "aws-transcribe",
                    "standard-streaming",
                    {"submitted_audio_ms": 35},
                ),
            ),
            start=1,
        ):
            self.args.service = service
            start = event(
                service=service,
                operation=operation,
                provider=provider,
                model=model,
                trace_id=f"{index:032x}",
                event_id=f"{2 * index:032x}",
                event_name="start",
                result="started",
            )
            end = dict(
                start,
                event_id=f"{2 * index + 1:032x}",
                event_name="end",
                result="cancelled",
                measures=measures,
            )
            self.write(outer(end), outer(start))
            self.assertEqual(self.read()["added"], 2)
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(
            self.db.execute(
                "select operation, result, input_tokens, output_tokens, submitted_audio_ms "
                "from provider_attempt_usage order by operation"
            ).fetchall(),
            [
                ("provider.embed", "cancelled", 0, None, None),
                ("provider.speech", "cancelled", None, None, 35),
            ],
        )

    def test_conflicting_terminal_identity_cannot_assign_usage_to_a_start(self):
        self.args.service = "llm"
        start = event(
            service="llm",
            operation="provider.chat",
            provider="openai",
            model="gpt-6.1-sol",
            event_name="start",
            result="started",
        )
        start.update(process_started_at=TS, sequence=2)
        rows = []
        for i, change in enumerate(
            (
                {"provider": "bedrock", "model": "claude-sonnet-4-6"},
                {"model": "gpt-6.2-sol"},
                {"traffic": "member"},
                {"parent_span_id": "a" * 16},
                {"process_id": "c" * 16},
                {"deployment": "d" * 40},
                {"process_started_at": iso(NOW - timedelta(minutes=2))},
                {"sequence": 1},
                {"sequence": 2},
                {"link_trace_id": "7" * 32, "link_span_id": "8" * 16},
            ),
            start=1,
        ):
            opening = dict(start, span_id=f"{i:016x}", event_id=f"{2 * i:032x}")
            closing = dict(
                opening,
                event_name="end",
                result="success",
                event_id=f"{2 * i + 1:032x}",
                measures={"input_tokens": 17},
                **change,
            )
            if "sequence" not in change:
                closing["sequence"] = 3
            rows.extend([outer(opening), outer(closing)])
        self.write(*rows)
        self.assertEqual(self.read()["added"], len(rows))
        self.assertEqual(
            self.db.execute(
                "select count(*), count(result), count(input_tokens) "
                "from provider_attempt_usage"
            ).fetchone(),
            (len(rows) // 2, 0, 0),
        )

    def test_conflicting_provider_receipts_are_order_independent(self):
        self.args.service = "llm"
        end = event(
            service="llm",
            operation="provider.chat",
            provider="openai",
            model="gpt-6.1-sol",
            measures={"input_tokens": 12},
        )
        start = dict(end, event_name="start", result="started")
        del start["measures"]
        conflict = dict(end, model="gpt-6.2-sol")
        observations = []
        for index, ordered in enumerate(
            ((start, end, conflict), (start, conflict, end), (conflict, end, start)),
            start=1,
        ):
            trace_id = f"{index:032x}"
            records = [
                dict(record, trace_id=trace_id, event_id=f"{index * 10 + offset:032x}")
                for offset, record in enumerate(ordered)
            ]
            self.write(*(outer(record) for record in records))
            counts = self.read()
            self.assertEqual(counts["rejected"], 1)
            observations.append(
                self.db.execute(
                    "select input_tokens from provider_attempt_usage where trace_id=?",
                    (trace_id,),
                ).fetchone()
            )
        self.assertEqual(observations, [(None,)] * 3)
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(self.read()["duplicate"], 2)
        self.assertEqual(
            self.db.execute(
                "select count(*), count(result), count(input_tokens) from provider_attempt_usage"
            ).fetchone(),
            (3, 0, 0),
        )
        collect.prune(self.db, NOW + timedelta(days=30))
        self.assertEqual(
            self.db.execute("select * from disputed_provider_ends").fetchall(), []
        )

    def test_conflicting_provider_starts_preserve_replay_order_independence(self):
        self.args.service = "llm"
        start = event(
            service="llm",
            operation="provider.chat",
            provider="openai",
            model="gpt-6.1-sol",
            event_name="start",
            result="started",
        )
        conflict = dict(start, model="gpt-6.2-sol", event_id="5" * 32)
        end = dict(
            start,
            event_name="end",
            result="success",
            event_id="6" * 32,
            measures={"input_tokens": 12},
        )
        rows = []
        for i, ordered in enumerate(
            ((start, conflict, end), (conflict, start, end)), 1
        ):
            trace_id = f"{i:032x}"
            self.write(
                *(
                    outer(
                        dict(
                            r, trace_id=trace_id, event_id=f"{i:x}" + r["event_id"][1:]
                        )
                    )
                    for r in ordered
                )
            )
            self.assertEqual(self.read()["rejected"], 1)
            rows.append(
                self.db.execute(
                    "select model,input_tokens from provider_attempt_usage where trace_id=?",
                    (trace_id,),
                ).fetchone()
            )
        self.assertEqual(rows, [None, None])
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(self.read()["duplicate"], 2)
        self.assertEqual(
            self.db.execute("select * from provider_attempt_usage").fetchall(), []
        )
        self.assertEqual(
            self.db.execute("select count(*) from disputed_provider_starts").fetchone(),
            (2,),
        )
        collect.prune(self.db, NOW + timedelta(days=30))
        self.assertEqual(
            self.db.execute("select * from disputed_provider_starts").fetchall(), []
        )

    def test_reused_event_id_across_attempts_never_prices_an_arbitrary_winner(self):
        self.args.service = "llm"
        cases = product(("start", "end", "mixed"), permutations(range(4)))
        for case, (collision, order) in enumerate(cases, 1):
            with self.subTest(collision=collision, order=order):
                records = []
                for n in (0, 1):
                    start = event(
                        service="llm",
                        operation="provider.chat",
                        provider="openai",
                        model="gpt-6.1-sol",
                        trace_id=f"{case * 10 + n:032x}",
                        event_id=f"{case * 10 + n * 2:032x}",
                        event_name="start",
                        result="started",
                    )
                    records.extend(
                        (
                            start,
                            dict(
                                start,
                                event_id=f"{case * 10 + n * 2 + 1:032x}",
                                event_name="end",
                                result="success",
                                measures={"input_tokens": 7 + n},
                            ),
                        )
                    )
                first, second = {"start": (0, 2), "end": (1, 3), "mixed": (0, 3)}[
                    collision
                ]
                records[second]["event_id"] = records[first]["event_id"]
                self.write(*(outer(records[i]) for i in order))
                self.assertEqual(self.read()["rejected"], 1)
                result = self.db.execute(
                    "select count(*), count(input_tokens) from provider_attempt_usage "
                    "where trace_id in (?,?)",
                    (records[0]["trace_id"], records[2]["trace_id"]),
                ).fetchone()
                self.assertEqual(
                    result, ({"start": 0, "end": 2, "mixed": 1}[collision], 0)
                )

    def test_overlapping_id_and_span_disputes_survive_reopen(self):
        self.args.service = "llm"
        for case, order in enumerate(permutations(range(3)), 1):
            first = event(
                service="llm",
                operation="provider.embed",
                provider="openai",
                model="openai-embed-3-small",
                trace_id=f"{case:032x}",
                span_id="1" * 16,
                event_name="start",
                result="started",
                event_id=f"{case * 10:032x}",
            )
            second = dict(first, span_id="2" * 16, event_id=f"{case * 10 + 1:032x}")
            ends = [
                dict(
                    r,
                    event_name="end",
                    result="success",
                    measures={"input_tokens": 2},
                    event_id=f"{case * 10 + 2 + i:032x}",
                )
                for i, r in enumerate((first, second))
            ]
            ends.append(
                dict(
                    ends[0], event_id=ends[1]["event_id"], measures={"input_tokens": 9}
                )
            )
            self.write(
                outer(first), outer(second), *(outer(ends[i]) for i in order[:2])
            )
            self.read()
            self.db.close()
            self.db = connect(self.path / "data.sqlite", "local")
            self.addCleanup(self.db.close)
            self.write(outer(ends[order[2]]))
            self.read()
            with self.subTest(order=order):
                self.assertEqual(
                    self.db.execute(
                        "select count(*),count(input_tokens) from provider_attempt_usage where trace_id=?",
                        (first["trace_id"],),
                    ).fetchone(),
                    (2, 0),
                )

        collect.prune(self.db, NOW + timedelta(days=30))
        self.assertEqual(
            self.db.execute("select count(*) from rejected_receipts").fetchone(), (0,)
        )

    def test_replay_collision_privacy_and_bad_event(self):
        good = event()
        self.write(
            outer(good),
            outer(good),
            outer(event(result="failed")),
            outer(event(event_id="c" * 32)),
            outer(event(key_name="private-canary")),
            outer(event(service="connectors")),
            outer(event(environment="production")),
            outer({"path": "/private-canary"}),
            outer(event(ts="private-canary")),
            outer(event(operation=[])),
            outer(event(measures={"secret": 1})),
            outer(event(schema="misty.v2")),
        )
        counts = self.read()
        self.assertEqual(
            (
                counts["added"],
                counts["duplicate"],
                counts["rejected"],
                counts["ignored"],
            ),
            (1, 1, 9, 1),
        )
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        self.assertEqual(self.read()["drops"], 0)
        self.assertEqual(
            self.db.execute("select count,total_ms from summaries").fetchall(),
            [(1, 10)],
        )
        self.assertEqual(self.db.execute("select drops from sources").fetchone(), (2,))
        self.assertNotIn("private-canary", " ".join(self.db.iterdump()))
        with self.assertRaises(ValueError):
            connect(self.path / "data.sqlite", "production")

    def test_usage_labels_and_units_are_bounded_before_storage(self):
        self.args.service = "llm"
        good = event(
            service="llm",
            operation="provider.embed",
            provider="openai",
            model="openai-embed-3-small",
            measures={"input_tokens": 0},
        )
        invalid = [
            {"provider": ["openai"]},
            {"model": "private-canary"},
            {"provider": "bedrock"},
            {"operation": "http.client"},
            {"operation": "provider.chat"},
            {"measures": {"input_tokens": True}},
            {"measures": {"input_tokens": -1}},
            {"measures": {"input_tokens": 2**53}},
            {"measures": {"output_tokens": 10}},
        ]
        self.write(
            outer(good),
            *(
                outer(
                    {**good, **change, "event_id": f"{i:032x}", "span_id": f"{i:016x}"}
                )
                for i, change in enumerate(invalid, start=1)
            ),
        )
        counts = self.read()
        self.assertEqual((counts["added"], counts["rejected"]), (1, len(invalid)))
        self.assertNotIn("private-canary", " ".join(self.db.iterdump()))

    def test_ambiguous_usage_does_not_consume_the_terminal_event(self):
        self.args.service = "llm"
        end = event(
            service="llm",
            operation="provider.embed",
            provider="openai",
            model="openai-embed-3-small",
            measures={"input_tokens": 7},
        )
        start = dict(end, event_id="8" * 32, event_name="start", result="started")
        del start["measures"]
        ambiguous = '{"input_tokens": 7, "input_tokens": 900}'
        row = outer(end)
        row["message"] = row["message"].replace(json.dumps(end["measures"]), ambiguous)
        attributes = [
            {
                "key": k,
                "value": ambiguous
                if k == "measures"
                else (v if isinstance(v, str) else json.dumps(v)),
            }
            for k, v in end.items()
        ]
        self.write(
            outer(start), row, {"timestamp": TS, "attributes": attributes}, outer(end)
        )
        self.read()
        self.assertEqual(
            self.db.execute(
                "select input_tokens from provider_attempt_usage"
            ).fetchall(),
            [(7,)],
        )

    def test_speech_usage_rejects_unobserved_billing_and_private_fields(self):
        good = event(
            operation="provider.speech",
            provider="aws-transcribe",
            model="standard-streaming",
            measures={"submitted_audio_ms": 0},
        )
        invalid = [
            {"measures": {"billed_audio_ms": 0}},
            {"measures": {"submitted_audio_ms": 0.5}},
            {"speaker_id": "private-speaker"},
            {"transcript": "private-text"},
            {"provider": "openai"},
        ]
        self.write(
            outer(good),
            *(
                outer(
                    {**good, **change, "event_id": f"{i:032x}", "span_id": f"{i:016x}"}
                )
                for i, change in enumerate(invalid, start=1)
            ),
        )
        counts = self.read()
        self.assertEqual((counts["added"], counts["rejected"]), (1, len(invalid)))
        self.assertNotIn("private-", " ".join(self.db.iterdump()))

    def test_failed_window_rolls_back_receipts_and_last_good_summary(self):
        self.write(outer(event()))
        self.read()
        initial = self.db.execute(
            "select checkpoint, last_success from sources"
        ).fetchone()
        self.write(outer(event(trace_id="f" * 32, event_id="d" * 32)), {})
        with self.assertRaises(collect.ReadFailure):
            self.read(NOW + timedelta(minutes=2))
        self.assertEqual(
            self.db.execute(
                "select checkpoint,last_success,last_error from sources"
            ).fetchone(),
            initial + ("read_failed",),
        )
        self.assertEqual(
            self.db.execute("select count from summaries").fetchone(), (1,)
        )

    def test_empty_fresh_source_and_expired_gap(self):
        self.write()
        self.read()
        self.assertEqual(
            self.db.execute(
                "select last_success,last_error,drops from sources"
            ).fetchone(),
            (iso(NOW), None, 0),
        )
        self.args.command = "railway"
        self.args.until = None
        self.args.available_since = iso(NOW + timedelta(minutes=2))
        with patch.object(collect, "railway_rows", return_value=[]) as query:
            result = self.read(NOW + timedelta(minutes=5))
        self.assertEqual(result["gaps"], 1)
        self.assertEqual(iso(query.call_args.args[1]), self.args.available_since)
        self.assertEqual(
            self.db.execute("select gaps,last_error from sources").fetchone(),
            (1, "window_expired"),
        )
        self.assertFalse(self.db.execute("select * from summaries").fetchall())

    def test_railway_tags_attributes_saturation_and_credentials(self):
        self.args.command = "railway"
        p = event(
            sequence=3, process_started_at=TS, measures={"drop_empty_ws_frame": 2}
        )
        row = dict(
            timestamp=TS,
            message="",
            tags=dict(environmentId=ENV, serviceId=SOURCE),
            attributes=[
                dict(key=k, value=v if isinstance(v, str) else json.dumps(v))
                for k, v in p.items()
            ],
        )

        def run(rows):
            with (
                patch.dict("os.environ", RAILWAY_VIEWER_TOKEN="canary-viewer"),
                patch.object(collect, "build_opener") as op,
            ):
                op.return_value.open.return_value = io.BytesIO(
                    json.dumps({"data": {"environmentLogs": rows}}).encode()
                )
                value = self.read()
                req = op.return_value.open.call_args.args[0]
                self.assertEqual(
                    req.get_header("Authorization"), "Bearer canary-viewer"
                )
                self.assertNotIn(b"canary", req.data)
                self.assertEqual(
                    json.loads(req.data)["variables"]["filter"], "@service:" + SOURCE
                )
                return value

        self.assertEqual(run([row])["added"], 1)
        with self.assertRaisesRegex(collect.ReadFailure, "saturated"):
            run([row] * collect.LIMIT)
        with self.assertRaisesRegex(collect.ReadFailure, "read_failed"):
            run([{**row, "tags": {"serviceId": "wrong", "environmentId": ENV}}])
        self.args.environment_id = SOURCE
        with self.assertRaises(ValueError):
            run([])
        self.assertEqual(
            self.db.execute("select count from summaries").fetchone(), (1,)
        )

    def test_first_failed_page_can_be_replayed_after_restart_with_smaller_windows(self):
        self.args.command = "railway"
        self.args.overlap_seconds = 0
        self.args.until = iso(NOW)
        with patch.object(
            collect, "railway_rows", side_effect=collect.ReadFailure("saturated")
        ) as first:
            with self.assertRaises(collect.ReadFailure):
                self.read()
        start = first.call_args.args[1]
        self.assertEqual(
            self.db.execute("select checkpoint from sources").fetchone(), (None,)
        )
        self.db.close()
        self.db = connect(self.path / "data.sqlite", "local")
        self.addCleanup(self.db.close)
        # Simulate a restart two minutes later. A newer target end and a
        # reduced page size must still cover the beginning of the failed page.
        self.args.until = None
        self.args.window_seconds = 30
        row = outer(event())
        row["timestamp"] = iso(start)
        with patch.object(collect, "railway_rows", return_value=[row]) as retry:
            result = self.read(NOW + timedelta(minutes=2))
        self.assertEqual(
            retry.call_args.args[1:], (start, start + timedelta(seconds=30))
        )
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["checkpoint"], iso(start + timedelta(seconds=30)))

    def test_retention_and_private_mode(self):
        self.write(outer(event()))
        self.read()
        self.assertEqual((self.path / "data.sqlite").stat().st_mode & 0o777, 0o600)
        # A newly received replay of an expired event must not reset its lifetime.
        later = NOW + timedelta(days=30)
        self.args.until = iso(later)
        self.write({"timestamp": iso(later), "message": json.dumps(event())})
        self.assertEqual(self.read(later)["rejected"], 1)
        self.assertFalse(self.db.execute("select * from events").fetchall())
        collect.prune(self.db, NOW + timedelta(days=31))
        self.assertFalse(self.db.execute("select * from events").fetchall())
        self.assertFalse(self.db.execute("select * from summaries").fetchall())
        (self.path / "public").touch(mode=0o644)
        with self.assertRaises(ValueError):
            connect(self.path / "public", "local")

    def test_known_recording_trees_replay_drops_and_incomplete_spans(self):
        from recording_fixture import examples, FIXTURE

        anchor = NOW - timedelta(minutes=5)
        records = list(examples(anchor))
        for service in ("discord-bot", "meeting", "documentation-system"):
            self.args.service = service
            self.write(*(row for source, row in records if source == service))
            stats = self.read()
            self.assertEqual(stats.get("rejected", 0), 0)
        self.assertTrue(
            collect.validate(
                json.loads(FIXTURE["example_transport"]["message"]), "meeting", "local"
            )
        )
        for n, case in enumerate(FIXTURE["cases"], 1):
            trace = f"{n:032x}"
            ends = self.db.execute(
                "select count(*) from events where trace_id=? and event_name='end'",
                (trace,),
            ).fetchone()[0]
            starts = self.db.execute(
                "select count(*) from events where trace_id=? and event_name='start'",
                (trace,),
            ).fetchone()[0]
            self.assertEqual(ends, case["expected"]["ends"])
            self.assertEqual(starts - ends, case["expected"]["unfinished"])
            for span in case["spans"]:
                row = self.db.execute(
                    "select operation,parent_span_id,link_span_id,result from events where trace_id=? and span_id=? order by event_name limit 1",
                    (trace, f"{span['id']:016x}"),
                ).fetchone()
                self.assertEqual(
                    row,
                    (
                        span["op"],
                        f"{span['parent']:016x}" if "parent" in span else None,
                        f"{span['link']:016x}" if "link" in span else None,
                        span["end"] or "started",
                    ),
                )
        self.assertEqual(
            self.db.execute("select sum(count) from summaries").fetchone(), (9,)
        )

        def states(time):
            return {s["service"]: s["state"] for s in collect.status(self.db, time)}

        self.assertEqual(states(NOW)["meeting"], "fresh")
        self.assertEqual(states(NOW + timedelta(minutes=4))["meeting"], "stale")
        self.assertEqual(states(NOW)["gateway"], "unknown")

    def test_stdout_to_cli_to_summary(self):
        # This invocation uses the real asynchronous Node emitter and two fresh reader processes.
        repo = Path(__file__).resolve().parents[2]
        from os import environ

        env = {
            **environ,
            "TELEMETRY_ENABLED": "true",
            "TELEMETRY_ENV": "local",
            "TELEMETRY_TRAFFIC": "synthetic",
        }
        producer = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                "import {withSpan} from './src/telemetry.js';await withSpan('command',()=>withSpan('http.client',()=>7));",
            ],
            cwd=repo / "discord-bot",
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        rows = [json.loads(line) for line in producer.stdout.splitlines()]
        self.assertEqual(len(rows), 4)
        self.write(
            *[dict(timestamp=p["ts"], message=json.dumps(p)) for p in reversed(rows)]
        )
        cli = [sys.executable, str(repo / "scripts/telemetry/collect.py")]
        flags = ["--db", str(self.path / "cli.sqlite"), "--environment", "local"]
        argv = cli + [
            "import",
            *flags,
            "--service",
            "discord-bot",
            "--traffic",
            "synthetic",
            "--until",
            iso(datetime.now(timezone.utc)),
            "--input",
            str(self.file),
        ]
        self.assertEqual(json.loads(subprocess.check_output(argv))["added"], 4)
        # Railway GraphQL exposes all structured attribute values as strings,
        # including modern producers' sequence numbers. Both shapes must deduplicate.
        self.write(
            *[
                {
                    "timestamp": p["ts"],
                    "message": "",
                    "attributes": [
                        {"key": k, "value": v if isinstance(v, str) else json.dumps(v)}
                        for k, v in p.items()
                    ],
                }
                for p in rows
            ]
        )
        self.assertEqual(json.loads(subprocess.check_output(argv))["duplicate"], 4)
        summaries = subprocess.check_output(cli + ["summary", *flags]).decode()
        self.assertEqual(
            [json.loads(s)["count"] for s in summaries.splitlines()], [1, 1]
        )
        self.assertNotIn(rows[0]["trace_id"], summaries)
        with sqlite3.connect(self.path / "cli.sqlite") as db:
            self.assertEqual(
                db.execute("select count(distinct trace_id) from events").fetchone(),
                (1,),
            )
            self.assertEqual(
                db.execute(
                    "select parent_span_id from events where operation='http.client' limit 1"
                ).fetchone(),
                (rows[0]["span_id"],),
            )


if __name__ == "__main__":
    unittest.main()
